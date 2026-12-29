"""An agent asks for a declared secret; a person answers with ciphertext.


The agent's session calls `request_agent_secret` (a route, so an MCP tool too)
and the chat shows a seal card under that tool call. A person who holds the
agent's vault key (a current member wrap, `zk.current_member_wrap`) writes the
value under it (`zk1`), so it enters the vault readable by every holder of the
key (docs/architecture/vault.md § How a value enters a vault). Anyone else who
may answer seals it in their browser to the agent's endorsed recipients
(`zks1`, zk-v1 §6/§7). Only that ciphertext is sent. Nothing here — model,
route or tool result — ever carries a value: a request has a name, a reason,
what the value will be used for, what else it opens, and a status. The last two
are the agent's own words, required and shown on the card (`_said`): canopy
does not judge whether a narrower value exists.

Who may answer (`may_answer`), the "secret writer" gate:

* an agent admin — fill or replace;
* a person who can WRITE to the session the request was asked from, and is a
  member of the agent's workspace — fill a MISSING value only. Replacing a
  stored token with one the attacker controls is an integrity attack even with
  nothing read, so replacing stays admin-only;
* never an agent's own login, not even its own agent's: a prompt-injected agent
  must not be able to "answer" its request with a token it was handed.

A contact's chat (`Session.contact`) never carries a request: a contact is
anonymous to Django and can't answer one, so the agent is refused there
(409 `contact_chat`) and told to ask its owner instead. The contact route
doesn't annotate `secret_request` on rows either (`contacts/contact_api.py`).
"""
from __future__ import annotations

import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.canopy_sessions import access, staleness
from apps.canopy_sessions.models import Message
from apps.harness import initiator, provenance, turn_asker
from apps.workspaces import links
from apps.workspaces import services as wsvc

from .. import services
from ..models import Agent, AgentCredential, AgentSecretRequest
from . import accounts, delegations, google_mint, zk
from .zk import ZkError
from .zk_seal import is_sealed

TTL = timedelta(hours=24)


class RequestError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def is_agent_login(user) -> bool:

    return bool(getattr(user, "is_authenticated", False)) and Agent.objects.filter(user=user).exists()


def _declared(agent, name: str, *, visitors: bool = False) -> str:
    """`name` when the agent declares it, else the refusal. `visitors`: asked for a visitor, or in their chat (`_visitors_chat`),
    where a lent credential's refusal names no person."""

    name = (name or "").strip()
    declared = services.declared_credential_names(agent)
    if name not in declared:
        lent = accounts.delegated_entries(agent).filter(name=name).first()
        github = _is_github_token(agent, name)
        if visitors and (github or lent is not None):
            raise RequestError(409, "contact_chat",
                               f"a visitor asked for this, or reads this chat, and can't be asked for {agent.slug}'s secrets, and {name} "
                               f"is a person's own, lent to {agent.slug}. Don't ask for {name} in the conversation, or "
                               f"say whose it is; tell them it isn't set up yet, and have an admin of {agent.slug} "
                               f"replace it at {_accounts_page(agent)}")
        if github:
            raise RequestError(422, "not_declared", _lent_github(agent, name))
        if lent is not None:
            raise RequestError(422, "not_declared",
                               f"{name} is not a secret {agent.slug} declares in its vault: {_lent_other(agent, lent)}")
    if name not in declared:
        raise RequestError(422, "not_declared",
                           f"{name or '(empty)'} is not a secret {agent.slug} declares in its vault"
                           + (f" (declared: {', '.join(sorted(declared))})" if declared
                              else " — it declares none")
                           + ". Storing a value declares its name: the agent's owner or an admin adds it on the "
                           "agent's Security tab. If you hold the value yourself, ask them to store it: "
                           f"`canopy agent cred request --agent {agent.slug} --set NAME=- --reason ...`")
    return name


def _said(field: str, words: str, what: str) -> str:
    """`words`, or a 422 when they say nothing (blank, or only punctuation)."""

    words = " ".join((words or "").split())
    if not re.search(r"\w", words):
        raise RequestError(422, f"{field}_missing",
                           f"`{field}` is empty: say {what}. The person deciding reads it on the card")
    return words[:500]


#: The names agents give the GitHub token their turns use (its vault entry is `accounts.GITHUB_ENTRY`), as
#: `_is_github_token` spells them.
_GITHUB_TOKEN = re.compile(r"(github|gh)_?((personal_?)?access_?|api_?)?(token|pat)")


