"""Kind: set or delete named values in an agent's own vault, as the agent asked.

Filed by `POST /api/agents/{slug}/credential-requests` (`apps/approvals/api_credential_changes.py`),
never by hand: its one param is the server-made `AgentCredentialChange`, which holds the names, what
happens to each, and each value sealed to the agent's readers. The bar is the one `PUT /credentials`
sets — someone who manages the agent's vault (`credential_changes.may_manage`) — with a passkey touch
made for this request, never an agent's login. The rules: `apps/agents/credentials/credential_changes.py`.
"""
from __future__ import annotations

from apps.agents.credentials import credential_changes as cc
from apps.agents.credentials.zk import ZkError
from apps.agents.models import AgentCredentialChange
from apps.approvals.models import ApprovalRequest
from apps.common.schemas import StrictModel
from apps.events import audit

from . import Described, ExecError, Kind, KindError, register
from .agent_admin import agent_recipients

SLUG = "agent.credential_change"

_CLOSED = {ApprovalRequest.DECLINED: AgentCredentialChange.DECLINED,
           ApprovalRequest.CANCELLED: AgentCredentialChange.CANCELLED,
           ApprovalRequest.EXPIRED: AgentCredentialChange.EXPIRED,
           ApprovalRequest.FAILED: AgentCredentialChange.FAILED}


class Params(StrictModel):
    request: int


def _row(pk: int) -> AgentCredentialChange:
    row = AgentCredentialChange.objects.select_related("agent", "agent__user").filter(pk=pk).first()
    if row is None:
        raise KindError(f"there is no credential change request {pk}")
    return row


def _title(row: AgentCredentialChange) -> str:
    name = row.agent.name or row.agent.slug
    sets, deletes = row.names(cc.SET), row.names(cc.DELETE)
    parts = ([f"set {', '.join(sets)}"] if sets else []) + ([f"delete {', '.join(deletes)}"] if deletes else [])
    return f"Change {name}'s vault: {'; '.join(parts)}"


@register
class AgentCredentialChangeKind(Kind):
    slug = SLUG
    label = "Change values in an agent's vault"
    params_model = Params
    needs = ("someone who manages the agent's vault (its admin and an owner or admin of its vault), "
             "with a passkey confirmation")
    does = ("Sets and deletes exactly the named values in the agent's own vault, as the agent asked. The "
            "values were sealed to the agent's readers when it asked, so canopy-web never holds one in "
            "plaintext and the approver never sees one, unless the agent filed it as non-secret configuration.")
    step_up = True

    def describe(self, p: Params) -> Described:
        row = _row(p.request)
        agent = row.agent
        name = agent.name or agent.slug
        lines = [f"{c['name']}: {cc.word(c)}; {cc.describe_value(c)}" for c in row.changes]
        return Described(
            workspace=agent.workspace_id,
            title=_title(row)[:300],
            summary=(f"{name} asks to change {len(row.changes)} value{'s' if len(row.changes) != 1 else ''} in its "
                     "own vault. Approving writes exactly these, as you; secret values stay hidden from everyone."),
            plan=[f"The agent {name} ({agent.workspace_id}) gets these changes in its own vault:", *lines,
                  "Each new or changed value is stored exactly as the agent sent it, sealed to the agent's "
                  "readers when it asked; canopy-web never held it in plaintext after that moment",
                  "Recorded in the settings audit under your name",
                  "Approving needs your passkey, as changing the vault by hand does"],
            scopes=[f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"],
            about_email=(getattr(agent.user, "email", "") or "").lower())

    def may_approve(self, user, p: Params, d: Described) -> bool:
        if d.about_email and (getattr(user, "email", "") or "").lower() == d.about_email:
            return False
        return cc.may_manage(_row(p.request).agent, user)

    def recipients(self, p: Params, d: Described) -> list:
        return agent_recipients(_row(p.request).agent, self.approvers(p, d))

    def lapsed(self, p: Params) -> str | None:
        try:
            row = _row(p.request)
        except KindError:
            return "the request is gone"
        if row.status != AgentCredentialChange.PENDING:
            return f"the request is {row.status}"
        return cc.lapsed(row)

    def execute(self, user, p: Params, request) -> dict:
        row = AgentCredentialChange.objects.select_for_update(of=("self",)).select_related("agent").filter(pk=p.request).first()
        if row is None or row.approval_id != request.pk:
            raise ExecError("This approval is not the one filed for that credential change.")
        if row.status != AgentCredentialChange.PENDING:
            raise ExecError(f"That credential change is {row.status}, not waiting for approval.")
        try:
            done = cc.apply(row, user)
        except (ZkError, cc.ChangeError) as exc:
            raise ExecError(f"Nothing was changed: {exc}") from exc
        audit.note_change(scope=f"agent-credentials:{row.agent.slug}", before=done["before"], after=done["after"],
                          workspace=row.agent.workspace,
                          summary=f"{_title(row)} (approved request {request.key})"[:300])
        return {"request": row.pk, "agent": row.agent.slug, "set": done["set"], "deleted": done["deleted"],
                "new": done["new"]}

    def closed(self, p: Params, request) -> None:
        row = AgentCredentialChange.objects.select_for_update().filter(pk=p.request).first()
        if row is None or row.approval_id != request.pk:
            return
        cc.close(row, _CLOSED.get(request.status, AgentCredentialChange.CANCELLED), user=request.decided_by,
                 error=request.error)
