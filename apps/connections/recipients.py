"""Who may open a connection: THE one rule (`recipients`), read by every seal,
reseal and write-back.

The owner's signed grant statement says which agents a connection is lent to
and which of the owner's own computers may use it (`docs/vault/zk-v1/
connections_v1_reference.py`, contract §0.3). A machine trusts that statement,
never this list; what this module computes can only NARROW it:

- an agent in the statement counts only while its grant is IN FORCE today
  (`grants_in_force`): it is still in the workspace whose app made the
  connection, and — for a person's connection — the person still administers it;
- an agent-owned connection reaches the machines that run each such agent and
  whose owner may hold it (`runner_may_hold_agent`);
- a person's reaches, per such agent, `accounts.delegated_devices` (cloud boxes
  that run it, or the person's own runners) — never another admin's laptop — and
  the person's own enrolled computers they listed in `my_computers`;
- a machine admitted through an agent counts only while the owner's key or a
  person the statement lists in `endorsers` vouches for its exact key for that
  agent (`_vouched`, contract §0.5), or a fleet charter the owner signed into the
  statement (`charters`) names its exact ECDH key, is still live and is for the
  agent's organisation (`statement_charters`): what is listed here is never
  something a box would refuse;
- plus the owner's member key, the one the envelope names (`owner_member`), and
  canopy-web's own key while the switch is on (`server_recipient`). That one is a `device`
  target with no `RunnerDeviceKey` and no runner: it is never a machine (`device_reasons`,
  `holders`, `waiting`) and, here, never a revoker (`_revokers`).

A recipient that stops qualifying is pruned from both envelopes without
decrypting anything (`prune`), except one active cloud box when no remaining
recipient could revoke it: a revoke still needs one.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.agents import access
from apps.agents.credentials import accounts, vault_engine, zk, zk_endorse, zk_seal
from apps.agents.models import Agent, AgentVaultEndorsement
from apps.common import crypto_registry
from apps.harness import canopy_release, device_keys, fleet_charters
from apps.harness.models import FleetCharter, Runner, RunnerDeviceKey
from apps.harness.routing import ServingFacts
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import services as wsvc

from . import server_key, server_key_rsa, wire, wire_v3
from .models import Connection, ConnectionGrant

Recipient = tuple[str, str, dict]

#: How long a holder may go unheard before it counts as gone, so nothing will revoke through
#: it. Far longer than a runner's own online window, which answers "can it take work now", not
#: "will it ever come back": a reboot must not lose a revoke, and a canopy-web outage leaves
#: every box unheard at once, when a sweep must not delete every `revoking` row unrevoked.
REVOKER_GONE_AFTER = timedelta(minutes=15)


def statement_agent_pks(statement: dict | None) -> list[int]:
    return [int(a) for a in (statement or {}).get("agents", []) if str(a).isdecimal()]


def is_v3(conn: Connection, statement: dict | None = None) -> bool:
    """Does connections v3 (docs/vault/connections-v3/) name `conn`'s recipients: `statement` (the one
    about to be in force) is v3, or, with none passed, the stored statement is v3 AND the stored
    refresh envelope is `zks3`. A reconnect keeps a v3 statement beside a `zks1` first seal; that row
    is v1 until its owner shares it again (always as v3: `sharing.share`)."""
    if statement is not None:
        return wire_v3.is_v3_statement(statement)
    return wire_v3.is_v3_statement(conn.statement) and str(conn.sealed or "").startswith(zk_seal.SEALED_V3_PREFIX)


def v3_key(k: RunnerDeviceKey) -> tuple[str, dict, str]:
    """`(target, public JWK, alg)` of machine `k` in a v3 envelope (connections v3 §2): its approved
    RSA key, `rsa-oaep-4096`; a machine with none yet, its P-256 key, `ecdh-es`."""
    if k.rsa_ready:
        return k.rsa_kid, k.rsa_public_jwk, crypto_registry.RSA_OAEP_4096
    return k.ecdh_jkt, k.ecdh_public_jwk, crypto_registry.ECDH_ES


def target_of(conn: Connection, k: RunnerDeviceKey, statement: dict | None = None) -> str:
    """What `conn`'s envelopes call machine `k`: its v3 target in a v3 connection, else its ECDH thumbprint."""
    return v3_key(k)[0] if is_v3(conn, statement) else k.ecdh_jkt


def names_of(k: RunnerDeviceKey) -> set[str]:
    """Every target an entry already sealed to machine `k` may carry: its ECDH thumbprint, and its RSA
    kid once a person approved that key, even if `k` was revoked since (`zk.device_targets` drops a
    revoked key's RSA kid, but its copy stays until `prune` and must still be named)."""
    return {t for t in (k.ecdh_jkt, k.rsa_kid if k.rsa_approved_at is not None else "") if t}


def keys_named(targets) -> list[RunnerDeviceKey]:
    """The device keys a sealed entry may name by `targets`: an ECDH thumbprint, or an approved RSA kid."""
    targets = [t for t in targets if t]
    if not targets:
        return []
    return [k for k in RunnerDeviceKey.objects.filter(Q(ecdh_jkt__in=targets) | Q(rsa_kid__in=targets))
            .select_related("runner") if names_of(k) & set(targets)]


def owner_rsa(conn: Connection) -> dict | None:
    """`{kid, public_jwk, binding}` of the owner's RSA person key (`owner_rsa_jwk`), with its
    binding by the P-256 key `owner_key` names (zk-v3 §4), which is how a reader that knows the
    owner by `owner_key` trusts it. None for an owner with no RSA key yet."""
    if not conn.owner_user_id or not conn.owner_key or not str(conn.owner_user_id).isdecimal():
        return None
    ks = UserVaultKeyset.objects.filter(user_id=int(conn.owner_user_id)).first()
    if ks is None or not ks.rsa_kid or device_keys.thumbprint(ks.public_jwk) != conn.owner_key:
        return None
    return {"kid": ks.rsa_kid, "public_jwk": ks.rsa_public_jwk, "binding": ks.rsa_binding}


def owner_agent_usable(conn: Connection) -> bool:
    return conn.agent_id is None or conn.agent.workspace_id == conn.app.workspace_id


