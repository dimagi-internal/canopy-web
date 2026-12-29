"""Kind: let an agent take a fenced AWS role for a while.

Filed by `POST /api/agents/{slug}/aws-role-requests` (`apps/approvals/api_aws_roles.py`), never by
hand: its one param is the server-made `AgentAwsRoleRequest`, which holds the agent, the role, the
duration and the reason. These are AWS account rights, so the bar is a workspace owner of the
agent's workspace or a canopy superuser, with a passkey; never an agent, and never the agent's own
admins as such. Approving makes the request a grant that lasts its minutes from now; `aws-credentials`
then vends the role to the conversation that asked (`apps/agents/aws_askers.py`) until the grant ends or is revoked (`apps/agents/api_aws.py`).
"""
from __future__ import annotations

import datetime as dt
import re

from django.utils import timezone
from pydantic import Field, ValidationError

from apps.agents import aws_askers, aws_grants, aws_limits, aws_sealed
from apps.agents.credentials import zk_endorse
from apps.agents.models import Agent, AgentAwsRoleRequest
from apps.agents.schemas.vault import ZkEndorsementIn
from apps.common.schemas import StrictModel
from apps.harness import sensitivity, turn_asker
from apps.workspaces import permissions as perms
from apps.workspaces.links import scoped_url

from . import Described, ExecError, Kind, KindError, register

SLUG = "agent.aws_role"


class Params(StrictModel):
    request: int


class SealedSession(StrictModel):
    """A sealed grant's session, made in the approver's browser and sent with their approval:
    `{"AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration"}` sealed to the agent's
    machines (`aws_sealed.session_binding`, `SESSION_NAME`, kv 0), and when its keys end. `endorsements`: the approver's
    signatures over machine keys they confirmed while approving, stored by the same touch
    (`zk_endorse.add_with_approval`)."""

    value_zk: str = Field(max_length=65536)
    expires_at: dt.datetime
    endorsements: list[ZkEndorsementIn] = Field(default_factory=list, max_length=zk_endorse.MAX_ENDORSEMENTS)


def duration_words(minutes: int) -> str:
    hours, mins = divmod(int(minutes), 60)
    parts = ([f"{hours} hour{'s' if hours != 1 else ''}"] if hours else []) + (
        [f"{mins} minute{'s' if mins != 1 else ''}"] if mins else [])
    return " ".join(parts) or "0 minutes"


def _row(pk: int) -> AgentAwsRoleRequest:
    row = (AgentAwsRoleRequest.objects.select_related("agent", "agent__user", "session", "turn__canopy_session")
           .filter(pk=pk).first())
    if row is None:
        raise KindError(f"there is no AWS role request {pk}")
    return row


def session_url(session) -> str:
    return scoped_url(session.workspace_id, f"/sessions/{session.pk}") if session is not None else ""


def _titled(session) -> str:
    """The conversation's name, plainly a quotation: its people and its agent choose it, so it can neither close
    its own quotes nor bring a link into canopy's words. None for a sensitive one, which canopy never names."""
    if sensitivity.is_sensitive(session):
        return ""
    words = " ".join(re.sub(r"[“”\"]|https?://\S*", " ", session.title or "").split())
    return f" “{words[:80]}”" if words else ""


def started_by(turn) -> str:
    """Who set the turn that asked going, in words."""
    person = turn_asker.asking_person(turn)
    if person is not None:
        return f"started by {person.email}"
    accountable = turn_asker.accountable_person(turn)
    whose = f" set up by {accountable.email}" if accountable is not None else ""
    if turn.initiator_via == "schedule" or turn.origin == turn.ORIGIN_CANOPY_SCHEDULER:
        return f"started by a schedule{whose}"
    if turn.initiator_kind == "system":
        return f"started by canopy ({turn.initiator_via or 'no person asked'}){whose}"
    return "with no person canopy can vouch for behind it"


def asked_by(row: AgentAwsRoleRequest) -> str:
    """The plan's line on whose the grant will be."""
    if row.asked_from == AgentAwsRoleRequest.PERSON:
        who = getattr(row.requested_by, "email", "") or "someone"
        return (f"Asked by {who} with their own token, in no conversation: only their own token can use it, and "
                f"none of {row.agent.display_name}'s conversations can")
    session = aws_askers.session_of(row)
    how = started_by(row.turn) if row.turn is not None else "whose run is gone"
    where = (f"the conversation{_titled(session)} ({how}): {session_url(session)}" if session is not None
             else f"one run ({how}) whose conversation canopy has not recorded yet")
    return f"Only the conversation that asked can use it, no other of {row.agent.display_name}'s. It is {where}"


