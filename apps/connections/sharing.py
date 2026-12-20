"""The owner shares a connection: a signed grant statement and an envelope their
browser re-sealed to the machines it allows.

canopy-web signs nothing, and opens the envelope only if the statement names it
(`canopy_web`), which only the owner can sign. The owner's browser opens
the refresh token with their vault key, signs the statement (contract §0.3) and
seals the token again to its owner and the devices the statement allows, with
a writer MAC per recipient (§0.4). Here canopy-web checks what it can:

- the signer is the owner — the holder of `owner_key`, which is sealed inside
  the envelope at connect, so a machine checks the same key (R10);
- the signature verifies, and the version only moves forward;
- every agent the statement ADDS is one the signer administers, in the app's
  workspace (one already lent may stay listed after its lender stopped
  administering it: `recipients.grants_in_force` drops it);
- `my_computers` are the signer's own enrolled machines (none for an agent's);
- `endorsers` is well formed; whom to trust is the owner's to say, and `recipients`
  holds the envelope to it;
- the write replaces what the browser read (`expect`), and its recipients are
  the owner and machines the statement allows (`recipients`), nobody else;
- the writer MAC list covers the envelope and names the owner as the writer;
- a `canopy_web` key the statement names is canopy-web's own current key, and the deployment
  accepts it (`CONNECTIONS_SERVER_STATEMENTS`): the statement then switches `server_use` on, and
  one that omits it switches it off. Naming only canopy-web is a valid first share. A connection
  lent with limits (`Connection.limited`) is never canopy-web's: naming it is refused.
- `charters` (v1 only) are fleet charters the signer signed with the key `owner_key` names,
  still live, for the organisation the connection's app is in; and every machine the statement
  reaches reads them (`canopy_release.reads_connection_charters`), since an older canopy refuses
  such a statement whole. The statement's signature covers them, so canopy-web cannot add one.

Then the `ConnectionGrant` rows follow the statement, the row is `active`, and
recipients that no longer qualify are pruned.

An agent or a team is taken OFF a connection with no passkey (`remove_agent`, `remove_team`): canopy-web may always
hand out less than the signed statement allows. The grant (or the team share and the grants made through it) goes
at once, recipients that no longer qualify are pruned, and a `ConnectionGrantRemoval` row stays behind, so a later
share still naming that agent from the older choice is refused (409 `agent_removed`) unless it adds the agent again
on purpose (`add_agents`), under a fresh signed statement.

A share may also name TEAMS (`ConnectionTeamShare`, docs/architecture/vault-connections.md): a standing intent that
the team's agents use it. The statement must still list every agent of each such team that the signer
administers; a team is added only by someone in it who administers all of its agents. An agent that joins
later waits for the next signed share; one that leaves stops at once (`ConnectionGrant.via_team`).
"""
from __future__ import annotations

from django.conf import settings
from django.db import transaction
from django.db.models import F

from apps.agents.credentials import vault_engine, zk_endorse, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.agents.models import Agent
from apps.common import crypto_policy, crypto_registry
from apps.harness import canopy_release, device_keys, fleet_agents, fleet_charters
from apps.harness.models import FleetCharter
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import services as workspaces
from apps.workspaces.models import Workspace
from apps.workspaces.teams import ELSEWHERE

from . import providers, server_key, server_key_rsa, services, tokens, wire, wire_v3
from . import recipients as rcpt
from .models import Connection, ConnectionGrant, ConnectionGrantRemoval, ConnectionTeamShare
from .wire import WireError


def visible(conn: Connection, user) -> bool:
    """May `user` see that `conn` exists: their own, or an agent's they administer.
    Anyone else gets a 404, so ids cannot be probed."""
    if conn.user_id is not None:
        return conn.user_id == user.pk
    return conn.agent.is_admin(user)


def _owner_keyset(conn: Connection, user, by_jkt: str | None = None) -> UserVaultKeyset:
    """`user`'s keyset when they hold `owner_key` (and `by_jkt` names it); 403
    `not_the_owner_key` otherwise. Only that key re-signs (R10)."""
    ks = UserVaultKeyset.objects.filter(user=user).first()
    jkt = device_keys.thumbprint(ks.public_jwk) if ks is not None else ""
    if (ks is None or conn.signer_id != user.pk or not conn.owner_key or jkt != conn.owner_key
            or (by_jkt is not None and by_jkt != jkt)):
        raise WireError(403, "not_the_owner_key",
                        "Only the vault key this connection was sealed to can share it, and yours is not that "
                        "key now. Disconnect it, then connect it again to share it yourself.")
    return ks


def _not_revoking(conn: Connection) -> None:
    if conn.state == Connection.REVOKING:
        raise WireError(409, "revoking", "This connection is being disconnected.")


def _choosable(conn: Connection, user) -> list[Agent]:
    """The agents `user` may lend `conn` to: those they administer in the app's workspace, or in
    a workspace of theirs below it that connects with it (`services.app_reaches`: a team or a
    division using its organisation's app). For an agent's connection, its own agent among them.
    Only the workspaces `user` is in are looked at, so a team they are not in offers nothing."""
    if conn.agent_id is not None and not rcpt.owner_agent_usable(conn):
        return []
    mine = workspaces.user_workspace_slugs(user) - {conn.app.workspace_id}
    where = {conn.app.workspace_id} | services.reached_workspaces(conn.app, mine)
    return rcpt.administered(user, Agent.objects.filter(workspace_id__in=where).order_by("slug"))


def _choosable_teams(conn: Connection, user) -> list[Workspace]:
    """The teams `user` may share `conn` with: those they are in that the app reaches (`services.app_reaches`).
    A team they are not in is never offered, named or hinted at."""
    if conn.agent_id is not None and not rcpt.owner_agent_usable(conn):
        return []
    mine = workspaces.user_workspace_slugs(user)
    teams = Workspace.objects.filter(slug__in=mine, kind=Workspace.TEAM).order_by("display_name")
    return [t for t in teams if services.app_reaches(conn.app, t.slug)]


def _team_agents(team_slug: str) -> list[Agent]:
    return list(Agent.objects.filter(workspace_id=team_slug).order_by("slug"))