def _in_force(conn: Connection, pks) -> list[Agent]:
    """The agents among `pks` a grant of `conn` may reach today: in the app's
    workspace or one below that connects with it (`services.app_reaches`), and for a
    person's connection still administered by that person.
    An agent-owned connection whose agent has moved out of that workspace reaches
    nobody (`services.agent_connections_usable`)."""
    if not pks or not owner_agent_usable(conn):
        return []
    from . import services  # noqa: PLC0415 — services imports this module

    found = list(Agent.objects.filter(pk__in=set(pks)).order_by("pk"))
    reached = services.reached_workspaces(conn.app, {a.workspace_id for a in found})
    left = _left_their_team(conn, [a.pk for a in found])
    agents = [a for a in found if a.workspace_id in reached and a.pk not in left]
    if conn.agent_id is not None or not agents:
        return agents
    return administered(conn.user, agents)


def _left_their_team(conn: Connection, pks) -> set[int]:
    """Those of `pks` lent `conn` through a team (`ConnectionGrant.via_team`) they are no longer in: such a grant
    stops at once, before anyone signs again (docs/architecture/vault-connections.md)."""
    if not pks:
        return set()
    return set(ConnectionGrant.objects.filter(connection=conn, agent_id__in=pks, via_team__isnull=False)
               .exclude(agent__workspace_id=F("via_team_id")).values_list("agent_id", flat=True))


def administered(user, agents) -> list[Agent]:
    """The ones of `agents` that `user` administers, read once (`access.Standings`)."""
    agents = list(agents)
    if not agents or user is None:
        return []
    standings = access.Standings([user], agents)
    return [a for a in agents if standings.is_admin(user, a)]


def grants_in_force(conn: Connection) -> list[Agent]:
    """The agents `conn` may serve now: the signed statement's agents that also have
    a `ConnectionGrant` row (the owner agent counts as granted to itself), each
    still in force. A lender who stopped administering an agent drops it here
    while the statement still lists it."""
    granted = set(conn.grants.values_list("agent_id", flat=True))
    if conn.agent_id is not None:
        granted.add(conn.agent_id)
    return _in_force(conn, [pk for pk in statement_agent_pks(conn.statement) if pk in granted])


def lent_in_force(agent: Agent, conns) -> set:
    """The pks of `conns`, each with a grant row for `agent`, whose grant is in force now
    (`grants_in_force`, for one agent across many connections, reading who administers
    it once)."""
    from . import services  # noqa: PLC0415 — services imports this module

    conns = [c for c in conns if str(agent.pk) in (c.statement or {}).get("agents", [])
             and owner_agent_usable(c) and services.app_reaches(c.app, agent.workspace_id)]
    if conns:
        left = set(ConnectionGrant.objects.filter(connection__in=conns, agent=agent, via_team__isnull=False)
                   .exclude(via_team_id=agent.workspace_id).values_list("connection_id", flat=True))
        conns = [c for c in conns if c.pk not in left]
    people = {c.user_id: c.user for c in conns if c.user_id is not None}
    standings = access.Standings(list(people.values()), [agent]) if people else None
    return {c.pk for c in conns if c.user_id is None or standings.is_admin(c.user, agent)}


def _ready(keys):
    return (keys.filter(status=RunnerDeviceKey.ACTIVE, ecdh_approved_at__isnull=False)
            .exclude(ecdh_jkt="").select_related("runner__owner"))


def facts_for(conns) -> ServingFacts | None:
    """One read of the fleet and each agent's facts for everything `conns`' stored
    statements name, to pass to the calls below when asking about the same connections
    several times (each of them otherwise reads its own). Read per request and dropped
    with it, so never across a write. None when no statement names an agent."""
    pks = {pk for c in conns for pk in statement_agent_pks(c.statement)}
    agents = list(Agent.objects.filter(pk__in=pks)) if pks else []
    return device_keys.serving_facts(agents) if agents else None


def endorsements_for(agent: Agent, facts: ServingFacts | None = None) -> list[dict]:
    """`zk_endorse.endorsements(agent)`, read once per `facts`."""
    if facts is None:
        return zk_endorse.endorsements(agent)
    return facts.once(("endorsements", agent.pk), lambda: zk_endorse.endorsements(agent, facts))


def _verifies_as_owners(conn: Connection, agent_id, e: dict) -> bool:
    return zk_endorse.verify(agent_id, kind="device", target=e["target"], key_jkt=e["key_jkt"], sig=e["sig"],
                             endorser_jwk=conn.owner_public_jwk)


def as_signed(conn: Connection, endorsements: list[dict], agent_id=None) -> list[dict]:
    """`endorsements` as the owner signed them. An endorsement names its endorser's CURRENT
    key, so one signed before they replaced theirs would verify against nothing, and one
    re-signed since is under a key the envelope does not name: either way every machine they
    vouched for would drop out. So the owner's is served under the key stored at connect, or,
    when that no longer verifies, as the row last snapshotted it (`owner_endorsements`).
    Nothing is believed because of this: a reader still verifies the signature under the key
    served and takes the signer's thumbprint from it. `agent_id`: the agent these are for,
    when they are not tagged."""
    if not conn.owner_key or not conn.owner_public_jwk:
        return endorsements
    kept = {(e["agent_id"], e["target"]): e for e in conn.owner_endorsements or []}
    out = []
    for e in endorsements:
        if e.get("by") != conn.owner_user_id and e.get("by_jkt") != conn.owner_key:
            out.append(e)
            continue
        agent = str(e.get("agent_id") or agent_id)
        if e.get("by_jkt") == conn.owner_key and _verifies_as_owners(conn, agent, e):
            out.append({**e, "by_public_jwk": conn.owner_public_jwk})
        else:
            out.append({**kept.get((agent, e["target"]), e)})
    return out


