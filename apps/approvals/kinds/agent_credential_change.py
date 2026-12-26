"""Kind: set or delete named values in an agent's own vault, as the agent asked.

Filed by `POST /api/agents/{slug}/credential-requests` (`apps/approvals/api_credential_changes.py`),
never by hand: its one param is the server-made `AgentCredentialChange`, which holds the names, what
happens to each, and each value sealed to the agent's readers. The bar is the one `PUT /credentials`
sets — someone who manages the agent's vault (`credential_changes.may_manage`) — with a passkey touch
made for this request, never an agent's login. A request that sets values has a `client_step`
(`vault.credential_change`): in that same touch the approver's browser opens each sealed value and
encrypts it under the vault key, and the approval carries those `zk1` values (`attachment`), which
`execute` stores. The rules: `apps/agents/credentials/credential_changes.py`.
"""
from __future__ import annotations

import datetime as dt

from pydantic import Field, ValidationError

from apps.agents.credentials import credential_changes as cc
from apps.agents.credentials import pat_rotation
from apps.agents.credentials.zk import MAX_VALUE_ZK_LEN, ZkError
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


class VaultKeyValue(StrictModel):
    name: str = Field(max_length=120)
    value_zk: str = Field(max_length=MAX_VALUE_ZK_LEN)


class VaultKeyValues(StrictModel):
    """What the approver's browser sends with its approval: each value the request sets, opened
    from its sealed form and encrypted under the agent's vault key (`zk1`) at `kv`."""

    kv: int
    values: list[VaultKeyValue] = Field(max_length=cc.MAX_NAMES)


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


def _after(row: AgentCredentialChange) -> str:
    """What the title opens with when an earlier request set the same name (`cc.previous`), so this one
    is not taken for it; "" when none did. In UTC: a title goes to people in any time zone, and the
    page says it in the reader's own (`replaces`)."""
    prior = cc.previous(row)
    if prior is None:
        return ""
    at = f"{(prior.decided_at or prior.created_at).astimezone(dt.UTC):%d %b %H:%M} UTC"
    if prior.status == AgentCredentialChange.PENDING:
        return f"Another request, not the one asked {at}: "
    failed = " (it failed)" if prior.status == AgentCredentialChange.FAILED else ""
    return f"Replaces the one approved {at}{failed}: "


def _login_described(row: AgentCredentialChange, name: str, scopes: list[str], about: str) -> Described:
    """The card for a login canopy-web itself made and filed (`pat_rotation`): what it is and why, in plain
    words, since no agent wrote a reason for it."""
    fingerprint = next((c.get("fingerprint", "") for c in row.changes), "")
    store = ("Your browser stores the new login in the agent's vault, encrypted; nobody sees it. That is why this "
             "needs a person: canopy cannot write to the vault itself")
    audit_line = f"Recorded in the settings audit under your name (CANOPY_WEB_PAT, fingerprint {fingerprint})"
    if row.purpose == pat_rotation.LOGIN:
        return Described(
            workspace=row.agent.workspace_id, title=f"Give {name} its canopy login"[:300],
            summary=f"canopy made a login for {name}, so it can use canopy as itself. It works once you approve.",
            plan=[f"Why: {row.reason}", store, audit_line], scopes=scopes, about_email=about,
            if_declined=f"The new login is cancelled, and {name} does not get it.")
    return Described(
        workspace=row.agent.workspace_id, title=f"Renew {name}'s canopy login"[:300],
        summary=(f"canopy made {name} a new login to replace its current one. Logins are replaced regularly so a "
                 f"leaked copy stops working. {name}'s access does not change."),
        plan=[f"Why now: {row.reason}", store,
              "The current login keeps working for 24 hours after you approve, then stops", audit_line],
        scopes=scopes, about_email=about,
        if_declined=(f"The new login is cancelled and {name} keeps its current one. If this was a scheduled renewal, "
                     f"canopy asks again after {pat_rotation.DECLINED_RETRY_AFTER.days} days."))