def _is_github_token(agent, name: str) -> bool:
    """Is `name` what an agent calls the GitHub token lent to it: a name of `_GITHUB_TOKEN`, alone or after this
    agent's own (`<AGENT>_GITHUB_TOKEN`). `github` alone could be anything, so it counts while a token is lent."""
    said = re.sub(r"[-\s]", "_", name.lower()).removeprefix(f"{agent.slug.lower().replace('-', '_')}_")
    return bool(_GITHUB_TOKEN.fullmatch(said)) or (said == "github" and delegations.github_entry(agent) is not None)


def _accounts_page(agent) -> str:
    return links.scoped_url(agent.workspace_id, f"/agents/{agent.slug}/settings/accounts")


def _who_lends(agent, lender=None) -> str:
    """Whom to ask to lend `agent` a credential: `lender` while they may, else its owner, else any admin."""
    for person in (lender, agent.owner if agent.owner_id else None):
        if person is not None and person.is_active and agent.is_admin(person):
            return person.email
    return f"an admin of {agent.slug}"


def _gone(agent, lender) -> str:
    who = lender.email if lender is not None else "whoever lent it"
    return f"{who} lent it and is no longer an admin of {agent.slug}, so an admin of {agent.slug} must lend one"


def _lent_other(agent, lent) -> str:
    by = lent.delegated_by if lent.delegated_by_id else None
    if by is not None and by.is_active and google_mint.may_delegate(agent, by):
        return f"it is {by.email}'s own, lent to it, and only they can replace it. Ask them to, at {_accounts_page(agent)}"
    return (f"it is a person's own, lent to it. {_gone(agent, by)}. Ask {_who_lends(agent)} to, at "
            f"{_accounts_page(agent)}")


def _lent_github(agent, name: str) -> str:
    """Why `name` is not a vault secret to ask for, and how the person who lends it replaces it: the exact pages, so
    an agent whose token leaked can pass them on. The same steps when nobody has lent one yet."""
    entry = delegations.github_entry(agent)
    lender = entry.delegated_by if entry is not None and entry.delegated_by_id else None
    to = _who_lends(agent, lender)
    gone = entry is not None and (lender is None or to != lender.email)
    page = f"{_accounts_page(agent)}#cred-github"
    # Only its own account can delete a token.
    old = (f"have {lender.email if lender is not None else 'whoever lent it'} delete the old token on "
           "https://github.com/settings/personal-access-tokens") if gone else (
           "on https://github.com/settings/personal-access-tokens delete the old token")
    return (f"{name} is not a secret {agent.slug} declares in its vault: the GitHub token its turns use is a person's "
            f"own, lent to it, so no request card can fill it. {f'{_gone(agent, lender)}. ' if gone else ''}"
            f"To replace it (at once if it leaked), send {to} "
            f"these steps: 1. {old} (canopy's "
            f"form names it \"{delegations.token_name(agent.slug)}\"), which stops it working everywhere; 2. make a "
            f"new one with this filled-in form: {delegations.create_url(agent)} ; 3. paste it at {page} , where it "
            "replaces the old one")


def _visitors_chat(agent, session, user) -> bool:
    """Would the answer reach somebody outside the agent's workspace? Whoever asked the turn decides: a contact, a
    guest, an outsider, or an agent working for one, in whosever chat or in none. The turn is the parent the headers
    name, the one the login was issued for, or else the newest of the chat they name. A chat that belongs to a visitor
    counts for a member's turn too: the visitor reads it."""
    fields, _ = provenance.parent_fields()
    served = turn_asker.turn_id_of(getattr(user, turn_asker.CREDENTIAL_ATTR, None))
    turns = [t for t in (fields.get("parent_turn"), provenance.resolve_turn(served)) if t is not None]
    if not turns and session is not None:
        turns = list(staleness.driving_turns_of(session).order_by("-created_at")[:1])
    if any(_a_visitor_asked(agent, t) for t in turns):
        return True
    chats = [chat for chat in (session, *(t.chat_session for t in turns)) if chat is not None]
    return any(chat.contact_id or (chat.created_by_id and _is_outside(agent, chat.created_by)) for chat in chats)