def team_shares(conn: Connection) -> list[dict]:
    """Each team `conn` is shared with: its agents the stored statement names, the ones it does not yet
    (`waiting`: they joined since the last share, and get nothing until the owner shares again), and the ones
    lent through it that have left the team (`left`: no longer handed it). Slugs; callers conceal."""
    named = set(rcpt.statement_agent_pks(conn.statement))
    out = []
    for ts in conn.team_shares.select_related("team").order_by("team__display_name", "team_id"):
        members = [a for a in _team_agents(ts.team_id) if a.pk != conn.agent_id]
        left = (ConnectionGrant.objects.filter(connection=conn, via_team_id=ts.team_id)
                .exclude(agent__workspace_id=ts.team_id).select_related("agent").order_by("agent__slug"))
        out.append({"team": ts.team_id, "name": ts.team.display_name,
                    "agents": [a.slug for a in members if a.pk in named],
                    "waiting": [a.slug for a in members if a.pk not in named],
                    "left": [g.agent.slug for g in left],
                    "tool_classes": list(ts.tool_classes or [])})
    return out


def _team_choices(conn: Connection, user) -> list[dict]:
    """What the connection's page offers as teams: each the signer may share with, by agent id (the statement's
    currency), with whether it is shared now and what is waiting or has left."""
    shared = {ts.team_id: ts for ts in conn.team_shares.all()}
    named = set(rcpt.statement_agent_pks(conn.statement))
    left = {}
    for g in (ConnectionGrant.objects.filter(connection=conn, via_team__isnull=False)
              .exclude(agent__workspace_id=F("via_team_id"))):
        left.setdefault(g.via_team_id, []).append(str(g.agent_id))
    out = []
    for t in _choosable_teams(conn, user):
        members = [a for a in _team_agents(t.slug) if a.pk != conn.agent_id]
        ts = shared.get(t.slug)
        out.append({"slug": t.slug, "name": t.display_name, "agents": [_agent_out(a) for a in members],
                    "shared": ts is not None,
                    "tool_classes": list(ts.tool_classes) if ts is not None else ["read"],
                    "waiting": [str(a.pk) for a in members if ts is not None and a.pk not in named],
                    "left": left.get(t.slug, [])})
    return out


def _shared_now(conn: Connection, user) -> dict:
    """Who `conn` is shared with now, as `user` may read it, for the page that lists it without opening anything:
    each grant (`granted`; an agent in a team `user` is not in is "an agent elsewhere", with no id or slug), how
    many teams it is shared with that `user` is not in (`teams_elsewhere`), and the agents taken off it
    (`removed`, ids), which a share names again only by adding them on purpose."""
    mine = workspaces.user_workspace_slugs(user)
    granted = []
    for g in conn.grants.select_related("agent__workspace").order_by("agent__slug"):
        if g.agent_id == conn.agent_id:
            continue
        if _concealed_agent(g.agent, mine):
            granted.append({"id": "", "slug": "", "name": f"an agent {ELSEWHERE}",
                            "via_team": ELSEWHERE if g.via_team_id else "",
                            "tool_classes": list(g.tool_classes or []), "may_remove": False})
            continue
        granted.append({"id": str(g.agent_id), "slug": g.agent.slug, "name": g.agent.name,
                        "via_team": (g.via_team_id if g.via_team_id in mine else ELSEWHERE) if g.via_team_id
                        else "",
                        "tool_classes": list(g.tool_classes or []),
                        "may_remove": may_remove_grant(conn, user, g.agent, mine)})
    return {"granted": granted,
            "teams_elsewhere": conn.team_shares.exclude(team_id__in=mine).count(),
            "removed": [str(pk) for pk in sorted(removed_agent_pks(conn))]}


def _unreachable(conn: Connection, user) -> list[dict]:
    """The agents the stored statement lends `conn` to that no machine can receive it for (`recipients.unreachable`),
    so the page can say so beside each without opening anything; never one in a team `user` is not in."""
    gaps = rcpt.unreachable(conn)
    if not gaps:
        return []
    mine = workspaces.user_workspace_slugs(user)
    agents = {a.slug: a for a in Agent.objects.filter(slug__in=[g["agent"] for g in gaps]).select_related("workspace")}
    return [g for g in gaps if g["agent"] in agents and not _concealed_agent(agents[g["agent"]], mine)]


def _agent_out(agent: Agent) -> dict:
    return {"id": str(agent.pk), "slug": agent.slug, "name": agent.name}


def server_state(conn: Connection) -> dict:
    """What the browser needs to offer canopy-web as a reader: whether its key can be read (a KMS
    failure is `available` false, never an error), the key, the row's switch, whether the deployment
    accepts it in a statement, whether canopy-web can be offered it at all (`provider_calls`: a
    provider it calls, and not lent with limits), and `reachable`: whether the stored envelope is
    sealed to it now."""
    jwk = None
    if server_key.available():
        try:
            jwk = server_key.public_jwk()
        except server_key.Unavailable:
            jwk = None
    cls = providers.CLASSES.get(conn.provider)
    return {"available": jwk is not None, "thumbprint": device_keys.thumbprint(jwk) if jwk else "",
            "public_jwk": jwk, "on": conn.server_use,
            "statements_enabled": bool(getattr(settings, "CONNECTIONS_SERVER_STATEMENTS", False)),
            "provider_calls": bool(cls and cls.server_calls and not conn.limited),
            "reachable": rcpt.server_reachable(conn), "rsa": server_rsa_state()}


def server_rsa_state() -> dict | None:
    """canopy-web's v3 keys as a writer targets them (connections v3 §3): the recipient key and
    the signing key with their kids. None when they are not set up or KMS can't be read now."""
    if not server_key_rsa.available():
        return None
    try:
        recipient = server_key_rsa.public_jwk(server_key_rsa.RECIPIENT)
        signer = server_key_rsa.public_jwk(server_key_rsa.SIGNER)
    except server_key.Unavailable:
        return None
    return {"kid": crypto_registry.kid(recipient), "public_jwk": recipient,
            "signer_kid": crypto_registry.kid(signer), "signer_public_jwk": signer}


