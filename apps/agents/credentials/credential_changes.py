"""An agent asks for a change to its OWN vault; someone who manages that vault approves it.

`PUT /api/agents/{slug}/credentials` is for whoever manages the agent's vault
(`vault_gates.vault_manager`), so the agent's own login is refused there. When an agent needs one
of its own values changed (a pinned version, a rotated key it was handed), it files a request
instead (`POST /api/agents/{slug}/credential-requests`, `apps/approvals/api_credential_changes.py`):
the names to set and to delete, and why. That files an approval of kind `agent.credential_change`
(`apps/approvals/kinds/agent_credential_change.py`).

The rules:

* **Who may ask:** the agent's own login, or anyone who may work the agent (`perms.AGENT_WORK`).
  Asking changes nothing.
* **Who may approve:** exactly whoever could make the change by hand — the agent's admin who is
  also an owner or admin of its vault (`may_manage`, the bar of `vault_gates.vault_manager`) — with
  a passkey touch made for THAT request on its page (`Kind.step_up`). Never an agent's login, so
  never the agent asking.
* **Zero-knowledge, and written under the vault key when approved:** a value is sealed to
  everyone who may read the agent (`zk_seal.seal_for_agent`, `zks1` at the vault's current `kv`)
  the moment the request is filed, and the plaintext is forgotten; the request keeps only that
  ciphertext (`AgentCredentialChange.sealed`), which canopy-web cannot open, and drops it when the
  request closes. The approver manages the vault, so each value was sealed to them too: in the
  same passkey touch that approves, their browser opens each one and encrypts it under the vault
  key (`zk1`), and sends those as the approval's attachment (`check_vault_key_values`). Approving
  stores exactly those (`zk.set_values`), so the value enters the vault under its key at the
  moment it is made and every reader approved later can read it (docs/architecture/vault.md
  § How a value enters a vault). A sealed request cannot be approved without them. An agent with
  no vault key yet (kv 0) has no key to write under: its request stores the sealed values as
  filed. A vault whose key rotated since the request was filed cannot take it: the request
  lapses and the agent asks again.
* **The approver never sees a secret value.** The preview names each key and says whether it is
  new, changed or deleted, with the value's length and a fingerprint (`fingerprint`: an HMAC keyed
  by the server, so a short value cannot be guessed from it; the requester gets the same fingerprint
  back, so it can tell the person which value it asked for). A name the requester files as
  non-secret configuration (`show`) is the one exception: its value is stored on the request and
  shown verbatim to whoever can see the approval.
* **Refused when filed, if no turn of the agent could be handed it:** a person is never asked to
  sign for a value the agent could not use (`_refuse_what_no_turn_gets`), and the refusal says why
  and what to file instead.
* **One that follows another for the same name says so** (`previous`): in its title and at the top
  of its page, so it is not taken for the one already approved.
* **Idempotent:** asking for the same change while it is pending returns the pending request.
* **Closes cleanly:** declined, withdrawn (by whoever asked, or anyone who could approve) and
  expired requests apply nothing and drop their ciphertext (`closed`).
* **canopy-web files one too, for a login it mints** (`purpose`, `minted_token`): the agent's first
  canopy login and every new one that replaces it (`pat_rotation.py`) are minted, then filed
  here sealed, so they enter the vault under its key like any other value. Applying one retires
  the old login after its overlap (`pat_rotation.on_applied`); closing one unapplied revokes the
  minted token (`pat_rotation.on_closed`), so a login nobody approved never works.

Filing makes the approval through `register_filer`'s function (the approvals app registers it at
start-up: this app sits below it and does not import it).
"""
from __future__ import annotations

import hashlib
import re

from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.harness import canopy_release

from ..models import Agent, AgentCredential, AgentCredentialChange
from . import accounts, vault_members, zk, zk_seal
from .zk import ZkError

SET, DELETE = "set", "delete"
#: A name a request may set or delete: an environment variable's, or a stored entry's (`canopy-pat`).
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,119}$")
#: What a turn can be handed: canopy puts each value in the turn's environment (its
#: `cred_cli._why_not_env`, the same rule: change both together).
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Entries canopy itself reads by name (a Google login, its OAuth clients, a canopy login), never
#: through a turn's environment (canopy `cred_cli._CANOPY_ITEM_RE`).
CANOPY_ENTRY_RE = re.compile(r"^(gog|canopy|google)-")
MAX_NAMES = 20
MAX_VALUE_LEN = 8192
_FINGERPRINT_SALT = "canopy.agents.credential_change.fingerprint"