def _a_visitor_asked(agent, turn) -> bool:
    if turn.initiator_contact_id:
        return True
    if turn.initiator_kind == initiator.USER and turn.initiator_user_id and _is_outside(agent, turn.initiator_user):
        return True
    # An agent's turn carries whom it is for (`turn_asker`).
    behind = (initiator.describe(turn).get("on_behalf_of") or {}).get("user") or {}
    person = get_user_model().objects.filter(pk=behind["id"]).first() if behind else None
    return person is not None and _is_outside(agent, person)


def _is_outside(agent, person) -> bool:
    return not (agent.is_own_login(person) or wsvc.is_member(person, agent.workspace_id))


def _session_of_caller(agent):
    """The chat this request was asked from — the parent session canopy's MCP
    headers name (`X-Canopy-Parent-Session`/`-Turn`) — but only one of THIS
    agent's own sessions: a header is the caller's claim, and the session's
    writers become eligible answerers."""

    fields, _ = provenance.parent_fields()
    session = fields.get("parent_session")
    if session is None or session.agent_id != agent.pk:
        return None
    return session


def live(req) -> bool:
    return req.status == req.OPEN and req.expires_at > timezone.now()


def open_requests(agent):
    """The agent's live requests (open, not yet expired), newest first."""

    return list(AgentSecretRequest.objects
                .filter(agent=agent, status=AgentSecretRequest.OPEN, expires_at__gt=timezone.now())
                .select_related("agent", "fulfilled_by"))


def has_value(agent, name: str) -> bool:

    return AgentCredential.objects.filter(agent=agent, name=name).exists()


def create(agent, *, name: str, reason: str, used_for: str, also_opens: str, user):
    """Open (or return the open) request for `name` from this chat. One already open that says something else
    about what the value is for or opens is cancelled and replaced: the card shows what was said last, and the
    record keeps what a person was shown."""

    if not (agent.is_admin(user) or agent.is_own_login(user)):
        raise RequestError(403, "forbidden", f"only {agent.slug} itself or its admins may ask for its secrets")
    session = _session_of_caller(agent)
    name = _declared(agent, name, visitors=_visitors_chat(agent, session, user))
    used_for = _said("used_for", used_for, "what the value will be used for, exactly")
    also_opens = _said("also_opens", also_opens,
                       'what else this value opens beyond that use, or "nothing else" when that is so')
    if session is not None and session.contact_id:
        owner = agent.owner.email if agent.owner_id else "its owner"
        raise RequestError(409, "contact_chat",
                           f"this chat is with a contact, who can't be asked for {agent.slug}'s secrets. "
                           f"Don't ask for {name} in the conversation; tell them it isn't set up yet, "
                           f"and ask {owner} to store it from {agent.slug}'s Security tab")
    now = timezone.now()
    with transaction.atomic():
        # One ask of an agent's at a time, so two at the same moment cannot both find none open and leave two cards.
        # Taken on the agent: there may be no request yet to lock.
        Agent.objects.select_for_update(no_key=True).get(pk=agent.pk)
        existing = (AgentSecretRequest.objects.select_for_update()
                    .filter(agent=agent, name=name, session=session, status=AgentSecretRequest.OPEN,
                            expires_at__gt=now).first())
        if existing is not None:
            if (existing.used_for, existing.also_opens) == (used_for, also_opens):
                return existing
            existing.status = existing.CANCELLED
            existing.save(update_fields=["status"])
        return AgentSecretRequest.objects.create(
            agent=agent, name=name, reason=(reason or "").strip()[:300], used_for=used_for, also_opens=also_opens,
            session=session, requested_by=user if getattr(user, "is_authenticated", False) else None,
            expires_at=now + TTL)


def may_read(req, user) -> bool:

    return req.agent.is_admin(user) or (req.session is not None and access.can_read(user, req.session))


def may_answer(req, user) -> bool:
    """Admin, or a writer of the request's session who is a member of the
    agent's workspace — never an agent's own login. Replacing is `may_replace`."""

    if is_agent_login(user):
        return False
    if req.agent.is_admin(user):
        return True
    return (req.session is not None and access.can_write(user, req.session)
            and wsvc.is_member(user, req.agent.workspace.slug))