def snapshot_owner_endorsements(conn: Connection) -> list[dict]:
    """`conn.owner_endorsements` as it should be now that a share or a re-seal landed: what the
    owner signed for the statement's agents and still verifies, on top of what was kept before,
    which is what survives a re-endorsement under another key."""
    agents = statement_agent_pks(conn.statement)
    wanted = {str(a) for a in agents}
    kept = {(e["agent_id"], e["target"]): e for e in conn.owner_endorsements or [] if e["agent_id"] in wanted}
    rows = (AgentVaultEndorsement.objects.filter(agent_id__in=agents, kind="device", endorser_jkt=conn.owner_key,
                                                 key_alg="")
            .select_related("endorser"))
    for r in rows:
        e = {"kind": r.kind, "target": r.target, "key_jkt": r.key_jkt, "by": str(r.endorser_id),
             "by_email": r.endorser.email, "by_jkt": r.endorser_jkt, "by_public_jwk": conn.owner_public_jwk,
             "sig": r.sig, "agent_id": str(r.agent_id)}
        if r.target == r.key_jkt and _verifies_as_owners(conn, r.agent_id, e):
            kept[(e["agent_id"], e["target"])] = e
    return [kept[k] for k in sorted(kept)]


def _agent_devices(conn: Connection, agent: Agent, facts: ServingFacts) -> list[RunnerDeviceKey]:
    if conn.agent_id is not None:
        # An agent's own: every machine that runs it and whose owner may hold it. A
        # computer with no runner app runs no turn, so it is none of them.
        keys = _ready(device_keys.keys_for_agent(agent, facts)).exclude(runner__kind=Runner.COMPUTER)
        return [k for k in keys if facts.may_hold(k.runner, agent)]
    return accounts.delegated_devices(agent, conn.user, facts)


def my_machines(user, jkts=None, *, v3: bool = False) -> list[RunnerDeviceKey]:
    """`user`'s own enrolled machines (ACTIVE, ECDH-approved keys on runners they own,
    any kind), limited to the thumbprints in `jkts` when given. `v3`: `jkts` names each
    machine as a v3 statement does (`v3_key`: its RSA kid, or its ECDH thumbprint while it has
    no approved RSA key)."""
    keys = _ready(RunnerDeviceKey.objects.filter(runner__owner=user)).exclude(runner__status=Runner.RETIRED)
    if jkts is not None:
        jkts = list(jkts)
        keys = keys.filter(Q(ecdh_jkt__in=jkts) | Q(rsa_kid__in=jkts)) if v3 else keys.filter(ecdh_jkt__in=jkts)
    return [k for k in keys.order_by("runner__name", "ecdh_jkt")
            if accounts.may_hold_for(k.runner, user, own_use=True)
            and (jkts is None or not v3 or v3_key(k)[0] in jkts)]


def _vouched(conn: Connection, agent: Agent, trusted: set[str], facts: ServingFacts) -> set[str]:
    """The ECDH thumbprints of the machines a person key in `trusted` vouches for, for
    `agent`, by the check a box makes (contract §0.5) on the endorsements it is handed:
    the endorser is who the key that verifies the signature says, not what a row claims."""
    out = set()
    for e in as_signed(conn, endorsements_for(agent, facts), agent.pk):
        jwk = e["by_public_jwk"]
        if (e["kind"] == "device" and e["target"] == e["key_jkt"] and jwk
                and device_keys.thumbprint(jwk) in trusted
                and zk_endorse.verify(agent.pk, kind="device", target=e["target"], key_jkt=e["key_jkt"],
                                      sig=e["sig"], endorser_jwk=jwk)):
            out.add(e["target"])
    return out


def _vouched_v3(agent: Agent, trusted: set[str], facts: ServingFacts) -> set[str]:
    """The machine key kids a person key in `trusted` vouches for, for `agent`, by an endorsement
    v3 of that exact key (connections v3 §3): what a v3 reader accepts. An `rsa-pss-4096`
    endorsement counts by its endorser's P-256 key, which binds the RSA key that signed."""
    out = set()
    for e in endorsements_for(agent, facts):
        if e.get("v") != 3 or e["kind"] != "device" or e["target"] != e["key_jkt"] or not e.get("by_public_jwk"):
            continue
        person = e.get("by_ec_public_jwk") if e.get("sig_alg") == crypto_registry.RSA_PSS_4096 else e["by_public_jwk"]
        if (person and device_keys.thumbprint(person) in trusted
                and zk_endorse.verify_v3(agent.pk, kind="device", target=e["target"], key_alg=e["key_alg"],
                                         key_kid=e["target"], sig_alg=e["sig_alg"], sig=e["sig"],
                                         endorser_jwk=e["by_public_jwk"])):
            out.add(e["target"])
    return out


def charter_verifies(conn: Connection, c: dict) -> bool:
    """Is `c` (a statement's charter, shape-checked) signed by the owner's own key, the one the
    envelope names? The check a box makes (canopy `connections/trust.py::_chartered`)."""

    if not conn.owner_key or not conn.owner_public_jwk or c.get("by_jkt") != conn.owner_key:
        return False
    try:
        msg = fleet_charters.msg(tree_root=c["tree_root"], fleet_id=c["fleet_id"], ecdh_jkt=c["ecdh_jkt"],
                                 aws_account=c["aws_account"], role_arn=c["role_arn"], owner=c["owner"],
                                 issued_at=c["issued_at"])
    except (KeyError, TypeError):
        return False
    return zk_endorse.verify_p1363(msg.encode(), c.get("sig"), conn.owner_public_jwk)


def statement_charters(conn: Connection, statement: dict | None = None, *,
                       live_only: bool = True) -> dict[str, set[str]]:
    """`{ECDH thumbprint: {tree root, ...}}` of the fleet charters `statement` (default: the stored
    one) carries that count: a v1 statement, signed by the owner's key (`charter_verifies`) and,
    with `live_only`, still live on canopy-web (`fleet_charters.live`: not withdrawn, its fleet and
    tree not retired, and the row's own fields the signed ones); without it, only not withdrawn
    (`fleet_charters.withdrawn_sigs`), which is what a box is told and checks. A v3 statement
    carries none (connections v3 cannot reach a KMS cloud box)."""

    st = (conn.statement or {}) if statement is None else statement
    rows = st.get("charters") if isinstance(st, dict) and not wire_v3.is_v3_statement(st) else None
    if not rows or not isinstance(rows, list):
        return {}
    good = [c for c in rows if isinstance(c, dict) and charter_verifies(conn, c)]
    if not good:
        return {}
    if live_only:
        live = {(r.sig, r.ecdh_jkt, r.tree_root)
                for r in fleet_charters.live(FleetCharter.objects.filter(sig__in=[c["sig"] for c in good]))}
        good = [c for c in good if (c["sig"], c["ecdh_jkt"], c["tree_root"]) in live]
    else:
        ended: dict[str, set[str]] = {}
        good = [c for c in good if c["sig"] not in ended.setdefault(
            c["tree_root"], set(fleet_charters.withdrawn_sigs(c["tree_root"])))]
    out: dict[str, set[str]] = {}
    for c in good:
        out.setdefault(c["ecdh_jkt"], set()).add(c["tree_root"])
    return out