class ChangeError(ValueError):
    """A request canopy refuses to file; `status` is the HTTP status."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def is_agent_login(user) -> bool:
    return Agent.objects.filter(user_id=getattr(user, "pk", None)).exists()


def may_manage(agent: Agent, user) -> bool:
    """Whether `user` could change `agent`'s vault by hand: its admin AND an owner or admin of its
    vault (`vault_gates.vault_manager`), and a person — never an agent's login."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", True):
        return False
    if is_agent_login(user):
        return False
    if not agent.is_admin(user):
        return False
    return vault_members.is_admin(vault_members.role_of(vault_members.vault_for_agent(agent), user))


def fingerprint(agent: Agent, name: str, value: str) -> str:
    """A short fingerprint of one value for one name of one agent: equal values give equal
    fingerprints, and without the server's key nobody can test a guess against it."""
    return salted_hmac(_FINGERPRINT_SALT, f"{agent.pk}|{name}|{value}", algorithm="sha256").hexdigest()[:12]


def _digest(agent: Agent, changes: list[dict]) -> str:
    body = "|".join(f"{c['action']}:{c['name']}:{c.get('fingerprint', '')}:{int('value' in c)}"
                    for c in sorted(changes, key=lambda c: c["name"]))
    return hashlib.sha256(f"{agent.pk}|{body}".encode()).hexdigest()


def plan(agent: Agent, values: dict[str, str], deletes: list[str], show: list[str]):
    """Validate a change and seal its values: `(changes, sealed, kv)`. Raises ChangeError (nothing
    filed) or ZkError (nobody can read the agent's values yet, so nothing could be sealed)."""
    values = {str(k).strip(): v for k, v in (values or {}).items()}
    deletes = [str(n).strip() for n in deletes or []]
    show = {str(n).strip() for n in show or []}
    names = list(values) + deletes
    if not names:
        raise ChangeError("name at least one value to set or delete")
    if len(names) > MAX_NAMES:
        raise ChangeError(f"at most {MAX_NAMES} names in one request")
    if len(set(names)) != len(names):
        raise ChangeError("a name is both set and deleted, or named twice")
    bad = [n for n in names if not NAME_RE.match(n)]
    if bad:
        raise ChangeError("a name starts with a letter and has only letters, digits, '_', '-' and '.' "
                          f"(at most 120): {', '.join(map(repr, bad))}")
    blank = sorted(n for n, v in values.items() if not isinstance(v, str) or not v.strip())
    if blank:
        raise ChangeError(f"blank value for: {', '.join(blank)}")
    long = sorted(n for n, v in values.items() if len(v) > MAX_VALUE_LEN)
    if long:
        raise ChangeError(f"a value is at most {MAX_VALUE_LEN} characters: {', '.join(long)}")
    stray = sorted(show - set(values))
    if stray:
        raise ChangeError(f"show names a value this request sets; it does not set: {', '.join(stray)}")
    try:
        accounts.refuse_delegated_names(agent, names)
    except ZkError as exc:
        raise ChangeError(str(exc), 409) from exc
    _refuse_what_no_turn_gets(agent, values)
    stored = set(AgentCredential.objects.filter(agent=agent, name__in=names).values_list("name", flat=True))
    missing = sorted(set(deletes) - stored)
    if missing:
        raise ChangeError(f"{agent.slug} has no stored value to delete for: {', '.join(missing)}", 409)
    changes: list[dict] = []
    for name, value in sorted(values.items()):
        value = value.strip()
        entry = {"name": name, "action": SET, "existed": name in stored, "length": len(value),
                 "fingerprint": fingerprint(agent, name, value)}
        if name in show:
            entry["value"] = value
        changes.append(entry)
    changes += [{"name": n, "action": DELETE, "existed": True} for n in sorted(deletes)]
    # Sealed now, as `PUT /credentials` does with a token's plaintext: the request keeps
    # only ciphertext canopy-web cannot open.
    agent = Agent.objects.get(pk=agent.pk)
    sealed = {name: zk_seal.seal_for_agent(agent, name, value.strip()) for name, value in values.items()}
    _refuse_too_long_to_store(agent, values, sealed)
    return changes, sealed, agent.zk_kv