def share_state(conn: Connection, user) -> dict:
    """What the owner's browser needs to share `conn`: the envelopes, the stored
    statement, the owner's key, every recipient the owner could choose (each
    machine with the agent that admits it, or `mine` for their own computer) and
    the endorsements to check those machines and the envelopes' last writer by. Owner only."""
    _not_revoking(conn)
    ks = _owner_keyset(conn, user)
    agents = _choosable(conn, user)
    person_algs = crypto_policy.policy()["kem"][crypto_policy.PERSON]
    signable = rcpt.signable_charters(conn, agents) if conn.owner_user_id == str(user.pk) else {}
    candidates = [{"kind": "member", "target": str(user.pk), "public_jwk": ks.public_jwk, "agent_id": "",
                   "runner_name": "", "mine": True, "kem_algs": person_algs, "reads_connections_v3": True,
                   "reads_charters": True}]
    candidates += [{"kind": "device", "target": k.ecdh_jkt, "public_jwk": k.ecdh_public_jwk,
                    "agent_id": str(a.pk) if a else "", "runner_name": k.runner.name,
                    "mine": k.runner.owner_id == user.pk,
                    "rsa_kid": k.rsa_kid if k.rsa_ready else "",
                    "rsa_public_jwk": k.rsa_public_jwk if k.rsa_ready else None,
                    "kem_algs": crypto_policy.policy()["kem"][crypto_policy.device_principal(k)],
                    "reads_connections_v3": takes_v3(k), "v3_why": v3_why(k),
                    "reads_charters": canopy_release.reads_connection_charters(k.runner.health),
                    "chartered": a is not None and k.ecdh_jkt in signable.get(a.pk, set())}
                   for k, a in rcpt.candidate_reasons(conn, agents, user)]
    # A machine's endorsements name it by its ECDH thumbprint (v1) or its RSA kid (v3).
    devices = {c["target"] for c in candidates if c["kind"] == "device"} | \
        {c["rsa_kid"] for c in candidates if c.get("rsa_kid")}
    endorsements = tokens.with_writer_endorsements(conn, [
        {**e, "agent_id": str(a.pk)} for a in agents for e in zk_endorse.endorsements(a)
        if e["kind"] == "device" and e["target"] in devices])
    return {
        "id": conn.pk, "binding": conn.binding, "provider": conn.provider,
        "title": services.audience_title(conn.provider, conn.app.audience), "account_id": conn.account_id,
        "account_label": conn.account_label, "state": conn.state,
        "sealed": conn.sealed, "sealed_sig": conn.sealed_sig, "sealed_digest": conn.sealed_digest,
        "access_sealed": conn.access_sealed, "access_sig": conn.access_sig,
        "statement": conn.statement, "statement_sig": conn.statement_sig,
        "endorsers": (conn.statement or {}).get("endorsers", []),
        "owner_agent": _agent_out(conn.agent) if conn.agent_id is not None else None,
        "owner": tokens._owner(conn),
        "candidates": candidates, "endorsements": endorsements,
        "agents": [_agent_out(a) for a in agents],
        "teams": _team_choices(conn, user),
        **_shared_now(conn, user),
        "unreachable": _unreachable(conn, user),
        "agent_tools": [{"agent": g.agent.slug, "tool_classes": list(g.tool_classes or [])}
                        for g in conn.grants.select_related("agent").order_by("agent__slug")
                        if g.agent_id != conn.agent_id],
        "server": server_state(conn),
        "expires_at": conn.expires_at, "owner_turns_only": conn.owner_turns_only,
        "owner_rsa": rcpt.owner_rsa(conn), "statement_v": statement_v(conn),
        "connections_v3_min_cli": canopy_release.CONNECTIONS_V3_MIN_CLI,
        "my_charters": my_charters(conn, user),
        "charters_min_cli": canopy_release.CONNECTION_CHARTERS_MIN_CLI,
        "vault_setup": vault_setup(conn, user, agents),
        "vault_setup_on_add": vault_setup_on_add(conn, user, agents),
    }


def _org_root(conn: Connection) -> str:
    return workspaces.tree_roots({conn.app.workspace_id}).get(conn.app.workspace_id, conn.app.workspace_id)


def my_charters(conn: Connection, user) -> list[dict]:
    """`user`'s own live fleet charters for the organisation `conn`'s app is in, signed with the key
    the envelope names (`owner_key`), in a statement's `charters` shape. Only a v1 statement carries
    them; the browser checks each signature with its own key before signing one in."""
    if statement_v(conn) == 3 or not conn.owner_key:
        return []
    keys = wire.CHARTER_KEYS
    return [{k: c[k] for k in keys} for c in fleet_charters.mine_for_record(user, _org_root(conn))
            if c["by_jkt"] == conn.owner_key]


def vault_setup(conn: Connection, user, agents=None) -> list[str]:
    """The slugs of the agents the stored statement lends `conn` to (never the owner agent, and never
    an agent merely offered on the page: `agents` is ignored) whose vault has no key yet that `user`
    may make it for (`fleet_agents.may_make_first_key`), so the share's passkey touch does it. Making
    a vault's first key changes who can read it, so it is done only for an agent this share lends to."""
    pks = set(rcpt.statement_agent_pks(conn.statement)) - {conn.agent_id}
    pks -= set(conn.grant_removals.values_list("agent_id", flat=True))
    if not pks:
        return []
    every = Agent.objects.filter(pk__in=pks, zk_kv=0)
    return sorted({a.slug for a in every if fleet_agents.may_make_first_key(a, user)})


def vault_setup_on_add(conn: Connection, user, agents) -> list[str]:
    """The slugs of the agents the page offers (`agents`, and every agent of a team `user` may share with)
    that the stored statement does not lend `conn` to yet, whose vault would get its first key from the
    passkey touch that adds them (`vault_setup` once they are lent it). The page names them before that
    touch."""
    named = set(rcpt.statement_agent_pks(conn.statement)) | {conn.agent_id}
    offered = {a.pk: a for a in agents}
    for t in _choosable_teams(conn, user):
        offered.update({a.pk: a for a in _team_agents(t.slug)})
    return sorted({a.slug for pk, a in offered.items()
                   if pk not in named and not a.zk_kv and fleet_agents.may_make_first_key(a, user)})


def statement_v(conn: Connection) -> int:
    """The stored statement's format: 0 never shared, 1 connections v1 (P-256), 3 connections v3."""
    st = conn.statement
    if not isinstance(st, dict) or not conn.statement_version:
        return 0
    return 3 if wire_v3.is_v3_statement(st) else 1


#: Where a machine's key must live for it to sign what it writes to a v3 connection (connections v3
#: §4: a writer signs with its own key). An RSA key held in memory signs `rsa-pss-4096`; a machine
#: with no approved RSA key signs `es256` with its P-256 key, which only a software key can. A KMS
#: `ENCRYPT_DECRYPT` key, the KMS broker and a hardware P-256 key cannot sign, and an unsaid store
#: is not assumed to.
V3_SIGNING_RSA_STORES = frozenset({"software", "dpapi", "secure-enclave-sealed", "tpm-sealed"})
V3_SIGNING_ECDH_STORES = frozenset({"software"})


