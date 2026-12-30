"""The kinds of thing a person can be asked to approve — a closed, hard-coded set.

A kind is Python, not prose: typed `params`, a `describe()` that renders what approving will do
from those same params, a `may_approve()` that says who holds the authority, and an `execute()`
that does it AS the approver. Nothing about what runs comes from the requester's wording, and no
model is involved in approving. A new kind is a new module here, registered with `@register`.

    @register
    class WorkspaceMemberAdd(Kind):
        slug = "workspace.member.add"
        label = "Add someone to a workspace"
        params_model = Params
        needs = "an admin or owner of the workspace"
        def describe(self, p): ...
        def may_approve(self, user, p, d): ...
        def execute(self, user, p, request): ...
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from django.contrib.auth import get_user_model
from pydantic import BaseModel, ValidationError

from apps.agents.models import Agent
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership


class KindError(ValueError):
    """The request cannot be filed: an unknown kind, bad params, or something it names is not there."""


class ExecError(Exception):
    """Approving was refused by the system itself (the person is already there, the target is gone,
    the approver's authority does not cover it). The message is shown to the approver."""


@dataclass(frozen=True)
class Described:
    """What approving will do, as the server renders it from the params."""

    workspace: str
    title: str
    summary: str
    plan: list[str]
    scopes: list[str]
    #: The person the action is about. They never approve their own request.
    about_email: str = ""
    #: What declining does, when "nothing happens" is not the whole answer.
    if_declined: str = ""


class Kind:
    """Subclass, set the class attributes, implement the three methods, and `@register`."""

    slug: str = ""
    label: str = ""
    params_model: type[BaseModel] = BaseModel
    #: In words: who can approve this ("an admin or owner of the workspace").
    needs: str = ""
    #: A line for the catalog: what the handler does.
    does: str = ""
    #: Approving needs a passkey touch made for THIS request, in a browser (`api.finish_approve_approval`);
    #: a recent step-up for something else is not one. Only the web page can supply it: `decide`, a Slack
    #: click and an alert button are refused.
    step_up: bool = False
    #: Approving with that touch also counts as a step-up of the browser session, as any passkey
    #: confirmation does: for a kind whose page goes on, right after, to write what was approved
    #: through routes that need one (`fleet.new_key`), so the person is not asked to touch twice.
    steps_up_session: bool = False
    #: Addressed to ONE person, about their own authority (an agent acting as them): only that person
    #: sees or decides it, whatever their workspaces, on its personal page (`/approvals/<id>`); it is
    #: filed only by its own route, never `POST /api/approvals/`. `approvers` names that person.
    personal: bool = False
    #: Filed only by its own route, which checks rails the params alone cannot carry (who is asking,
    #: for which agent's vault); `POST /api/approvals/` refuses it.
    own_route: bool = False
    #: What the filer must hold in the workspace, on top of working there, for a kind whose refusals tell what only some
    #: members may see (`api.file_approval`).
    files_with: str = perms.AGENT_WORK
    #: Its page is for its one person's own browser alone, with `personal`: to any token (their own, an agent's, one that
    #: reads as them) the request is not there, it raises no alert, and a Slack message, push or email about it says that
    #: something waits, never the words (`delivery.outside`); the settings log keeps its key alone (`kept_out`). For one whose
    #: words canopy must not hand an agent before the yes. It hides nothing the agent can read elsewhere.
    browser_only: bool = False
    #: The conversation it was filed from is told how it ended (`asker.tell`). False for a kind that says
    #: it its own way, and only for a yes (`act_as_news`).
    tells_asker: bool = True
    #: ... and, when it could not be done or lapsed, why. False when the reason is for the person's eyes only.
    tells_asker_why: bool = True

    def describe(self, p) -> Described:  # pragma: no cover — abstract
        raise NotImplementedError

    def may_approve(self, user, p, d: Described) -> bool:  # pragma: no cover — abstract
        raise NotImplementedError

    def execute(self, user, p, request) -> dict:  # pragma: no cover — abstract
        raise NotImplementedError

    def choices(self, p) -> list[tuple[str, str]]:
        """What the approver picks between when approving ((value, button label), the first offered
        first), or [] when approving is one yes. A kind with choices gets the picked value as
        `execute(..., choice=)`; `services.decide` refuses any other value."""
        return []

    def client_step(self, p) -> dict | None:
        """Work the approval page does in the approver's browser before approving (`name` plus the
        kind's own ids), for a kind whose approval needs something only the browser can do — making
        a sealed AWS session (`agent.aws_role`, delivery sealed). None for most kinds."""
        return None

    def attachment(self, p, raw: dict | None):
        """What only the approver's browser can supply, sent with their passkey assertion
        (`api.finish_approve_approval`) and handed to `execute(..., attachment=)` in the same
        transaction as the approval — a sealed AWS session (`agent.aws_role`). Validate `raw` and
        return what `execute` takes, or raise KindError (the approval is then refused, not run).
        A kind that takes none refuses any."""
        if raw:
            raise KindError(f"{self.slug} takes nothing with its approval")
        return None

    def replaces(self, p) -> dict | None:
        """The earlier request this one follows for the same thing, which a person could take it for:
        `{"request": ApprovalRequest, "names": [what both are about]}`, or None. The page says so
        first; the kind says it in `title` too, for the channels that show little else."""
        return None

    def lapsed(self, p) -> str | None:
        """Why a pending request can no longer be approved (what it asks for is gone or over), or None.
        `services.expire_due` closes a lapsed request as expired, and the page and the asking
        conversation show this reason after "because": write it as a plain clause."""
        return None

    def closed(self, p, request) -> None:
        """Called once a request closes without its handler's work standing (declined, withdrawn, expired,
        or failed: the handler refused and its writes were rolled back), in the same transaction, for a
        kind that keeps its own record of the ask."""

    def recipients(self, p, d: Described) -> list:
        """Who is TOLD: the people accountable for this, not everyone who could approve it.

        By default the workspace's own (direct) members who hold the authority — Connect's admins, not
        the parent organisation's owners reaching it by inheritance — and only if there are none, all
        who could approve. A kind with a better answer (an agent's owner) overrides this."""
        approvers = self.approvers(p, d)
        direct = set(WorkspaceMembership.objects.filter(
            workspace_id=d.workspace, user__in=approvers).values_list("user_id", flat=True))
        return [u for u in approvers if u.pk in direct] or approvers

    def could_otherwise(self, user, p, d: Described) -> bool:
        """Whether `user` could approve this if it were about somebody else: only then is being its subject (or having
        a closed account) the reason they can't. It never lets anyone approve."""
        return self.may_approve(user, p, replace(d, about_email=""))

    def own_request(self, p, d: Described, *, to_them: bool = False) -> str:
        """Why the person the request is about (`d.about_email`) is refused as its approver, for the caller
        who filed it: `needs` alone misleads when they do hold that authority. Asked only of somebody who does
        (`could_otherwise`). `to_them`: said to that person instead."""
        if to_them:
            return "it is about you, and nobody approves a request about themselves"
        return f"the request is about them ({d.about_email}), and nobody approves a request about themselves"

    def lacks(self, user, p, d: Described, *, to_them: bool = False) -> str:
        """What `user`, who meets the rule in `needs`, still lacks to approve this one, for a kind that asks more of
        some requests; "" when the rule itself is the reason. `to_them`: said to that person instead."""
        return ""

    def cannot_work(self, p) -> str:
        """Why `execute` would refuse this one however it is approved, "" when it would not: asked only when a request
        is filed, so one already waiting can still be declined."""
        return ""

    def approvers(self, p, d: Described) -> list:
        """The people who could approve it, strongest authority first."""
        ws = Workspace.objects.filter(slug=d.workspace).first()
        if ws is None:
            return []
        bots = set(Agent.objects.filter(user__isnull=False).values_list("user_id", flat=True))
        rows = [m for m in wsvc.effective_memberships(ws) if m.user_id not in bots and m.user.is_active]
        out = []
        for m in rows:
            if d.about_email and (m.user.email or "").lower() == d.about_email.lower():
                continue
            if self.may_approve(m.user, p, d):
                out.append(m.user)
        return sorted(out, key=lambda u: u.pk)


REGISTRY: dict[str, Kind] = {}


def register(cls):
    kind = cls()
    if not kind.slug or kind.slug in REGISTRY:
        raise RuntimeError(f"approval kind {kind.slug!r} is empty or registered twice")
    REGISTRY[kind.slug] = kind
    return cls


def get(key: str) -> Kind:
    _load()
    kind = REGISTRY.get(key)
    if kind is None:
        raise KindError(f"unknown kind {key!r}; the kinds are: {', '.join(sorted(REGISTRY))}")
    return kind


def is_personal(key: str) -> bool:
    """Whether a request of kind `key` is addressed to one person (`Kind.personal`); an unknown kind is not."""
    try:
        return get(key).personal
    except KindError:
        return False


def is_browser_only(key: str) -> bool:
    """Whether a request of kind `key` is shown to its person's own browser alone (`Kind.browser_only`)."""
    try:
        return get(key).browser_only
    except KindError:
        return False


def key_reserved_for(idempotency_key: str) -> str:
    """The start of `idempotency_key` when it names requests only a kind's own route files (`<slug>:`), else "". Such a
    key can be guessed (it ends in a row's id), so nobody else may file a request under it first."""
    return next((f"{k.slug}:" for k in all_kinds() if (k.personal or k.own_route)
                 and idempotency_key.startswith(f"{k.slug}:")), "")


def needs_step_up(key: str) -> bool:
    """Whether approving a request of kind `key` needs a passkey (`Kind.step_up`); an unknown kind does not."""
    try:
        return get(key).step_up
    except KindError:
        return False


def parse(key: str, params: dict):
    """(kind, validated params) — or KindError saying what is wrong, in words an agent can fix."""
    kind = get(key)
    try:
        return kind, kind.params_model.model_validate(params or {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(x) for x in e['loc']) or 'params'}: {e['msg']}"
                             for e in exc.errors())
        raise KindError(f"bad params for {key}: {problems}") from None