def fulfil(req, *, kv: int, value_zk: str, user) -> None:
    """Store a value for the request's name, atomically with closing it: `zk1` under the vault key
    from someone who holds it at the current kv (only that, from them), else `zks1` sealed to the
    agent's readers."""

    if value_zk.startswith(zk.ZK_PREFIX):
        if zk.current_member_wrap(req.agent, user) is None or kv != req.agent.zk_kv:
            raise RequestError(422, "sealed_only",
                               "you hold no copy of the agent's current vault key: send the value sealed to its "
                               "readers (zks1)")
    elif not is_sealed(value_zk):
        raise RequestError(422, "sealed_only",
                           "send the value under the vault key (zk1, if you hold it) or sealed to the agent's "
                           "readers (zks1) — never plaintext")
    elif req.agent.zk_kv > 0 and zk.current_member_wrap(req.agent, user) is not None:
        # Sealed to the readers of the moment, a machine approved later could never open it.
        raise RequestError(422, "vault_key_required",
                           "you hold a copy of the agent's vault key: send the value under it (zk1)")
    if not may_answer(req, user):
        raise RequestError(403, "forbidden", "you cannot answer this request")
    with transaction.atomic():
        try:
            zk._locked(req.agent)  # the agent before the request, as `create` does: the other way round is a deadlock
        except ZkError as exc:
            raise RequestError(exc.status, exc.code, str(exc)) from exc
        req = AgentSecretRequest.objects.select_for_update().get(pk=req.pk)
        if not live(req):
            raise RequestError(409, "request_closed", f"this request is {req.status if req.status != req.OPEN else 'expired'}")
        _declared(req.agent, req.name)
        if not req.agent.is_admin(user) and has_value(req.agent, req.name):
            raise RequestError(409, "value_exists",
                               f"{req.agent.slug} already has {req.name}; only its admins may replace it")
        try:
            zk.set_values(req.agent, kv=kv, values=[_Value(req.name, value_zk)], user=user,
                          take_sealed=is_sealed(value_zk))
        except ZkError as exc:
            raise RequestError(exc.status, exc.code, str(exc)) from exc
        req.status, req.fulfilled_by, req.fulfilled_at = req.FULFILLED, user, timezone.now()
        req.save(update_fields=["status", "fulfilled_by", "fulfilled_at"])


class _Value:
    """The `{name, value_zk}` shape `zk.set_values` reads (no `expect`)."""

    def __init__(self, name: str, value_zk: str):
        self.name, self.value_zk, self.expect = name, value_zk, None


def out(req) -> dict:
    return {"id": str(req.id), "agent": req.agent.slug, "name": req.name, "reason": req.reason,
            "used_for": req.used_for, "also_opens": req.also_opens,
            "status": req.status if req.status != req.OPEN or live(req) else "expired",
            "has_value": has_value(req.agent, req.name),
            "session_id": str(req.session_id) if req.session_id else None,
            "created_at": req.created_at, "expires_at": req.expires_at,
            "fulfilled_at": req.fulfilled_at,
            "fulfilled_by_email": req.fulfilled_by.email if req.fulfilled_by_id else ""}


# ---- the chat row that carries the seal card -------------------------------------------
# Decided server-side, like an MCP Apps row's `app`: a tool_result naming a request
# of THIS session (by `secret_request_id`, which only `request_agent_secret`
# returns) gets `secret_request` — on a reload (`annotate`) and on the live frame
# (`for_result_block`). A client never guesses from tool names.

_ID = re.compile(r'secret_request_id\\*"\s*:\s*\\*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})')


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _named_id(*sources) -> str | None:
    for s in _strings(list(sources)):
        if "secret_request_id" in s:
            m = _ID.search(s)
            if m:
                return m.group(1)
    return None


def _refs(session, ids) -> dict[str, dict]:

    if not ids or session is None:
        return {}
    return {str(r.id): {"id": str(r.id), "agent": r.agent.slug, "name": r.name}
            for r in AgentSecretRequest.objects.filter(pk__in=list(ids), session=session).select_related("agent")}


def annotate(session, messages) -> None:
    """Set `.secret_request` on each tool_result row naming a request of this session."""

    named = {}
    for m in messages:
        if getattr(m, "role", None) != Message.TOOL_RESULT or (getattr(m, "content", None) or {}).get("is_error"):
            continue
        rid = _named_id(getattr(m, "content", None), getattr(m, "plaintext", ""))
        if rid:
            named[id(m)] = rid
    refs = _refs(session, set(named.values()))
    for m in messages:
        ref = refs.get(named.get(id(m), ""))
        if ref:
            m.secret_request = ref


def for_result_block(session, block: dict) -> dict | None:
    """The live-frame form of `annotate`: one tool_result block arriving now."""
    if not block or block.get("is_error"):
        return None
    rid = _named_id(block)
    return _refs(session, {rid}).get(rid) if rid else None