def withdrawn_charter_sigs(conn: Connection) -> list[str]:
    """The withdrawn signatures among the trees the stored statement's charters are for, as a box is
    handed them (`withdrawn_charters`): it counts none of them."""

    st = conn.statement or {}
    rows = st.get("charters") if isinstance(st, dict) and isinstance(st.get("charters"), list) else []
    roots = {c.get("tree_root") for c in rows if isinstance(c, dict) and c.get("tree_root")}
    return sorted({s for root in roots for s in fleet_charters.withdrawn_sigs(root)})


def _tree_roots(agents) -> dict[str, str]:
    return wsvc.tree_roots({a.workspace_id for a in agents})


def device_reasons(conn: Connection, statement: dict | None = None,
                   facts: ServingFacts | None = None) -> list[tuple[RunnerDeviceKey, Agent | None]]:
    """Each device `statement` (default: the stored one, through `grants_in_force`)
    lets `conn` reach, with the agent that admits it (None: one of the owner's own
    computers). A device admitted twice is listed twice. `facts` (`facts_for`) must
    cover the statement's agents. Under a v3 statement a machine is named by its v3 key
    (`v3_key`) and vouched for by an endorsement v3 of that key."""
    agents = _in_force(conn, statement_agent_pks(statement)) if statement is not None else grants_in_force(conn)
    st = statement if statement is not None else (conn.statement or {})
    v3 = wire_v3.is_v3_statement(st)
    trusted = {conn.owner_key, *st.get("endorsers", [])} - {""}
    out: list[tuple[RunnerDeviceKey, Agent | None]] = []
    facts = facts or (device_keys.serving_facts(agents) if agents else None)
    charters = statement_charters(conn, st) if agents and not v3 else {}
    roots = _tree_roots(agents) if charters else {}
    for a in agents:
        if v3:
            vouched = _vouched_v3(a, trusted, facts)
            out += [(k, a) for k in _agent_devices(conn, a, facts) if v3_key(k)[0] in vouched]
        else:
            vouched = _vouched(conn, a, trusted, facts)
            root = roots.get(a.workspace_id, a.workspace_id)
            out += [(k, a) for k in _agent_devices(conn, a, facts)
                    if k.ecdh_jkt in vouched or root in charters.get(k.ecdh_jkt, ())]
    if conn.user_id is not None and st.get("my_computers"):
        out += [(k, None) for k in my_machines(conn.user, st["my_computers"], v3=v3)]
    return out


def candidate_reasons(conn: Connection, agents, user) -> list[tuple[RunnerDeviceKey, Agent | None]]:
    """What the owner `user` could choose among: every machine of each of `agents`, and
    for a person's connection their own computers, with the agent that admits it (None:
    their computer). Not narrowed by who vouches: that is the owner's browser's to
    decide (it names them in `endorsers`), so it is shown what it has not yet trusted."""
    agents = list(agents)
    facts = device_keys.serving_facts(agents) if agents else None
    out: list[tuple[RunnerDeviceKey, Agent | None]] = [(k, a) for a in agents
                                                       for k in _agent_devices(conn, a, facts)]
    if conn.user_id is not None:
        out += [(k, None) for k in my_machines(user)]
    return out


def devices(conn: Connection, statement: dict | None = None) -> list[RunnerDeviceKey]:
    """The machines `conn` may be sealed to under `statement` (default: the stored
    one), once each."""
    seen, out = set(), []
    for k, _ in device_reasons(conn, statement):
        if k.ecdh_jkt not in seen:
            seen.add(k.ecdh_jkt)
            out.append(k)
    return out


def owner_member(conn: Connection) -> Recipient | None:
    """`("member", user id, public JWK)` of the key the envelope names (`owner_key`), as
    stored at connect. It stays while the row does, even once the signer replaced that key
    or was deleted: a machine seals to it because its thumbprint is `owner_key`, and the
    way off it is to disconnect and connect again (R10). None for a row with no such key."""
    if not conn.owner_user_id or not conn.owner_public_jwk or not conn.owner_key:
        return None
    return ("member", conn.owner_user_id, conn.owner_public_jwk)


def server_recipient(conn: Connection, statement: dict | None = None, *,
                     cached_only: bool = False) -> Recipient | None:
    """`("device", thumbprint, public JWK)` of canopy-web's key while `conn` may be sealed to it:
    the switch is on, the key is configured, and a statement in force names exactly this key. A
    row `unshared` with no statement passed needs none: the one it kept from before a reconnect
    decides nothing. A `statement` passed is the one about to be in force, so it decides even
    there. None while the key can't be read (a machine can't seal to a key it wasn't shown);
    `unconfirmed_server_target` keeps that from costing canopy-web its copy. `cached_only`: a
    caller holding a row lock, where a key not yet cached counts as unreadable (no KMS call).
    Under connections v3 (`is_v3`) it is canopy-web's RSA recipient key (`server_recipient_v3`)."""
    if is_v3(conn, statement):
        got = server_recipient_v3(conn, statement, cached_only=cached_only)
        return got[:3] if got else None
    if not conn.server_use or not server_key.available():
        return None
    any_statement = statement is None and conn.state == Connection.UNSHARED
    named = (conn.statement or {} if statement is None else statement).get("canopy_web")
    if not any_statement and not named:  # asks KMS nothing
        return None
    if cached_only:
        jwk = server_key.cached_public_jwk()
    else:
        try:
            jwk = server_key.public_jwk()
        except server_key.Unavailable:
            jwk = None
    if jwk is None:
        return None
    jkt = device_keys.thumbprint(jwk)
    return ("device", jkt, jwk) if any_statement or named == jkt else None