def all_kinds() -> list[Kind]:
    _load()
    return list(REGISTRY.values())


def catalog() -> list[dict]:
    _load()
    return [{"key": k.slug, "label": k.label, "needs": k.needs, "does": k.does,
             "params_schema": k.params_model.model_json_schema()}
            for k in sorted(REGISTRY.values(), key=lambda k: k.slug)]


def user_by_email(email: str):
    return get_user_model().objects.filter(email__iexact=(email or "").strip(), is_active=True).first()


def account_email(email: str) -> str:
    """The main address of the account `email` is a confirmed address of, lowercased; else `email` itself.
    Approvals compare people by it, so a person named by another of their addresses is still that person."""
    from apps.contacts.services import user_for_verified_email

    email = (email or "").strip().lower()
    user = user_by_email(email) or (user_for_verified_email(email) if email else None)
    return (user.email or email).lower() if user is not None else email


def user_by_pk(pk):
    return get_user_model().objects.filter(pk=pk, is_active=True).first()


_loaded = False


def _load() -> None:
    """Import every kind module once (they register themselves)."""
    global _loaded
    if _loaded:
        return
    from . import (  # noqa: F401, PLC0415 — registers the kinds
        agent_act_as, agent_admin, agent_aws_role, agent_credential_change, agent_outbound, agent_turns,
        agent_own_chat_note, agent_work_request,
        fleet_new_key, host_site_change, host_site_connect,
        test_account_adopt, vault_attach, workspace_members)

    _loaded = True