def signs_v3(key) -> bool:
    """Can machine `key` sign a connections v3 write-back (a refresh, a keeper re-seal) by the key
    canopy-web names it by in a v3 connection (`recipients.v3_key`)? A cloud box whose keys are in
    KMS cannot: sealed into a v3 connection, it could read the token but never refresh it."""
    if key.rsa_ready:
        return key.rsa_store in V3_SIGNING_RSA_STORES
    return key.ecdh_store in V3_SIGNING_ECDH_STORES


def takes_v3(key) -> bool:
    """May a v3 share be sealed to machine `key`: its CLI reads and writes connections v3
    (`canopy_release.CONNECTIONS_V3_MIN_CLI`) and it can sign what it writes (`signs_v3`)."""
    return canopy_release.reads_connections_v3(key.runner.health) and signs_v3(key)


def v3_why(key) -> str:
    """Why a v3 share cannot be sealed to machine `key`, for the owner; "" when it can."""
    if not canopy_release.reads_connections_v3(key.runner.health):
        return (f"its canopy CLI can't read RSA-4096 connections yet (needs canopy "
                f"{canopy_release.CONNECTIONS_V3_MIN_CLI} or later)")
    if not signs_v3(key):
        return ("its keys can't sign a refreshed token (they are held in AWS KMS or hardware that only "
                "decrypts), so it could not keep an RSA-4096 connection fresh")
    return ""


def v3_ready(conn: Connection, *, pairs=None, facts=None) -> bool:
    """Would its owner re-sharing `conn` now, with the same choices, make it v3: the owner has an RSA
    key bound to the key `owner_key` names; if canopy-web uses it, canopy-web's RSA keys are set up;
    and every machine the stored statement reaches runs a CLI that reads connections v3
    (`canopy_release.CONNECTIONS_V3_MIN_CLI`), can sign a v3 write (`signs_v3`) and, if an agent's,
    has an approved RSA key endorsed v3
    by someone the statement trusts. The owner's browser decides for itself when they share (it
    trusts only what it can check); this only says whether to offer it. False for a v3 one."""
    if statement_v(conn) == 3 or conn.state != Connection.ACTIVE or rcpt.owner_rsa(conn) is None:
        return False
    if conn.server_use and (conn.statement or {}).get("canopy_web") and not server_key_rsa.available():
        return False
    st = conn.statement or {}
    trusted = {conn.owner_key, *st.get("endorsers", [])} - {""}
    for k, agent in (rcpt.device_reasons(conn, facts=facts) if pairs is None else pairs):
        if not takes_v3(k):
            return False
        if agent is not None and not (k.rsa_ready and k.rsa_kid in rcpt._vouched_v3(agent, trusted, facts)):
            return False
    return True


def _check_agents(conn: Connection, user, agent_pks: list[int]) -> None:
    kept = set(conn.grants.values_list("agent_id", flat=True))
    added = [pk for pk in agent_pks if pk not in kept]
    if not added:
        return
    found = {a.pk: a for a in Agent.objects.filter(pk__in=added)}
    mine = {a.pk for a in rcpt.administered(user, found.values())}
    for pk in added:
        if pk not in mine:
            raise WireError(403, "not_an_admin", "You can lend a connection only to agents you administer.")
        if not services.app_reaches(conn.app, found[pk].workspace_id):
            raise WireError(422, "agent_outside_workspace",
                            f"{found[pk].slug} is not in the workspace whose app made this connection, "
                            "or in one below it that connects with that app.")


def _check_teams(conn: Connection, user, team_slugs: list[str], agent_pks: list[int]) -> list[Workspace]:
    """The teams a share names, checked: each one the signer may share with (`_choosable_teams`; 403
    `not_in_team` otherwise, one answer whether or not it exists); a team newly added only by someone who
    administers every agent of it (403 `not_an_admin`); and the statement lists every agent of each team
    that the signer administers (422 `team_agent_missing`)."""
    wanted = list(dict.fromkeys(team_slugs))
    if not wanted:
        return []
    allowed = {t.slug: t for t in _choosable_teams(conn, user)}
    for slug in wanted:
        if slug not in allowed:
            raise WireError(403, "not_in_team", "You can share only with a team you are in that uses this "
                                                "connection's app.")
    kept = set(conn.team_shares.values_list("team_id", flat=True))
    listed = set(agent_pks)
    for slug in wanted:
        members = [a for a in _team_agents(slug) if a.pk != conn.agent_id]
        mine = {a.pk for a in rcpt.administered(user, members)}
        if slug not in kept:
            others = sorted(a.slug for a in members if a.pk not in mine)
            if others:
                raise WireError(403, "not_an_admin", f"You can share with {allowed[slug].display_name} only if you "
                                                     f"administer all of its agents; you don't administer "
                                                     f"{', '.join(others)}.")
        missing = sorted(a.slug for a in members if a.pk in mine and a.pk not in listed)
        if missing:
            raise WireError(422, "team_agent_missing", f"Sharing with {allowed[slug].display_name} lends it to all "
                                                       f"of its agents; the statement leaves out {', '.join(missing)}.")
    return [allowed[s] for s in wanted]


def _check_machines(conn: Connection, user, jkts: list[str], *, v3: bool = False) -> None:
    """`my_computers` are the owner's own enrolled machines; under v3 each named by its v3 key
    (its RSA kid once approved, else its ECDH thumbprint: `recipients.v3_key`)."""
    if not jkts:
        return
    if conn.agent_id is not None:
        raise WireError(422, "not_your_machine", "An agent's connection is used only by the machines that run it.")
    mine = {rcpt.v3_key(k)[0] if v3 else k.ecdh_jkt for k in rcpt.my_machines(user, jkts, v3=v3)}
    if set(jkts) - mine:
        raise WireError(422, "not_your_machine",
                        "Use on my computers lists only your own enrolled computers "
                        "(canopy vault device --enroll).")