@register
class AgentCredentialChangeKind(Kind):
    slug = SLUG
    label = "Change values in an agent's vault"
    params_model = Params
    needs = ("someone who manages the agent's vault (its admin and an owner or admin of its vault), "
             "with a passkey confirmation")
    does = ("Sets and deletes exactly the named values in the agent's own vault, as the agent asked. The "
            "values were sealed to the agent's readers when it asked, and the approver's browser writes them "
            "under the vault key, so canopy-web never holds one in plaintext and the approver never sees one, "
            "unless the agent filed it as non-secret configuration.")
    step_up = True

    def describe(self, p: Params) -> Described:
        row = _row(p.request)
        agent = row.agent
        name = agent.name or agent.slug
        scopes = [f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"]
        about = (getattr(agent.user, "email", "") or "").lower()
        if row.purpose in pat_rotation.PURPOSES:
            return _login_described(row, name, scopes, about)
        after = _after(row)
        title = _title(row)
        lines = [f"{c['name']}: {cc.word(c)}; {cc.describe_value(c)}" for c in row.changes]
        return Described(
            workspace=agent.workspace_id,
            title=f"{after}{title[0].lower()}{title[1:]}"[:300] if after else title[:300],
            summary=(f"{name} asks to change {len(row.changes)} value{'s' if len(row.changes) != 1 else ''} in its "
                     "own vault. Approving writes exactly these, as you; secret values stay hidden from everyone."),
            plan=[f"The agent {name} ({agent.workspace_id}) gets these changes in its own vault:", *lines,
                  ("Your browser opens each new or changed value and stores it encrypted under the agent's "
                   "vault key, so every machine and person who holds that key can read it; canopy-web never "
                   "held it in plaintext after the agent asked"
                   if cc.needs_vault_key_values(row) else
                   "Each new or changed value is stored exactly as the agent sent it, sealed to the agent's "
                   "readers when it asked; canopy-web never held it in plaintext after that moment"),
                  "Recorded in the settings audit under your name",
                  "Approving needs your passkey, as changing the vault by hand does"],
            scopes=scopes, about_email=about)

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

    def replaces(self, p: Params) -> dict | None:
        row = _row(p.request)
        prior = cc.previous(row)
        if prior is None or prior.approval is None:
            return None
        return {"request": prior.approval, "names": sorted(set(row.names(cc.SET)) & set(prior.names(cc.SET)))}

    def client_step(self, p: Params) -> dict | None:
        row = _row(p.request)
        if row.status != AgentCredentialChange.PENDING or not cc.needs_vault_key_values(row):
            return None
        return {"name": "vault.credential_change", "agent": row.agent.slug, "request": row.pk}

    def attachment(self, p: Params, raw: dict | None) -> VaultKeyValues | None:
        """A request that sets values is approved together with them, encrypted under the vault key
        in the approver's browser: required for one, refused for one that only deletes (or whose
        agent has no vault key yet). Checked before anything runs."""
        row = _row(p.request)
        if not cc.needs_vault_key_values(row):
            return super().attachment(p, raw)
        if not raw:
            raise KindError("a change that sets values is approved with them written under the agent's vault key "
                            "in your browser (the request's page does it)")
        try:
            got = VaultKeyValues.model_validate(raw)
            cc.check_vault_key_values(row, got.kv, got.values)
        except ValidationError as exc:
            raise KindError(f"the values: {exc.errors()[0].get('msg', 'not valid')}") from exc
        except cc.ChangeError as exc:
            raise KindError(f"the values: {exc}") from exc
        return got

    def execute(self, user, p: Params, request, *, attachment: VaultKeyValues | None = None) -> dict:
        row = AgentCredentialChange.objects.select_for_update(of=("self",)).select_related("agent").filter(pk=p.request).first()
        if row is None or row.approval_id != request.pk:
            raise ExecError("This approval is not the one filed for that credential change.")
        if row.status != AgentCredentialChange.PENDING:
            raise ExecError(f"That credential change is {row.status}, not waiting for approval.")
        try:
            done = cc.apply(row, user, values=attachment.values if attachment is not None else None)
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