def _server_rsa_jwks(*, cached_only: bool) -> tuple[dict, dict] | None:
    """canopy-web's RSA recipient and signing keys (`server_key_rsa`), or None when either is unset
    or can't be read (from the cache only, with `cached_only`)."""
    if not server_key_rsa.available():
        return None
    if cached_only:
        jwk = server_key_rsa.cached_public_jwk(server_key_rsa.RECIPIENT)
        signer = server_key_rsa.cached_public_jwk(server_key_rsa.SIGNER)
        return (jwk, signer) if jwk is not None and signer is not None else None
    try:
        return server_key_rsa.public_jwk(server_key_rsa.RECIPIENT), server_key_rsa.public_jwk(server_key_rsa.SIGNER)
    except server_key.Unavailable:
        return None


def server_kids(*, cached_only: bool = True) -> tuple[str, str]:
    """`(recipient kid, signer kid)` of canopy-web's RSA keys; empty strings when they can't be read."""
    got = _server_rsa_jwks(cached_only=cached_only)
    return (crypto_registry.kid(got[0]), crypto_registry.kid(got[1])) if got else ("", "")


def server_recipient_v3(conn: Connection, statement: dict | None = None, *,
                        cached_only: bool = False) -> tuple[str, str, dict, str] | None:
    """`("device", kid, public JWK, "rsa-oaep-4096")` of canopy-web's RSA recipient key while a v3
    `conn` may be sealed to it: the switch is on, both RSA keys are set and readable, and the v3
    statement (default: the stored one) names exactly both (connections v3 §3)."""
    st = (conn.statement or {}) if statement is None else statement
    if not conn.server_use or not st.get("canopy_web"):
        return None
    got = _server_rsa_jwks(cached_only=cached_only)
    if got is None:
        return None
    jwk, signer = got
    k = crypto_registry.kid(jwk)
    if st.get("canopy_web") != k or st.get("canopy_web_signer") != crypto_registry.kid(signer):
        return None
    return ("device", k, jwk, crypto_registry.RSA_OAEP_4096)


def unconfirmed_server_target(conn: Connection) -> set[tuple[str, str]]:
    """canopy-web's target as the stored statement names it, when nothing can say it is the wrong
    key: the key is unset, or not cached (KMS failing, or not read yet). Only the owner's statement,
    or a key readable and different, drops canopy-web, so a `prune` keeps it and a write may still
    reach it, though no write must. Reads the cache only: callers hold a row lock."""
    named = (conn.statement or {}).get("canopy_web")
    if not (named and conn.server_use and conn.state == Connection.ACTIVE):
        return set()
    if is_v3(conn):
        return {("device", named)} if _server_rsa_jwks(cached_only=True) is None else set()
    if not server_key.available() or server_key.cached_public_jwk() is None:
        return {("device", named)}
    return set()


def server_reachable(conn: Connection) -> bool | None:
    """Whether canopy-web can use the connection: the switch is on and the stored refresh envelope is
    sealed to its key now. False: it can't (off, no key set up, or sealed without canopy-web). None:
    the key can't be read right now, so nobody can say, and that is no reason to tell its owner to
    reconnect, which would stop an active row's machines."""
    if is_v3(conn):
        if not conn.server_use or not server_key_rsa.available():
            return False
        got = _server_rsa_jwks(cached_only=True) or _server_rsa_jwks(cached_only=False)
        if got is None:
            return None
        return server_recipient_v3(conn, cached_only=True) is not None and \
            ("device", crypto_registry.kid(got[0])) in zk_seal.sealed_targets(conn.sealed)
    if not conn.server_use or not server_key.available():
        return False
    jwk = server_key.cached_public_jwk()
    if jwk is None:
        try:
            jwk = server_key.public_jwk()
        except server_key.Unavailable:
            return None
    return ("device", device_keys.thumbprint(jwk)) in zk_seal.sealed_targets(conn.sealed)


def warm_server_key(conn: Connection, *, wanted: bool = False) -> None:
    """Read canopy-web's public key into the process's cache before a caller takes `conn`'s row
    lock, since under the lock only the cache is read (`cached_only`). A best effort: `conn` may
    be stale and KMS may be down, and a miss then only counts as unavailable for that write.
    `wanted`: the caller means to switch it on, whatever the row says now. canopy-web's RSA keys
    too (connections v3), when they are set up."""
    if not (conn.server_use or wanted):
        return
    if server_key.available():
        try:
            server_key.public_jwk()
        except server_key.Unavailable:
            pass
    _server_rsa_jwks(cached_only=False)