def _check_envelope(value, sig, *, name: str, allowed: set, user, ks, expect: str, must_include=()) -> None:
    try:
        zk_seal.check_sealed_value(value, name)
    except ZkError as exc:
        raise WireError(422, exc.code, str(exc)) from None
    given = zk_seal.sealed_targets(value)
    stray = sorted(t for _, t in given - allowed)
    if stray or not set(must_include) <= given:
        raise WireError(422, "foreign_reader",
                        f"{name} may be sealed only to you and the machines the statement allows"
                        + (f": {', '.join(stray)}" if stray else "; it must include you"))
    if sig is None:
        raise WireError(422, "bad_writer_sig", f"{name}: every envelope you write carries its writer MACs.")
    wire.check_writer_sig(value, sig)
    by = sig["by"]
    if by["kind"] != "member" or by["target"] != str(user.pk) or device_keys.thumbprint(by["public_jwk"]) != \
            device_keys.thumbprint(ks.public_jwk):
        raise WireError(422, "bad_writer_sig", f"{name}: the writer must be you, by your vault key.")
    if sig["expect"] != expect:
        raise WireError(422, "bad_writer_sig", f"{name}: the writer MACs name another value to replace.")


def _check_envelope_v3(value, sig, *, name: str, binding: str, recipients: list, user, owner_rsa: dict,
                       expect: str, must_include=()) -> None:
    """A v3 envelope the owner's browser wrote (connections v3 §2, §4): a `zks3` value to exactly the
    recipients the statement allows, each entry made by the alg and to the key `recipients` names,
    and a writer signature by the owner's RSA key over every entry, replacing `expect`. canopy-web
    checks the signature itself here, as every reader will (`wire_v3`)."""
    if not isinstance(value, str) or not value.startswith(zk_seal.SEALED_V3_PREFIX):
        raise WireError(422, "zk_bad_shape", f"{name}: a v3 share's envelopes are zks3")
    try:
        zk_seal.check_sealed_value(value, name)
    except ZkError as exc:
        raise WireError(422, exc.code, str(exc)) from None
    allowed = rcpt.targets([r[:3] for r in recipients])  # each is (kind, target, public JWK, alg)
    given = zk_seal.sealed_targets(value)
    stray = sorted(t for _, t in given - allowed)
    if stray or not set(must_include) <= given:
        raise WireError(422, "foreign_reader",
                        f"{name} may be sealed only to you and the machines the statement allows"
                        + (f": {', '.join(stray)}" if stray else "; it must include you"))
    wire_v3.check_entry_keys(value, {(k, t): (j, a) for k, t, j, a in recipients}, name)
    if not wire_v3.is_v3_sig(sig):
        raise WireError(422, "bad_writer_sig", f"{name}: a v3 envelope carries a v3 writer signature.")
    wire_v3.check_writer_sig(value, sig)
    by = sig["by"]
    if by["kind"] != "member" or by["target"] != str(user.pk) or crypto_registry.kid(by["public_jwk"]) != \
            owner_rsa["kid"]:
        raise WireError(422, "bad_writer_sig", f"{name}: the writer must be you, by your RSA key.")
    if sig["expect"] != expect:
        raise WireError(422, "bad_writer_sig", f"{name}: the writer signature names another value to replace.")
    if not wire_v3.signature_verifies(value, sig, binding=binding, name=name):
        raise WireError(422, "bad_writer_sig", f"{name}: the writer signature does not verify.")


def _check_statement(conn: Connection, ks: UserVaultKeyset, statement: dict, sig: str) -> dict | None:
    """Check `statement` and its signature by its own format: v1 by the owner's P-256 key, v3 by
    their RSA key, the one their keyset binds (returned, as `rcpt.owner_rsa`; None for v1).

    The version only moves forward, and so does the FORMAT: a connection at v3 is never shared as
    v1 again (409 `statement_downgrade`). A v3 statement names RSA keys and its envelopes are RSA
    wherever a recipient has one; a v1 share would put the token back under P-256 seals for every
    recipient, which is exactly what the crypto policy moves away from, and would let anyone who
    can make the owner's browser believe a v1 share is needed (say, by offering a machine that reads
    only v1) undo the move. An owner whose v3 share cannot reach a machine yet leaves it out until
    it can; v1 to v3 is always allowed."""
    if wire_v3.is_v3_statement(statement):
        wire_v3.check_statement(statement, connection_id=conn.pk, account_id=conn.account_id)
        owner_rsa = rcpt.owner_rsa(conn)
        if owner_rsa is None:
            raise WireError(422, "no_rsa_key", "A v3 share is signed by your RSA key, and your vault key has none "
                                               "yet. Unlock your vault key once, then share again.")
        if not wire_v3.verify_statement(statement, sig, owner_rsa["public_jwk"]):
            raise WireError(422, "bad_signature", "The statement's signature does not verify against your RSA key.")
    else:
        if statement_v(conn) == 3:
            raise WireError(409, "statement_downgrade",
                            "This connection is already shared as v3 (RSA-4096), so it is never shared as v1 again; "
                            "reload the page and share again.")
        wire.check_statement(statement, connection_id=conn.pk, account_id=conn.account_id)
        if not wire.verify_statement(statement, sig, ks.public_jwk):
            raise WireError(422, "bad_signature", "The statement's signature does not verify against your key.")
        owner_rsa = None
    if statement["version"] <= conn.statement_version:
        raise WireError(409, "statement_stale",
                        f"This connection is already shared at version {conn.statement_version}; "
                        "reload and share again.")
    return owner_rsa