def _refuse_what_no_turn_gets(agent: Agent, values: dict[str, str]) -> None:
    """Refuse, when filing, a value the agent's turns could never be handed, with why and what to file
    instead: nobody is asked to sign for it. Names and reasons only, never a value. (An environment
    variable's other limits are met before this: 128 KB by MAX_VALUE_LEN, no NUL byte by
    `apps.api.nul_guard`. Deleting any entry stays allowed.)"""
    mine = {n: v.strip() for n, v in values.items() if not CANOPY_ENTRY_RE.match(n)}
    why = [f"{n}: a turn gets each value as an environment variable, and this name cannot be one. Ask again with "
           f"a name of letters, digits and underscores, such as {re.sub(r'[^A-Za-z0-9_]', '_', n).upper()}"
           for n in sorted(mine) if not ENV_NAME_RE.match(n)]
    lines = sorted(n for n, v in mine.items() if "\n" in v or "\r" in v)
    if lines:
        machines = [k.runner.health for k in zk.eligible_device_keys(agent)]
        if machines and all(canopy_release.drops_multiline(h) for h in machines):
            why.append(f"{', '.join(lines)}: a value with line breaks, which no machine that runs {agent.slug} can "
                       f"hand a turn yet (it takes canopy {canopy_release.MULTILINE_MIN_CLI} or later). Ask again once "
                       "one has updated, or ask now with it base64-encoded, and decode it where you use it")
    if why:
        raise ChangeError(f"nothing was asked for, because {agent.slug}'s turns could not be handed "
                          f"{'this value' if len(why) == 1 else 'these values'}. {'. '.join(why)}.")


def _refuse_too_long_to_store(agent: Agent, values: dict[str, str], sealed: dict[str, str]) -> None:
    """Refuse, when filing, a value whose sealed form `zk.set_values` would refuse when approved.

    A sealed value carries one copy of the ciphertext per reader, so a value well under
    MAX_VALUE_LEN can still be too long to store for an agent many people may read. Checked
    here, the agent hears it at once; checked only at apply, an approver spent a passkey on a
    request that could never be done (APR-93: a 4594-character value, ~36 readers)."""
    too_long, first = [], None
    for name in sorted(sealed):
        value, limit = sealed[name], zk_seal.max_len(sealed[name])
        if len(value) <= limit:
            continue
        first = first or value
        n = len(values[name].strip())
        fits = max(int(n * limit / len(value) * 0.9), 1)
        too_long.append(f"{name} ({n} characters, {len(value) // 1024} KB sealed; about {fits} characters fit)")
    if too_long:
        raise ChangeError(
            f"too long to store in {agent.slug}'s vault: a stored value is copied once for each of its "
            f"{len(zk_seal.sealed_targets(first))} readers and may be at most {zk_seal.max_len(first) // 1024} KB "
            f"sealed: {'; '.join(too_long)}. Split it into smaller values.")


def pending_same(agent: Agent, changes: list[dict]) -> AgentCredentialChange | None:
    return (AgentCredentialChange.objects.filter(agent=agent, status=AgentCredentialChange.PENDING,
                                                 digest=_digest(agent, changes))
            .select_related("agent", "approval").first())


def previous(row: AgentCredentialChange) -> AgentCredentialChange | None:
    """The latest earlier request that set a name `row` sets too and that somebody approved (done, or
    approved and failed) or may still approve. A declined, withdrawn or expired one is passed over:
    nobody signed it. None for a request canopy-web filed itself, whose card says what it renews."""
    names = set(row.names(SET))
    if not names or row.purpose:
        return None
    earlier = (AgentCredentialChange.objects.filter(
        agent=row.agent_id, purpose="", pk__lt=row.pk,
        status__in=(AgentCredentialChange.APPLIED, AgentCredentialChange.FAILED, AgentCredentialChange.PENDING))
        .select_related("approval", "decided_by").defer("sealed").order_by("-pk"))
    return next((r for r in earlier.iterator(chunk_size=50) if names & set(r.names(SET))), None)