def recipients(conn: Connection, statement: dict | None = None, *, cached_only: bool = False) -> list[Recipient]:
    """THE rule: everyone `conn` may be sealed to — the owner's member key, the machines
    `statement` (default: the stored one) still allows, and canopy-web (`server_recipient`).
    `cached_only`: the caller holds a row lock, so no KMS call. Under connections v3 each is named
    by the key a v3 entry to it is made to (`recipients_v3`)."""
    if is_v3(conn, statement):
        return [r[:3] for r in recipients_v3(conn, statement, cached_only=cached_only)]
    out = [("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in devices(conn, statement)]
    owner = owner_member(conn)
    server = server_recipient(conn, statement, cached_only=cached_only)
    return ([owner] if owner else []) + out + ([server] if server else [])


def owner_member_v3(conn: Connection) -> tuple[str, str, dict, str] | None:
    """The owner as a v3 recipient: their RSA person key (`owner_rsa_jwk`), `rsa-oaep-4096`. An owner
    whose keyset no longer holds it (their account was deleted) keeps the P-256 key the row stored
    at connect, `ecdh-es`, as `owner_member` does."""
    owner = owner_member(conn)
    if owner is None:
        return None
    rsa = owner_rsa_jwk(conn)
    if rsa is not None:
        return ("member", owner[1], rsa, crypto_registry.RSA_OAEP_4096)
    return (*owner, crypto_registry.ECDH_ES)


def recipients_v3(conn: Connection, statement: dict | None = None, *,
                  cached_only: bool = False) -> list[tuple[str, str, dict, str]]:
    """`recipients` under connections v3, each `(kind, target, public JWK, alg)`: the alg a writer
    must use for it (connections v3 §2). The owner's RSA key; each machine's approved RSA key, or
    its P-256 key under `ecdh-es` while it has none (`v3_key`); canopy-web's RSA recipient key."""
    out = [("device", *v3_key(k)) for k in devices(conn, statement)]
    owner = owner_member_v3(conn)
    server = server_recipient_v3(conn, statement, cached_only=cached_only)
    return ([owner] if owner else []) + out + ([server] if server else [])


def owner_keys_replaced(conns) -> set:
    """The pks of `conns` sealed to a key their signer no longer holds: new tokens stay readable
    by the old key until the row is disconnected. Not a signer who was deleted, who holds none."""
    conns = [c for c in conns if c.signer_id is not None and c.owner_key]
    keys = dict(UserVaultKeyset.objects.filter(user_id__in={c.signer_id for c in conns})
                .values_list("user_id", "public_jwk")) if conns else {}
    return {c.pk for c in conns if c.signer_id in keys and device_keys.thumbprint(keys[c.signer_id]) != c.owner_key}


def targets(rs: list[Recipient]) -> set[tuple[str, str]]:
    return {(kind, target) for kind, target, _ in rs}


def holders(conn: Connection) -> list[RunnerDeviceKey]:
    """The device keys the refresh envelope is sealed to now."""
    jkts = [t for kind, t in zk_seal.sealed_targets(conn.sealed) if kind == "device"]
    if not jkts:
        return []
    return sorted(keys_named(jkts), key=lambda k: (k.runner.name, k.ecdh_jkt))


def waiting(conn: Connection, *, pairs=None, facts: ServingFacts | None = None) -> list[dict]:
    """Machines the statement allows that do not hold it yet: `{agent, runner,
    target}` (`agent` is "" for one of the owner's own computers). Empty while
    `unshared` or `revoking`: nothing is waiting for a connection nobody may use.
    `pairs`: this connection's `device_reasons`, when the caller already read them."""
    if conn.state != Connection.ACTIVE:
        return []
    held = {t for kind, t in zk_seal.sealed_targets(conn.sealed) if kind == "device"}
    out, seen = [], set()
    for k, agent in (device_reasons(conn, facts=facts) if pairs is None else pairs):
        row = (agent.slug if agent else "", k.runner.name, target_of(conn, k))
        if row[2] not in held and row not in seen:
            seen.add(row)
            out.append({"agent": row[0], "runner": row[1], "target": row[2]})
    return out


def unreachable(conn: Connection, *, pairs=None, facts: ServingFacts | None = None) -> list[dict]:
    """The agents the stored statement lends `conn` to that no machine can receive it for
    (`{agent, reason}`, by slug), by the same rule as `device_reasons`. `reason`:
    `lapsed` (its grant is no longer in force), `no_machine` (nothing runs it that may
    hold it), `share_again` (a fleet the owner chartered for its organisation runs it, and the
    owner signing that charter into the statement reaches it: `signable_charters`, on a fleet
    machine that reads a statement with charters; a machine that cannot yet blocks nobody, it
    reads it once updated: `needs_update`), `unvouched`
    (something does, and nobody the statement names vouches for it).
    Empty unless `active`. `pairs`: this connection's `device_reasons`, when already read."""
    if conn.state != Connection.ACTIVE:
        return []
    pairs = device_reasons(conn, facts=facts) if pairs is None else pairs
    missing = set(statement_agent_pks(conn.statement)) - {a.pk for _, a in pairs if a is not None}
    if missing:
        # Taken off it on purpose (`ConnectionGrantRemoval`): not a gap, though the statement still names it.
        missing -= set(conn.grant_removals.values_list("agent_id", flat=True))
    if not missing:
        return []
    in_force = {a.pk: a for a in grants_in_force(conn) if a.pk in missing}
    facts = facts or (device_keys.serving_facts(list(in_force.values())) if in_force else None)
    out = []
    signable = signable_charters(conn, list(in_force.values()))
    for slug, pk in Agent.objects.filter(pk__in=missing).order_by("slug").values_list("slug", "pk"):
        if pk not in in_force:
            out.append({"agent": slug, "reason": "lapsed"})
            continue
        machines = _agent_devices(conn, in_force[pk], facts)
        if not machines:
            out.append({"agent": slug, "reason": "no_machine"})
        elif signable.get(pk, set()) & {k.ecdh_jkt for k in machines
                                        if canopy_release.reads_connection_charters(k.runner.health)}:
            out.append({"agent": slug, "reason": "share_again"})
        else:
            out.append({"agent": slug, "reason": "unvouched"})
    return out


def needs_update(conn: Connection, *, pairs=None, facts: ServingFacts | None = None,
                 chartering: bool = False) -> list[dict]:
    """The machines that keep `conn` but run a canopy too old to read its stored statement, which
    carries fleet charters (`canopy_release.CONNECTION_CHARTERS_MIN_CLI`, `needs`): `{runner, version,
    needs, last_heard_at, offline}`, by runner name, each once. Each is still sealed to and still allowed,
    so it reads the same statement as soon as it updates; until then it is told so when it asks
    (`tokens.material`). Those the statement allows and those holding a copy now, never a retired one. Empty for a
    statement with no charters, which every canopy reads, unless `chartering`: the owner is about
    to sign one in, and is told beforehand who will read it once updated. `pairs`: this
    connection's `device_reasons`, when already read."""
    st = conn.statement if isinstance(conn.statement, dict) else {}
    if conn.state != Connection.ACTIVE or not (chartering or st.get("charters")):
        return []
    pairs = device_reasons(conn, facts=facts) if pairs is None else pairs
    keys = [k for k, _ in pairs] + holders(conn)
    out: dict[str, dict] = {}
    for k in keys:
        r = k.runner
        # A fleet's machines share a key, so the copy sealed to it names its replaced ones too:
        # one that is retired will never update, and is nobody's to act on.
        if r.name in out or r.status == Runner.RETIRED or canopy_release.reads_connection_charters(r.health):
            continue
        out[r.name] = {"runner": r.name, "version": canopy_release.reported(r.health),
                       "needs": canopy_release.CONNECTION_CHARTERS_MIN_CLI,
                       "last_heard_at": r.last_heartbeat_at,
                       "offline": r.live_status in (Runner.STALE, Runner.DISCONNECTED)}
    return [out[n] for n in sorted(out)]


def signable_charters(conn: Connection, agents) -> dict[int, set[str]]:
    """`{agent pk: {ECDH thumbprint}}`: the fleet keys the connection's owner has a live charter for,
    signed with the key the envelope names, for the organisation the connection's app is in, each
    agent of that organisation. Signing them into the statement ("Share again with your passkey")
    would reach the agent with no machine step (a share carries only charters for that organisation:
    `sharing._check_charters`). Empty for a v3 connection, which carries no charters."""

    if not agents or not conn.owner_key or not str(conn.owner_user_id or "").isdecimal() or is_v3(conn):
        return {}
    roots = wsvc.tree_roots({a.workspace_id for a in agents} | {conn.app.workspace_id})
    org = roots.get(conn.app.workspace_id, conn.app.workspace_id)
    jkts = set(fleet_charters.live(FleetCharter.objects.filter(
        signer_id=int(conn.owner_user_id), signer_jkt=conn.owner_key, tree_root=org))
        .values_list("ecdh_jkt", flat=True))
    return {a.pk: (set(jkts) if roots.get(a.workspace_id, a.workspace_id) == org else set()) for a in agents}


def _revokers(jkts, *, up: bool = False) -> list[str]:
    """Those of `jkts` that could revoke at the provider: an ACTIVE, ECDH-ready key on
    a cloud runner (only cloud runners keep or revoke). `up`: and that runner has been heard
    from within `REVOKER_GONE_AFTER`. Sorted. Each is returned as `jkts` names it: a v3 entry names
    a machine by its RSA kid (`zk.device_targets`)."""
    jkts = [t for t in jkts if t]
    heard = timezone.now() - REVOKER_GONE_AFTER
    keys = (RunnerDeviceKey.objects.filter(
        Q(ecdh_jkt__in=jkts) | Q(rsa_kid__in=jkts), status=RunnerDeviceKey.ACTIVE, ecdh_approved_at__isnull=False,
        runner__kind=Runner.CLOUD).exclude(ecdh_jkt="").exclude(runner__status=Runner.RETIRED)
        .select_related("runner"))
    named = {("device", t) for t in jkts}
    return sorted(t for k in keys if not up or (k.runner.last_heartbeat_at or heard) > heard
                  for _, t in zk.device_targets(k) & named)


def _writer_provable(conn: Connection, sig: dict | None) -> bool:
    """Could a machine accept the envelope `sig` belongs to? Its writer must be the owner's
    key, one of the statement's computers, canopy-web's key if the statement names it, or a
    device a key the statement names vouches for: the check a box makes before it uses, or
    revokes, anything (contract §0.4)."""
    by = (sig or {}).get("by") or {}
    if by.get("kind") == "member":
        return by.get("target") == conn.owner_user_id
    target = by.get("target")
    if by.get("kind") != "device" or not target:
        return False
    st = conn.statement or {}
    if target in st.get("my_computers", []) or target == st.get("canopy_web"):
        return True
    if target in statement_charters(conn, st, live_only=False):
        return True
    trusted = {conn.owner_key, *st.get("endorsers", [])} - {""}
    for e in as_signed(conn, zk_endorse.endorsements_of_device(statement_agent_pks(st), target)):
        jwk = e["by_public_jwk"]
        if (jwk and device_keys.thumbprint(jwk) in trusted
                and zk_endorse.verify(e["agent_id"], kind="device", target=target, key_jkt=target, sig=e["sig"],
                                      endorser_jwk=jwk)):
            return True
    return False


def owner_rsa_jwk(conn: Connection) -> dict | None:
    """The owner's RSA person key, from the keyset `owner_key` names (its P-256 key, which bound the
    RSA key when it was stored: `zk.add_rsa_key`). None for an owner with no RSA key yet."""
    if not conn.owner_user_id or not conn.owner_key or not str(conn.owner_user_id).isdecimal():
        return None
    ks = UserVaultKeyset.objects.filter(user_id=int(conn.owner_user_id)).first()
    if ks is None or not ks.rsa_kid or device_keys.thumbprint(ks.public_jwk) != conn.owner_key:
        return None
    return ks.rsa_public_jwk


def endorsements_of_device_v3(agent_ids, kid: str) -> list[dict]:
    """`zk_endorse.endorsements_of_device` for an endorsement v3 of the machine key `kid` (its RSA
    kid, or its ECDH thumbprint under `ecdh-es`): every one for the agents `agent_ids`, as a client
    verifies it, each with its `agent_id`, whether or not the device still reads the agent. For a
    reader judging a past v3 write."""
    rows = list(AgentVaultEndorsement.objects.filter(agent_id__in=list(agent_ids), kind="device", target=kid,
                                                     key_jkt=kid).exclude(key_alg="").select_related("endorser"))
    keys = {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user_id__in={e.endorser_id for e in rows})}
    out = []
    for e in rows:
        row = zk_endorse._row(e, keys)
        if row is not None:
            out.append({**row, "agent_id": str(e.agent_id)})
    return out


def _endorsed_v3(conn: Connection, st: dict, target: str) -> bool:
    """Does a person the v3 statement trusts (the owner, or an `endorsers` jkt) vouch by an
    endorsement v3 for the machine key `target`, for an agent the statement names?"""
    trusted = {conn.owner_key, *st.get("endorsers", [])} - {""}
    rows = (AgentVaultEndorsement.objects
            .filter(agent_id__in=statement_agent_pks(st), kind="device", target=target, key_jkt=target)
            .exclude(key_alg=""))
    keysets = {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user_id__in={e.endorser_id for e in rows})}
    for e in rows:
        ks = keysets.get(e.endorser_id)
        if ks is None or device_keys.thumbprint(ks.public_jwk) not in trusted:
            continue
        signer = ks.rsa_public_jwk if e.sig_alg == crypto_registry.RSA_PSS_4096 and ks.rsa_kid == e.endorser_jkt \
            else ks.public_jwk if device_keys.thumbprint(ks.public_jwk) == e.endorser_jkt else None
        if signer and zk_endorse.verify_v3(e.agent_id, kind="device", target=target, key_alg=e.key_alg,
                                           key_kid=target, sig_alg=e.sig_alg, sig=e.sig, endorser_jwk=signer):
            return True
    return False