def already_held(row: AgentAwsRoleRequest) -> str:
    """The plan's line when whoever asks held a live grant for the same role as they asked, or "": what a second
    approval adds is then only time, unless what they held is limited to other calls."""
    session = aws_askers.session_of(row)
    asker = aws_askers.Asker(row.asked_from, session_id=getattr(session, "pk", None), turn=row.turn,
                             user=row.requested_by)
    grants = [each for delivery in AgentAwsRoleRequest.DELIVERIES
              for each in aws_grants.live_grants(row.agent, row.role, asker, delivery=delivery) if each.pk != row.pk]
    if not grants:
        return ""
    held = (next((each for each in grants if not each.limits), None)
            or next((each for each in grants if each.limits and row.limits
                     and aws_limits.session_policy(each.limits) == aws_limits.session_policy(row.limits)), None))
    if held is not None:
        limited = " limited to these same calls" if held.limits else ""
        return (f"When this was asked, whoever asked already held {row.role}{limited}, until "
                f"{held.expires_at.astimezone(dt.UTC):%d %b %H:%M} UTC: approving adds time, not access, and "
                "declining does not take that away")
    return (f"When this was asked, whoever asked already held {row.role} for other calls: "
            + " / ".join(f"{aws_limits.grant_words(each)} (until {each.expires_at.astimezone(dt.UTC):%d %b %H:%M} UTC)"
                         for each in grants)
            + ". Approving adds what this request lists, and declining does not take those away")


def _calls(row: AgentAwsRoleRequest) -> str:
    """What the title calls the named actions."""
    loose = aws_limits.loosely_held(row.limits)
    stack = ", and CloudFormation use the stack's own role," if aws_limits.cloudformation_acts(row.limits) == "said" else ""
    if len(row.limits) == 1:
        return (loose[0] if loose else aws_limits.short(row.limits[0]["action"])) + stack
    return (f"{len(row.limits)} named AWS actions"
            + (f" ({', '.join(loose[:2])}{' and more' if len(loose) > 2 else ''})" if loose else "") + stack)


#: What the summary and the plan say of CloudFormation, by `aws_limits.cloudformation_acts`: a session policy holds the
#: keys, never a role the stack has of its own.
_STACK_ROLE = {"said": "CloudFormation then acts with the stack's own role, and can do things that are not listed.",
               "maybe": "If the stack has a role of its own, CloudFormation acts with that one, and can do things that are not listed."}


def keys_can(row: AgentAwsRoleRequest, what: str) -> list[str]:
    """The plan's lines on what the keys can do: the calls they are held to, or everything the role can."""
    if not row.limits:
        never = aws_grants.never(row.role)
        return [f"What {row.role} can do: {what}",
                *([f"What {row.role} can never do, so approving it for one of these gives nothing: "
                   + "; ".join(never)] if never else []),
                "AWS allows everything the role can do, not only what the reason describes: the reason is a "
                "promise, and nothing enforces it"]
    further = aws_limits.reaches_further(row.limits)
    acts = aws_limits.cloudformation_acts(row.limits)
    return ["The keys themselves can make only these calls. What CloudFormation then does may not be held to them:" if acts
            else "The keys can do only this, and AWS refuses everything else:",
            *(aws_limits.says(each) for each in row.limits),
            *([f"What {', '.join(further)} may set off is not held to this list: a command, task or job has the rights of "
               "the machine or role it runs as, and a role or secret it opens has its own"] if further else []),
            *([f"CloudFormation can do anything the stack's own role allows{', if it has one' if acts == 'maybe' else ''}, also "
               f"things {row.role} never can. canopy has not checked which role that is"] if acts else []),
            f"{row.role} itself can do much more; these keys cannot. The reason is a promise, but this list is enforced"
            + (" on the keys, not on CloudFormation" if acts else "")]


def is_agent_login(user) -> bool:
    return Agent.objects.filter(user_id=getattr(user, "pk", None)).exists()