def create(agent: Agent, *, changes: list[dict], sealed: dict, kv: int, reason: str, requested_by=None,
           purpose: str = "", minted_token=None):
    return AgentCredentialChange.objects.create(
        agent=agent, reason=reason, changes=changes, sealed=sealed, kv=kv, digest=_digest(agent, changes),
        requested_by=requested_by, purpose=purpose, minted_token=minted_token)


#: `fn(row, *, by_agent: bool) -> ApprovalRequest`: files the `agent.credential_change` approval for a
#: new request (raising `ChangeError` when nobody could approve it). Registered by the approvals app.
_FILER: dict = {}


def register_filer(fn) -> None:
    _FILER["fn"] = fn


def file(agent: Agent, *, changes: list[dict], sealed: dict, kv: int, reason: str, requested_by=None,
         purpose: str = "", minted_token=None) -> AgentCredentialChange:
    """Create the request and its approval, in the caller's transaction. `requested_by` None: the agent
    itself asked (its own login), or canopy-web asked for it (`purpose`)."""
    filer = _FILER.get("fn")
    if filer is None:
        raise ChangeError("approvals are not set up on this server", 503)
    row = create(agent, changes=changes, sealed=sealed, kv=kv, reason=reason, requested_by=requested_by,
                 purpose=purpose, minted_token=minted_token)
    row.approval = filer(row, by_agent=requested_by is None)
    row.save(update_fields=["approval"])
    return row


def pending_for(agent: Agent, purposes) -> AgentCredentialChange | None:
    """The agent's pending request canopy-web filed for one of `purposes`, if any."""
    return (AgentCredentialChange.objects.filter(agent=agent, status=AgentCredentialChange.PENDING,
                                                 purpose__in=list(purposes))
            .select_related("approval").order_by("-created_at").first())


def word(change: dict) -> str:
    """`new`, `changed` or `deleted`, as filed."""
    if change.get("action") == DELETE:
        return "deleted"
    return "changed" if change.get("existed") else "new"


def describe_value(change: dict) -> str:
    if change.get("action") == DELETE:
        return "its stored value is removed"
    if "value" in change:
        return f"set to \"{change['value']}\" (filed as non-secret configuration, so shown)"
    n = change.get("length", 0)
    return f"value hidden: {n} character{'s' if n != 1 else ''}, fingerprint {change.get('fingerprint', '')}"


def lapsed(row: AgentCredentialChange) -> str | None:
    """Why a pending request can no longer be applied, or None."""
    if row.sealed and Agent.objects.filter(pk=row.agent_id).values_list("zk_kv", flat=True).first() != row.kv:
        return "the agent's vault key was rotated after this was asked; ask again"
    return None


def needs_vault_key_values(row: AgentCredentialChange) -> bool:
    """Whether approving `row` must bring its values encrypted under the vault key: it sets a
    value, and the agent has a vault key to write under (kv > 0)."""
    return bool(row.sealed) and row.kv > 0


def check_vault_key_values(row: AgentCredentialChange, kv, values) -> list:
    """The approver's `zk1` values for `row`, checked: exactly the names it sets, each once, at the
    key version it was filed at, which is still the agent's, each a well-formed `zk1` value.
    Returns what `apply` takes, or raises ChangeError. canopy-web cannot open them, so it checks
    what it can: the AAD (agent, name, kv) binds each to its place, so one moved elsewhere fails
    to open on every reader."""
    if not isinstance(values, list) or not values:
        raise ChangeError("send each value to set, encrypted under the vault key")
    current = Agent.objects.filter(pk=row.agent_id).values_list("zk_kv", flat=True).first()
    if kv != row.kv or kv != current:
        raise ChangeError(f"the values are at key version {kv}, but the request was filed at {row.kv} and the "
                          f"vault is at {current}; reload and try again", 409)
    names = [getattr(v, "name", None) for v in values]
    if len(set(names)) != len(names):
        raise ChangeError("a name is sent twice")
    wanted = set(row.names(SET))
    if set(names) != wanted:
        missing, extra = sorted(wanted - set(names)), sorted(set(names) - wanted)
        raise ChangeError("send exactly the values this request sets"
                          + (f"; missing: {', '.join(missing)}" if missing else "")
                          + (f"; not in the request: {', '.join(map(str, extra))}" if extra else ""))
    out = []
    for v in values:
        try:
            out.append(_Value(v.name, zk.check_value_zk(v.value_zk, v.name)))
        except ZkError as exc:
            raise ChangeError(str(exc)) from exc
    return out