def writer_provable_v3(conn: Connection, by: dict, *, server_kid: str = "", server_signer_kid: str = "") -> bool:
    """Could a reader accept a v3 envelope written by `by` (a shape-checked v3 writer sig's)? Its key
    must be the owner's RSA key, canopy-web's signing key under its recipient kid when the v3
    statement names both, or a machine's own key that is one of the statement's computers or that a
    trusted person vouches for (connections v3 §3, §4). Judged by the stored statement, never by
    today's recipients."""
    st = conn.statement or {}
    if not wire_v3.is_v3_statement(st):
        return False
    try:
        key = crypto_registry.kid(by["public_jwk"])
    except (crypto_registry.ShapeError, KeyError, TypeError):
        return False
    if by.get("kind") == "member":
        owner = owner_rsa_jwk(conn)
        return by.get("target") == str(conn.owner_user_id) and owner is not None and key == crypto_registry.kid(owner)
    target = by.get("target")
    if by.get("kind") != "device" or not target:
        return False
    if "canopy_web" in st and target == st["canopy_web"]:
        return target == server_kid and key == st.get("canopy_web_signer") == server_signer_kid
    if key != target:
        return False
    return target in st.get("my_computers", []) or _endorsed_v3(conn, st, target)


def revokers(conn: Connection) -> list[str]:
    """The machines holding `conn` that could revoke it now: an active cloud box it is
    sealed to and not long gone (`_revokers`), and an envelope that box can accept. A signer
    deleted with their endorsements can leave one no machine will read, and a stopped box
    revokes nothing: waiting on either would refuse a reconnect for days. None means
    nothing will: a disconnect deletes it at once, and the sweep any it was waiting on."""
    able = _revokers((t for kind, t in zk_seal.sealed_targets(conn.sealed) if kind == "device"), up=True)
    if not able or not _any_writer_provable(conn, conn.sealed_sig):
        return []
    if conn.access_sealed and not _any_writer_provable(conn, conn.access_sig):
        return []
    return able