@register
class AgentAwsRole(Kind):
    slug = SLUG
    label = "Let an agent take an AWS role"
    params_model = Params
    needs = ("an owner or superuser of the agent's workspace, or a canopy superuser who is a member of it, "
             "with a passkey confirmation")
    does = ("Lets the one conversation of the agent that asked take the named AWS role for the minutes asked, held to the "
            "AWS actions its request names when it names any, "
            "from the moment "
            "it is approved. Each set of keys lasts at most an hour (two when the request says the work is long-running) and never past the grant, and AWS "
            "names the agent on every call. The approver, a workspace owner or the conversation itself can end it early.")
    step_up = True

    def describe(self, p: Params) -> Described:
        row = _row(p.request)
        agent = row.agent
        name = agent.display_name
        arn = aws_grants.roles().get(row.role, "")
        what = aws_grants.summary(row.role) or "(canopy has no summary for this role)"
        lasts = duration_words(row.minutes)
        keys_last = duration_words(row.keys_minutes) + (
            " instead of the usual hour, because the agent says one step of this work runs longer" if row.long_running else "")
        sealed = row.delivery == AgentAwsRoleRequest.SEALED
        how = ("Your browser makes the keys with the role's sealed key, after your passkey touch, and seals them "
               f"to {name}'s machines: canopy-web never holds a usable key"
               if sealed else "canopy-web makes the keys with its own AWS role")
        held = already_held(row)
        return Described(
            workspace=agent.workspace_id,
            title=(f"Let {name} call {_calls(row)} with the AWS role {row.role} for {lasts}" if row.limits
                   else f"Let {name} take the AWS role {row.role} for {lasts}"),
            summary=(f"One conversation of {name} could make only the AWS calls listed below, for {lasts} from your "
                     "approval. " + (_STACK_ROLE.get(aws_limits.cloudformation_acts(row.limits)) or "AWS refuses every other call.")
                     if row.limits else
                     f"One conversation of {name} could use the AWS role {row.role} for {lasts} from your approval. {what}"),
            plan=[f"The agent {name} ({agent.workspace_id}) may take the AWS role {row.role}"
                  + (f" ({arn})" if arn else ""),
                  asked_by(row),
                  *keys_can(row, what),
                  *([held] if held else []),
                  (f"For {lasts} from your approval; each set of keys your browser makes lasts at most {keys_last} "
                   "(a longer grant gets new keys from this page) and never past that"
                   if sealed else
                   f"For {lasts} from your approval; each set of keys lasts at most {keys_last} and never past that"),
                  how,
                  f"AWS records every call as canopy-agent-{agent.slug}",
                  "You or an owner of the workspace can revoke it at any time; keys already handed out "
                  "last until their own expiry",
                  "Approving needs your passkey"],
            scopes=[f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"],
            about_email=(getattr(agent.user, "email", "") or "").lower())

    def may_approve(self, user, p: Params, d: Described) -> bool:
        if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", True):
            return False
        if is_agent_login(user):  # never an agent: not the one asking, not another
            return False
        if d.about_email and (user.email or "").lower() == d.about_email:
            return False
        if not (bool(user.is_superuser) or perms.can(user, d.workspace, perms.OWN)):
            return False
        row = _row(p.request)
        # A sealed grant is useless unless its approver's browser can make the session.
        return row.delivery != AgentAwsRoleRequest.SEALED or aws_sealed.may_mint(user, row.role)

    def lacks(self, user, p: Params, d: Described, *, to_them: bool = False) -> str:
        row = _row(p.request)
        if (is_agent_login(user) or not (user.is_superuser or perms.can(user, d.workspace, perms.OWN))
                or row.delivery != AgentAwsRoleRequest.SEALED or aws_sealed.may_mint(user, row.role)):
            return ""
        return (f"the keys for {row.role} are made in the approver's browser with that role's sealed approver key, and "
                f"{'you hold' if to_them else 'they hold'} no copy of it. Only someone who holds it can approve this")

    def client_step(self, p: Params) -> dict | None:
        row = _row(p.request)
        if row.delivery != AgentAwsRoleRequest.SEALED:
            return None
        return {"name": "aws.sealed_session", "agent": row.agent.slug, "request": row.pk}

    def attachment(self, p: Params, raw: dict | None) -> SealedSession | None:
        """A sealed grant is approved together with its session, so it is never approved and left
        without keys: required for one, refused for a custodial one. Checked before anything runs."""
        row = _row(p.request)
        if not row.asked_from:
            raise KindError("this was asked before canopy recorded which conversation asks, so no conversation could "
                            "use it; the agent can ask again")
        if row.delivery != AgentAwsRoleRequest.SEALED:
            return super().attachment(p, raw)
        if not raw:
            raise KindError("a sealed AWS grant is approved with its session, sealed in your browser to the "
                            "agent's machines (the request's page makes it)")
        try:
            session = SealedSession.model_validate(raw)
            aws_sealed.check_devices(session.value_zk, row.agent, aws_sealed.SESSION_NAME)
        except (ValidationError, aws_sealed.SealedError) as exc:
            raise KindError(f"the sealed session: {exc}") from exc
        return session

    def execute(self, user, p: Params, request, *, attachment: SealedSession | None = None) -> dict:
        row = AgentAwsRoleRequest.objects.select_for_update().filter(pk=p.request).first()
        if row is None or row.approval_id != request.pk:
            raise ExecError("This approval is not the one filed for that AWS role request.")
        if row.status != AgentAwsRoleRequest.PENDING:
            raise ExecError(f"That AWS role request is {row.status}, not waiting for approval.")
        if row.role not in aws_grants.roles() or not aws_grants.is_fenced(row.role):
            raise ExecError(f"canopy no longer fences the AWS role {row.role}; nothing to approve.")
        now = timezone.now()
        row.status = AgentAwsRoleRequest.APPROVED
        row.approved_by = user
        row.approved_at = now
        row.expires_at = now + dt.timedelta(minutes=row.minutes)
        row.save(update_fields=["status", "approved_by", "approved_at", "expires_at"])
        if attachment is not None:
            try:
                aws_sealed.store_session(row, attachment.value_zk, attachment.expires_at)
            except aws_sealed.SealedError as exc:
                raise ExecError(str(exc)) from exc
            zk_endorse.add_with_approval(row.agent, user=user, items=attachment.endorsements)
        return {"request": row.pk, "agent": row.agent.slug, "role": row.role,
                "expires_at": row.expires_at.isoformat(), "sealed_session": attachment is not None}