def apply(row: AgentCredentialChange, user, values: list | None = None) -> dict:
    """Write exactly what `row` asks, as `user`: its values as the approver's browser encrypted them
    under the vault key (`values`, from `check_vault_key_values`), or, for an agent with no vault key
    yet, as sealed when filed. Raises ZkError or ChangeError and writes nothing (the caller runs it
    in a savepoint). Returns what was done, names only, with each name's state before and after
    (`set` / `unset`) for the settings audit."""
    agent = zk._locked(row.agent)
    accounts.refuse_delegated_names(agent, row.names())
    names = row.names()
    stored = set(AgentCredential.objects.filter(agent=agent, name__in=names).values_list("name", flat=True))
    before = {n: ("set" if n in stored else "unset") for n in names}
    if row.sealed:
        if agent.zk_kv != row.kv:
            raise ChangeError("the agent's vault key was rotated after this was asked; ask again", 409)
        if needs_vault_key_values(row):
            if not values:
                raise ChangeError("approve it on its page: your browser writes each value under the vault key", 409)
            writes = check_vault_key_values(row, row.kv, values)
        else:
            writes = _as_sealed(agent, row)
        zk.set_values(agent, kv=row.kv, values=writes, user=user)
    AgentCredential.objects.filter(agent=agent, name__in=row.names(DELETE)).delete()
    if row.names(SET):
        from ..services import declare_credential_names  # cycle: services -> credentials  # noqa: PLC0415

        declare_credential_names(agent, row.names(SET))
    row.status, row.decided_by, row.decided_at, row.sealed = (
        AgentCredentialChange.APPLIED, user, timezone.now(), {})
    row.save(update_fields=["status", "decided_by", "decided_at", "sealed"])
    if row.minted_token_id:
        from . import pat_rotation  # cycle: pat_rotation -> credential_changes  # noqa: PLC0415

        pat_rotation.on_applied(row, user)
    after = {n: ("unset" if n in row.names(DELETE) else "set") for n in names}
    return {"set": row.names(SET), "deleted": row.names(DELETE),
            "new": [c["name"] for c in row.changes if c["action"] == SET and before[c["name"]] == "unset"],
            "before": before, "after": after}


def _as_sealed(agent: Agent, row: AgentCredentialChange) -> list:
    """An agent with no vault key yet (kv 0): its values as sealed when filed, less any recipient
    who may no longer read it (`zk_seal.keep_only`)."""
    allowed = (set().union(*(zk.device_targets(k) for k in zk.eligible_device_keys(agent)))
               | {("member", str(ks.user_id)) for ks in zk.eligible_members(agent)})
    out = []
    for name in row.names(SET):
        value, _dropped = zk_seal.keep_only(row.sealed[name], allowed)
        if not zk_seal.sealed_targets(value):
            raise ChangeError(f"{name}: nobody it was sealed to may still read {agent.slug}; ask again", 409)
        out.append(_Value(name, value))
    return out


def close(row: AgentCredentialChange, status: str, *, user=None, error: str = "") -> None:
    """Close a pending request without applying it: its ciphertext is dropped."""
    if row.status != AgentCredentialChange.PENDING:
        return
    row.status, row.sealed, row.error = status, {}, error[:1000]
    row.decided_by = user if getattr(user, "pk", None) else None
    row.decided_at = timezone.now()
    row.save(update_fields=["status", "sealed", "error", "decided_by", "decided_at"])
    if row.minted_token_id:
        from . import pat_rotation  # cycle: pat_rotation -> credential_changes  # noqa: PLC0415

        pat_rotation.on_closed(row)


class _Value:
    """The `{name, value_zk}` shape `zk.set_values` reads (no `expect`)."""

    def __init__(self, name: str, value_zk: str):
        self.name, self.value_zk, self.expect = name, value_zk, None