def share(conn: Connection, *, user, statement: dict, sig: str, by_jkt: str, sealed: str, sealed_sig,
          access_sealed: str | None = None, access_sig=None, expect: str, teams: list[str] | None = None,
          add_agents: list[str] | None = None) -> Connection:
    """Store the owner's signed statement and the envelope their browser sealed to
    it; the row becomes `active`. Every refusal is a `WireError` (contract §0.6
    route 4). A v3 statement (connections v3) comes with `zks3` envelopes and v3 writer
    signatures, checked as `_check_envelope_v3` says; `by_jkt` is still `owner_key`.
    `add_agents`: the agents the owner is adding now (ids), the only way an agent taken off it
    (`ConnectionGrantRemoval`) is lent it again."""
    # Under the lock below only the cache is read, so a statement that names canopy-web warms it first,
    # whatever the row's switch says now.
    rcpt.warm_server_key(conn, wanted=isinstance(statement, dict) and "canopy_web" in statement)
    with transaction.atomic():
        conn = Connection.objects.select_for_update(of=("self",)).select_related("app", "agent").get(pk=conn.pk)
        _not_revoking(conn)
        ks = _owner_keyset(conn, user, by_jkt)
        owner_rsa = _check_statement(conn, ks, statement, sig)
        v3 = owner_rsa is not None
        named = _check_canopy_web_v3(conn, statement) if v3 else _check_canopy_web(conn, statement)
        _check_charters(conn, ks, statement)
        agent_pks = [int(a) for a in statement["agents"]]
        readded = _check_removed(conn, agent_pks, add_agents)
        _check_agents(conn, user, agent_pks)
        # None: a share that does not speak of teams (a reconnect's automatic re-share) leaves them as they are.
        chosen_teams = None if teams is None else _check_teams(conn, user, teams, agent_pks)
        _check_machines(conn, user, statement["my_computers"], v3=v3)
        if conn.agent_id is not None and conn.agent_id not in agent_pks:
            raise WireError(422, "statement_missing_owner_agent",
                            f"The statement must list {conn.agent.slug}, whose connection this is.")
        if (expect or "").strip().lower() != conn.sealed_digest:
            raise WireError(409, "zk_value_changed",
                            "The connection changed since you read it; reload and share again.")
        # The statement decides the switch, and decides it before the recipients are worked out: a row
        # that was off and now names canopy-web may be sealed to it.
        switched = conn.server_use != named
        conn.server_use = named
        owner = ("member", str(user.pk))
        if v3:
            rs = rcpt.recipients_v3(conn, statement, cached_only=True)
            _check_envelope_v3(sealed, sealed_sig, name=wire.REFRESH_NAME, binding=conn.binding, recipients=rs,
                               user=user, owner_rsa=owner_rsa, expect=conn.sealed_digest, must_include=[owner])
            if access_sealed:
                _check_envelope_v3(access_sealed, access_sig, name=wire.ACCESS_NAME, binding=conn.binding,
                                   recipients=rs, user=user, owner_rsa=owner_rsa,
                                   expect=vault_engine.value_digest(conn.access_sealed))
        else:
            allowed = rcpt.targets(rcpt.recipients(conn, statement, cached_only=True))
            if statement.get("charters"):
                _check_charters_readable(conn, statement)
            _check_envelope(sealed, sealed_sig, name=wire.REFRESH_NAME, allowed=allowed, user=user, ks=ks,
                            expect=conn.sealed_digest, must_include=[owner])
            if access_sealed:
                _check_envelope(access_sealed, access_sig, name=wire.ACCESS_NAME, allowed=allowed, user=user,
                                ks=ks, expect=vault_engine.value_digest(conn.access_sealed))

        conn.sealed, conn.sealed_sig, conn.sealed_digest = sealed, sealed_sig, vault_engine.value_digest(sealed)
        if access_sealed:
            conn.access_sealed, conn.access_sig = access_sealed, access_sig
        elif v3 and conn.access_sealed and not conn.access_sealed.startswith(zk_seal.SEALED_V3_PREFIX):
            # A v1 access token the browser could not re-seal stays out of a v3 connection: whoever
            # refreshes next writes a v3 one.
            conn.access_sealed, conn.access_sig, conn.access_expires_at = "", None, None
        conn.statement, conn.statement_sig, conn.statement_version = statement, sig, statement["version"]
        conn.state = Connection.ACTIVE
        conn.owner_endorsements = rcpt.snapshot_owner_endorsements(conn)
        conn.save()
        teams_added, teams_removed = ([], []) if chosen_teams is None else _follow_teams(conn, chosen_teams, by=user)
        added, removed = _follow_statement(conn, agent_pks, by=user)
        ConnectionGrantRemoval.objects.filter(connection=conn, agent_id__in=readded).delete()
        # The machines it now allows that hold no copy wait for a box that does.
        services.ring_keepers(conn)

    subject = services.Subject.of(conn)
    for agent in added:
        services.record_granted(subject, agent, by=user)
    for agent in removed:
        services.record_grant_revoked(subject, agent, by=user)
    for team in teams_added:
        services.record_team_share(subject, team, "team_shared", by=user)
    for team in teams_removed:
        services.record_team_share(subject, team, "team_unshared", by=user)
    services.record(subject, "shared", by=user, version=statement["version"],
                    summary=f"{conn.owner_label} shared {conn.provider} ({conn.account_label}), "
                            f"version {statement['version']}")
    if switched:
        _record_switch(subject, conn, user)
    rcpt.prune(conn)
    return conn


def _check_charters(conn: Connection, ks: UserVaultKeyset, statement: dict) -> None:
    """Each of a v1 statement's `charters` (shape: `wire.check_charters_shape`) is one the signer
    signed with the key the envelope names, is live, and is for the organisation the connection's app
    is in; 422 `bad_charter` otherwise. Nothing here makes one count: `recipients.statement_charters`
    and every box decide that again on every read."""
    charters = statement.get("charters")
    if not charters:
        return
    root = _org_root(conn)
    live = {c.sig: c for c in fleet_charters.live(FleetCharter.objects.filter(sig__in=[c["sig"] for c in charters]))}
    for c in charters:
        row = live.get(c["sig"])
        if c["by_jkt"] != conn.owner_key or device_keys.thumbprint(ks.public_jwk) != conn.owner_key:
            raise WireError(422, "bad_charter", "A connection carries only fleet approvals you signed with the "
                                                "key it is sealed to.")
        if not rcpt.charter_verifies(conn, c):
            raise WireError(422, "bad_charter", "A fleet approval's signature does not verify against your key.")
        if row is None or (row.ecdh_jkt, row.tree_root, row.signer_id) != (c["ecdh_jkt"], c["tree_root"], ks.user_id):
            raise WireError(422, "bad_charter", "A fleet approval in this share was withdrawn or is not yours; "
                                                "reload the page and share again.")
        if c["tree_root"] != root:
            raise WireError(422, "bad_charter", f"A fleet approval in this share is for {c['tree_root']}, not for "
                                                f"{root}, whose app made this connection.")


def _check_charters_readable(conn: Connection, statement: dict) -> None:
    """A statement carrying `charters` is refused whole by a canopy older than
    `canopy_release.CONNECTION_CHARTERS_MIN_CLI`, so every machine it reaches must read it; 422
    `charters_unreadable`, naming those that cannot."""
    old = sorted({k.runner.name for k in rcpt.devices(conn, statement)
                  if not canopy_release.reads_connection_charters(k.runner.health)})
    if old:
        raise WireError(422, "charters_unreadable",
                        f"{', '.join(old[:5])} run a canopy older than {canopy_release.CONNECTION_CHARTERS_MIN_CLI}, "
                        "which cannot read a fleet approval in a connection; share without it until they update.")