def _any_writer_provable(conn: Connection, sig: dict | None) -> bool:
    """`_writer_provable` for a v1 sig, `writer_provable_v3` for a v3 one (canopy-web's own kids
    from the cache: callers may hold a row lock)."""
    if wire_v3.is_v3_sig(sig):
        server_kid, signer_kid = server_kids()
        return writer_provable_v3(conn, sig.get("by") or {}, server_kid=server_kid, server_signer_kid=signer_kid)
    return _writer_provable(conn, sig)


def _last_holder(kept: set[tuple[str, str]], dropped: set[tuple[str, str]]) -> tuple[str, str] | None:
    """The one dropped machine to keep so a revoke still has a holder: only when no
    kept recipient could revoke, and only a machine that could (`_revokers`). A
    revoked key, a laptop or a computer is never kept: with nothing able to revoke,
    the delete-at-once path applies instead."""
    if _revokers(t for kind, t in kept if kind == "device"):
        return None
    able = _revokers(t for kind, t in dropped if kind == "device")
    return ("device", able[0]) if able else None


def prune(conn: Connection) -> list[str]:
    """Drop from both envelopes (and their writer sigs) every recipient that may no
    longer open it: each recipient carries its own ciphertext, so this decrypts
    nothing. When no kept machine could revoke it, one dropped machine that could (an
    active cloud box) stays, so a revoke still has a holder. Only an `active` row:
    nothing while `unshared` (sealed to the owner alone) or `revoking` (its holders
    are revoking it). canopy-web's key goes only because the statement stopped naming it or a
    readable key differs, never because its key can't be read or is unset
    (`unconfirmed_server_target`). Returns what was dropped (runner names, `person <id>`);
    empty when nothing changed."""
    warm_server_key(conn)
    with transaction.atomic():
        fresh = Connection.objects.select_for_update().filter(pk=conn.pk).first()
        if fresh is None or fresh.state != Connection.ACTIVE or not fresh.sealed:
            return []
        allowed = targets(recipients(fresh, cached_only=True)) | unconfirmed_server_target(fresh)
        _, dropped = zk_seal.keep_only(fresh.sealed, allowed)
        if dropped:
            last = _last_holder(zk_seal.sealed_targets(fresh.sealed) - dropped, dropped)
            if last is not None:
                allowed.add(last)
        sealed, dropped = zk_seal.keep_only(fresh.sealed, allowed)
        access, access_dropped = zk_seal.keep_only(fresh.access_sealed, allowed)
        if (not dropped and not access_dropped) or not zk_seal.sealed_targets(sealed):
            return []
        fresh.sealed, fresh.sealed_digest = sealed, vault_engine.value_digest(sealed)
        fresh.sealed_sig = wire.keep_only_sig(fresh.sealed_sig, allowed)
        if access_dropped:
            if zk_seal.sealed_targets(access):
                fresh.access_sealed, fresh.access_sig = access, wire.keep_only_sig(fresh.access_sig, allowed)
            else:
                fresh.access_sealed, fresh.access_sig, fresh.access_expires_at = "", None, None
        fresh.save(update_fields=["sealed", "sealed_digest", "sealed_sig", "access_sealed", "access_sig",
                                  "access_expires_at", "updated_at"])
    conn.refresh_from_db()
    gone = dropped | access_dropped
    jkts = [t for kind, t in gone if kind == "device"]
    names = {t: k.runner.name for k in keys_named(jkts) for t in names_of(k)}
    return sorted({names.get(t, t) for t in jkts} | {f"person {t}" for kind, t in gone if kind == "member"})


def charters_ended(sigs) -> list[str]:
    """Fleet charters with signatures `sigs` ended (`fleet_charters.on_ended`): prune every active
    connection whose statement carries one, so the fleet's machines lose their copies (`prune`
    decrypts nothing) unless something else still admits them, and get no new one. A machine that
    already read the token could have kept it, as with any removal; to retire that, disconnect and
    connect again. Returns the ids pruned."""
    sigs = set(sigs)
    out = []
    for conn in Connection.objects.filter(state=Connection.ACTIVE, statement__has_key="charters"):
        carried = {c.get("sig") for c in (conn.statement or {}).get("charters") or [] if isinstance(c, dict)}
        if carried & sigs and prune(conn):
            out.append(str(conn.pk))
    return out