def _check_removed(conn: Connection, agent_pks: list[int], add_agents: list[str] | None) -> set[int]:
    """An agent taken off `conn` (`ConnectionGrantRemoval`) that the statement still names is lent it again only
    when the share adds it on purpose (`add_agents`); otherwise 409 `agent_removed`, so no older choice (a
    reconnect's automatic re-share, a tab opened before the removal) gives it back. Returns the ones added
    again, whose removal rows go once the share is stored."""
    named = set(agent_pks)
    gone = set(ConnectionGrantRemoval.objects.filter(connection=conn, agent_id__in=named)
               .values_list("agent_id", flat=True))
    if not gone:
        return set()
    adding = {int(a) for a in (add_agents or []) if str(a).isdecimal()}
    if gone - adding:
        raise WireError(409, "agent_removed",
                        "An agent this share names was taken off this connection since it was read. Reload the "
                        "page; to give it back, add it again.")
    return gone


def _check_canopy_web(conn: Connection, statement: dict) -> bool:
    """Whether `statement` names canopy-web, after checking it may: `conn` is not lent with limits,
    the deployment accepts it and it is exactly canopy-web's current key. 422 `bad_canopy_web`
    otherwise; 503 `try_again` while the key is not cached (this runs under a row lock, so KMS is not
    asked): a key we cannot read yet is not a forged one."""
    if "canopy_web" not in statement:
        return False
    if conn.limited:
        raise WireError(422, "bad_canopy_web",
                        "This connection is lent with limits, so canopy-web can't be given it. Leave \"Project "
                        "screens and apps\" off and share again.")
    if not getattr(settings, "CONNECTIONS_SERVER_STATEMENTS", False) or not server_key.available():
        raise WireError(422, "bad_canopy_web",
                        "canopy-web can't be given this connection here yet, so leave \"Project screens and "
                        "apps\" off and share again.")
    jwk = server_key.cached_public_jwk()
    if jwk is None:
        raise WireError(503, "try_again", "canopy-web could not check its own key just now; try sharing again "
                                          "in a moment.")
    if statement["canopy_web"] != device_keys.thumbprint(jwk):
        raise WireError(422, "bad_canopy_web",
                        "That is not canopy-web's current key; reload the page and share again.")
    return True


def _check_canopy_web_v3(conn: Connection, statement: dict) -> bool:
    """`_check_canopy_web` for a v3 statement: `canopy_web` and `canopy_web_signer` must be exactly
    canopy-web's RSA recipient and signing keys (`server_key_rsa`), which must be set up. With them
    unset (the default) a v3 statement can't name canopy-web, and the owner's browser writes v1 for a
    connection canopy-web uses."""
    if "canopy_web" not in statement:
        return False
    if conn.limited:
        raise WireError(422, "bad_canopy_web",
                        "This connection is lent with limits, so canopy-web can't be given it. Leave \"Project "
                        "screens and apps\" off and share again.")
    if not getattr(settings, "CONNECTIONS_SERVER_STATEMENTS", False) or not server_key_rsa.available():
        raise WireError(422, "bad_canopy_web",
                        "canopy-web can't be given this connection as v3 here yet, so leave \"Project screens and "
                        "apps\" off and share again.")
    server_kid, signer_kid = rcpt.server_kids(cached_only=True)
    if not server_kid:
        raise WireError(503, "try_again", "canopy-web could not check its own key just now; try sharing again "
                                          "in a moment.")
    if statement["canopy_web"] != server_kid or statement["canopy_web_signer"] != signer_kid:
        raise WireError(422, "bad_canopy_web",
                        "Those are not canopy-web's current keys; reload the page and share again.")
    return True


def _record_switch(subject: services.Subject, conn: Connection, user) -> None:
    on = conn.server_use
    services.record(subject, "server_use_on" if on else "server_use_off", by=user,
                    summary=f"{conn.owner_label} turned {'on' if on else 'off'} canopy-web's use of "
                            f"{conn.provider} ({conn.account_label})")


def turn_off_server_use(conn: Connection, *, user) -> Connection:
    """Give up canopy-web's access: it leaves both envelopes and the switch goes off. The owner's key
    and the stored statement are untouched, so no passkey: giving up access is always easy. Only a
    row with no statement in force (`unshared`, even one that kept an old statement from before a
    reconnect, which decides nothing): on an `active` row canopy-web is a recipient of the signed
    statement, so removing it needs a new one (409 `needs_share`: go through Share). Already off
    changes nothing. 409 `revoking` while it is being disconnected."""
    with transaction.atomic():
        row = Connection.objects.select_for_update(of=("self",)).select_related("app", "agent").get(pk=conn.pk)
        _not_revoking(row)
        if not row.server_use:
            return row
        if row.state == Connection.ACTIVE and row.statement:
            raise WireError(409, "needs_share",
                            "This connection is shared, so turning canopy-web off means sharing it again "
                            "without \"Project screens and apps\". That needs your passkey.")
        row.server_use = False
        allowed = rcpt.targets(rcpt.recipients(row))  # the switch is off: canopy-web is not among them
        row.sealed, _ = zk_seal.keep_only(row.sealed, allowed)
        row.sealed_digest = vault_engine.value_digest(row.sealed)
        row.sealed_sig = wire.keep_only_sig(row.sealed_sig, allowed)
        if row.access_sealed:
            row.access_sealed, _ = zk_seal.keep_only(row.access_sealed, allowed)
            if zk_seal.sealed_targets(row.access_sealed):
                row.access_sig = wire.keep_only_sig(row.access_sig, allowed)
            else:
                row.access_sealed, row.access_sig, row.access_expires_at = "", None, None
        row.save(update_fields=["server_use", "sealed", "sealed_digest", "sealed_sig", "access_sealed",
                                "access_sig", "access_expires_at", "updated_at"])
    _record_switch(services.Subject.of(row), row, user)
    return row


def _follow_statement(conn: Connection, agent_pks: list[int], *, by) -> tuple[list[Agent], list[Agent]]:
    """Make the `ConnectionGrant` rows the statement's agents (the owner agent is
    its own, never a grant). Returns `(added, removed)` agents."""
    want = set(agent_pks) - {conn.agent_id}
    have = {g.agent_id: g for g in conn.grants.select_related("agent__workspace")}
    removed = [have[pk].agent for pk in sorted(set(have) - want)]
    ConnectionGrant.objects.filter(connection=conn, agent_id__in=[a.pk for a in removed]).delete()
    # An agent in a team the connection is shared with is lent through that team (`via_team`), and starts with
    # what the team share gives; any other agent is lent on its own.
    shares = {ts.team_id: ts for ts in conn.team_shares.all()}
    # A signed share that still names an agent which left its team lends it on its own from now on: the
    # owner's browser keeps such an agent only when they chose it themselves.
    for pk in sorted(want & set(have)):
        g = have[pk]
        via = g.agent.workspace_id if g.agent.workspace_id in shares else None
        if g.via_team_id != via:
            g.via_team_id = via
            g.save(update_fields=["via_team"])
    added = []
    for agent in Agent.objects.filter(pk__in=want - set(have)).order_by("slug"):
        ts = shares.get(agent.workspace_id)
        ConnectionGrant.objects.create(connection=conn, agent=agent, granted_by=by,
                                       via_team_id=ts.team_id if ts else None,
                                       **({"tool_classes": list(ts.tool_classes)} if ts else {}))
        added.append(agent)
    return added, removed


def _follow_teams(conn: Connection, chosen: list[Workspace], *, by) -> tuple[list[Workspace], list[Workspace]]:
    """Make the `ConnectionTeamShare` rows the share's teams. Returns `(added, removed)` teams."""
    want = {t.slug: t for t in chosen}
    have = {ts.team_id: ts for ts in conn.team_shares.select_related("team")}
    removed = [have[s].team for s in sorted(set(have) - set(want))]
    ConnectionTeamShare.objects.filter(connection=conn, team_id__in=[t.slug for t in removed]).delete()
    added = []
    for slug in sorted(set(want) - set(have)):
        ConnectionTeamShare.objects.create(connection=conn, team=want[slug], added_by=by)
        added.append(want[slug])
    return added, removed


# ---- taking an agent or a team off, with no passkey ----------------------------------------------------------

def _concealed_agent(agent: Agent, mine: set[str]) -> bool:
    """An agent in a team `mine` (the viewer's workspaces) does not hold: never named to them (docs/architecture/
    teams.md)."""
    return agent.workspace.is_team and agent.workspace_id not in mine


def may_remove_grant(conn: Connection, user, agent: Agent, mine: set[str] | None = None) -> bool:
    """May `user`, who may see `conn` (`visible`), take `agent` off it: the person whose connection it is, or an
    admin of `agent`; never an agent in a team `user` is not in, which they are not even told about."""
    mine = workspaces.user_workspace_slugs(user) if mine is None else mine
    if _concealed_agent(agent, mine):
        return False
    return conn.user_id == user.pk or bool(rcpt.administered(user, [agent]))


def _remember_removed(conn: Connection, agents, *, by) -> None:
    for agent in agents:
        ConnectionGrantRemoval.objects.update_or_create(connection=conn, agent=agent, defaults={"removed_by": by})


def remove_agent(conn: Connection, *, user, slug: str) -> Agent:
    """Take the agent `slug` off `conn` at once, with no passkey: its grant goes, so it is handed out no more
    (`recipients.grants_in_force`), its machines are pruned from the envelopes, and a `ConnectionGrantRemoval`
    keeps any later share from giving it back unasked (`_check_removed`). The statement in force still names it
    until the owner next signs; canopy-web giving less than it allows is always safe.

    404 `not_found` when it is not lent to that agent or `user` may not take it off (one answer, so a team's
    agent is not confirmed); 409 `through_team` when it has it through a team that is still shared (take the
    team off instead); 409 `revoking` while it is being disconnected."""
    with transaction.atomic():
        conn = Connection.objects.select_for_update(of=("self",)).select_related("app", "agent").get(pk=conn.pk)
        _not_revoking(conn)
        grant = (ConnectionGrant.objects.select_related("agent__workspace")
                 .filter(connection=conn, agent__slug=slug).exclude(agent_id=conn.agent_id).first())
        if grant is None or not may_remove_grant(conn, user, grant.agent):
            raise WireError(404, "not_found", "Not Found")
        if grant.via_team_id and conn.team_shares.filter(team_id=grant.via_team_id).exists():
            raise WireError(409, "through_team", "It has this connection through a team it is shared with; take "
                                                 "the team off instead.")
        agent = grant.agent
        grant.delete()
        _remember_removed(conn, [agent], by=user)
    services.record_grant_revoked(services.Subject.of(conn), agent, by=user, during="removed")
    rcpt.prune(conn)
    return agent


def remove_team(conn: Connection, *, user, team: str) -> Workspace:
    """Take the team `team` off `conn` at once, with no passkey: the team share goes, and with it every grant made
    through it (its agents, and those that have left it since), each remembered as removed as `remove_agent`
    does. Only someone in the team: anyone else gets 404 `not_found`, the answer for a team it is not shared
    with, so a team is not confirmed to outsiders. 409 `revoking` while it is being disconnected."""
    with transaction.atomic():
        conn = Connection.objects.select_for_update(of=("self",)).select_related("app", "agent").get(pk=conn.pk)
        _not_revoking(conn)
        ts = ConnectionTeamShare.objects.select_related("team").filter(connection=conn, team_id=team).first()
        if ts is None or team not in workspaces.user_workspace_slugs(user):
            raise WireError(404, "not_found", "Not Found")
        grants = list(ConnectionGrant.objects.select_related("agent__workspace")
                      .filter(connection=conn, via_team_id=team).exclude(agent_id=conn.agent_id))
        agents = [g.agent for g in grants]
        ConnectionGrant.objects.filter(pk__in=[g.pk for g in grants]).delete()
        ts.delete()
        _remember_removed(conn, agents, by=user)
    subject = services.Subject.of(conn)
    for agent in agents:
        services.record_grant_revoked(subject, agent, by=user, during="removed")
    services.record_team_share(subject, ts.team, "team_unshared", by=user)
    rcpt.prune(conn)
    return ts.team


def removed_agent_pks(conn: Connection) -> set[int]:
    """The agents taken off `conn` with no passkey and not lent it again since (`ConnectionGrantRemoval`)."""
    return set(conn.grant_removals.values_list("agent_id", flat=True))
