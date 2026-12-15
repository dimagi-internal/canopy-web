""""Connect Google mailbox", finished on one of the agent's runners — canopy-web never
sees the Google token (docs/architecture/vault.md § Connect Google mailbox).

The sign-in is an `AgentGoogleMint`, relayed between a person's browser and a runner
that may hold the agent (`services.runner_may_hold_agent`):

1. A person starts it; canopy-web picks an online runner that runs the agent, can read
   its vault, and says it can finish a Google sign-in (`capabilities.google_mint`).
   None online → refused plainly; there is no server fallback.
2. The runner (polling `mint/claim`) makes a PKCE verifier, keeps it, and posts only
   the challenge. canopy-web builds the consent link around it (its client id, the
   scopes the agent needs, the one callback, signed state naming the mint).
3. Google returns to canopy-web's callback with a single-use code. canopy-web holds it
   only until the runner takes it — and without the verifier it cannot redeem it.
4. The runner exchanges code + verifier + the OAuth client's secret (from the agent's
   vault) at Google, checks the account, builds the gog token, encrypts it for the agent
   (`zk1` under the vault key, else `zks1` to its readers) and posts ciphertext only.

The runner side is `canopy vault google-mint` (dimagi-internal/canopy) driven by
`runner/ec2/cloud_runner.py::_drain_google_mint`.

A PERSON can run the same sign-in for their OWN Google account (`start_delegated`): the
token is then a credential they delegated to the agent (`credentials/accounts.py`), named
`google-delegated-<account>`, sealed (`zks1`) only to the machines that may hold a
credential of theirs and to their own vault key — never under the vault key — and it
reaches a turn only through a runner resolve's `delegated` field. The person must be one
of the agent's admins: `accounts.serves` hands a delegated entry out only while they are.
The account may also be that of an AGENT they own (`lending_agent`): the entry then says which
agent lent it, and stops when that agent's owner changes. That is how an agent with no Google
account of its own works in Google.
"""
from __future__ import annotations

import datetime as dt
import re
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.harness import runner_sync
from apps.harness.models import Runner

from .. import services
from ..models import Agent, AgentCredential, AgentGoogleMint
from . import google_oauth, zk, zk_seal

#: The credential slot the fleet already names in every agent's declaration: a minted
#: token lands where a hand-minted one does, so a box never has two sources of truth.
GOG_TOKEN_REF = "gog-token"
#: What a runner declares (`Runner.capabilities`) when it can finish a Google sign-in.
CAPABILITY = "google_mint"
#: An unfinished sign-in this old is dead: the signed state (and so the consent link)
#: is only good for `google_oauth.STATE_MAX_AGE`.
TTL_SECONDS = google_oauth.STATE_MAX_AGE
#: The outcomes a runner may report — the ones the settings page explains (`?google=`).
RUNNER_OUTCOMES = frozenset({"exchange-failed", "no-refresh-token", "no-email", "wrong-account",
                             "no-client", "zk-no-recipients", "bad-request", "interrupted"})
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_ACCOUNT = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
#: A delegated Google entry's name: one per Google account, so a person can delegate
#: their Gmail and another person theirs, and a turn asks for it by the account.
DELEGATED_PREFIX = "google-delegated-"


def delegated_entry_name(account: str) -> str:
    return f"{DELEGATED_PREFIX}{(account or '').strip().lower()}"


def expected_for(mint: AgentGoogleMint) -> str:
    """The account this sign-in must come from: the one a person named for their own
    delegated account, else the agent's own rule."""
    if mint.delegated_by_id:
        return mint.expected_account
    return google_oauth.expected_account(mint.agent)


def _accounts():
    from . import accounts  # cycle: accounts -> services  # noqa: PLC0415

    return accounts


class MintRefused(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def no_runner_detail(agent) -> str:
    return (f"No runner that may hold {agent.slug} is online to finish the Google sign-in. "
            f"The sign-in finishes on one of {agent.slug}'s own runners, so that canopy never "
            "sees the token — start one (or wait for one to come back online), then try again.")


def eligible_runners(agent, person=None) -> list[Runner]:
    """Online runners that run `agent`, may hold it, have a key that reads its vault, and
    can finish a Google sign-in — those holding a copy of its vault key first. With
    `person` (their own account, delegated): only runners with a machine that may hold a
    credential of theirs (`accounts.delegated_devices`: a cloud box, or their own)."""
    holders = None
    if person is not None:
        holders = {k.runner_id for k in _accounts().delegated_devices(agent, person)}
    keys = [k for k in zk.eligible_device_keys(agent) if holders is None or k.runner_id in holders]
    waiting = zk.devices_waiting(agent, keys)
    keys.sort(key=lambda k: k.pk in waiting)
    out: list[Runner] = []
    for key in keys:
        runner = key.runner
        if runner in out or runner.live_status not in (Runner.ONLINE, Runner.DEGRADED):
            continue
        if not (runner.capabilities or {}).get(CAPABILITY):
            continue
        if services.runner_may_hold_agent(runner, agent):
            out.append(runner)
    return out


def _expire(mint: AgentGoogleMint | None) -> AgentGoogleMint | None:
    if mint is None or mint.status in AgentGoogleMint.FINISHED:
        return mint
    if (timezone.now() - mint.updated_at).total_seconds() <= TTL_SECONDS:
        return mint
    return _fail(mint, "expired", "This sign-in expired before it finished — start another one.")


def _fail(mint: AgentGoogleMint, outcome: str, detail: str, *, account: str = "") -> AgentGoogleMint:
    mint.status, mint.outcome, mint.detail, mint.code = AgentGoogleMint.FAILED, outcome, detail[:900], ""
    if account:
        mint.account = account[:254]
    mint.save(update_fields=["status", "outcome", "detail", "code", "account", "updated_at"])
    return mint


def start(agent, *, user, login_hint: str = "") -> AgentGoogleMint:
    """A new sign-in for `agent`, handed to an eligible runner; supersedes any unfinished one."""
    client_id = google_oauth.google_client_id()
    if not client_id:
        raise MintRefused(503, "no_google_client", "this deployment has no Google OAuth client configured")
    runners = eligible_runners(agent)
    if not runners:
        raise MintRefused(409, "no_mint_runner", no_runner_detail(agent))
    with transaction.atomic():
        for old in AgentGoogleMint.objects.select_for_update().filter(
                agent=agent, delegated_by__isnull=True).exclude(status__in=AgentGoogleMint.FINISHED):
            _fail(old, "superseded", "superseded by a newer sign-in")
        mint = AgentGoogleMint.objects.create(agent=agent, runner=runners[0], requested_by=user,
                                              login_hint=login_hint[:254])
        _owed(mint)
        return mint


#: The longest a session may last: Google's access tokens live an hour, and there is no
#: refresh token to extend one.
MAX_SESSION_MINUTES = 60


def lending_agent(agent, user, account: str) -> Agent | None:
    """The agent whose own Google account `account` is, lent by `user`; None when no agent signs in to
    Google with it, so it is a person's. Only that agent's owner lends it (`accounts.serves` stops it
    when the owner changes), and an agent does not borrow its own account."""
    same = [a for a in Agent.objects.filter(Q(google_account__iexact=account) | Q(google_account="", email__iexact=account))
            if a.google_identity() == account]
    if not same:
        return None
    if agent is not None and agent in same:
        raise MintRefused(422, "own_account", (
            f"{account} is {agent.slug}'s own Google account: connect it in {agent.slug}'s settings instead"))
    if any(a.owner_id != user.pk for a in same):  # every one: naming the account on an agent of yours makes it no more yours
        raise MintRefused(403, "not_the_lenders_owner", (
            f"{account} is another agent's Google account, and only that agent's owner can lend it"))
    return same[0]


def start_delegated(agent, *, user, account: str, services=None, session_minutes: int = 0) -> AgentGoogleMint:
    """A new sign-in for `user`'s OWN Google `account`, or that of an agent they own
    (`lending_agent`), to delegate to `agent`; supersedes
    their unfinished one for it. Refused unless they are one of the agent's admins — a
    delegated entry is in force only while its person is (`accounts.serves`) — and unless
    a runner with a machine that may hold a credential of theirs is online."""
    account = (account or "").strip().lower()
    if not _ACCOUNT.match(account) or len(account) > 200:
        raise MintRefused(422, "bad_account", "name the Google account you will sign in with (you@gmail.com)")
    try:
        services = google_oauth.delegated_services(services)
    except ValueError as exc:
        raise MintRefused(422, "bad_services", str(exc)) from exc
    if not 0 <= int(session_minutes or 0) <= MAX_SESSION_MINUTES:
        raise MintRefused(422, "bad_session", f"a session lasts 1 to {MAX_SESSION_MINUTES} minutes")
    if not agent.is_admin(user):
        raise MintRefused(403, "not_an_admin", (
            f"only {agent.slug}'s owner or one of its admins can delegate an account of their own to it: "
            f"a delegated credential is used only while its person is an admin. Ask {agent.slug}'s owner "
            "to make you an admin of it."))
    lender = lending_agent(agent, user, account)
    name = delegated_entry_name(account)
    clash = agent.credentials.filter(name=name).first()
    if clash is not None and (clash.account != "delegated" or clash.delegated_by_id != user.pk):
        raise MintRefused(409, "entry_taken", (
            f"{agent.slug} already holds {name} from someone else — only they can replace or withdraw it"))
    if not google_oauth.google_client_id():
        raise MintRefused(503, "no_google_client", "this deployment has no Google OAuth client configured")
    runners = eligible_runners(agent, user)
    if not runners:
        raise MintRefused(409, "no_mint_runner", (
            f"No runner that may hold a credential of yours for {agent.slug} is online to finish the "
            f"sign-in. Your account can be opened only by a cloud runner that runs {agent.slug}, or a "
            "runner of your own — never another person's laptop. Start one (or wait for one to come "
            "back online), then try again."))
    with transaction.atomic():
        for old in AgentGoogleMint.objects.select_for_update().filter(
                agent=agent, delegated_by=user, for_team__isnull=True).exclude(status__in=AgentGoogleMint.FINISHED):
            _fail(old, "superseded", "superseded by a newer sign-in")
        mint = AgentGoogleMint.objects.create(agent=agent, runner=runners[0], requested_by=user,
                                              delegated_by=user, delegated_by_agent=lender, expected_account=account,
                                              services=services, login_hint=account,
                                              session_minutes=int(session_minutes or 0))
        _owed(mint)
        return mint


def _team():
    from . import team_lending  # cycle: team_lending -> accounts -> services  # noqa: PLC0415

    return team_lending


def start_team(team, *, user, account: str, services=None) -> AgentGoogleMint:
    """A sign-in for `user`'s own Google `account`, or that of an agent they own, LENT TO A TEAM:
    stored once (`models.TeamCredential`) and used by every agent in the team, those that join
    later included, until withdrawn (`team_lending`). For an owner or admin of the team. The
    sign-in itself finishes on a runner of one of the team's agents, exactly as a delegation to
    that agent would, and the runner seals the token to the machines of every agent in the team."""
    team_lending = _team()
    account = (account or "").strip().lower()
    if not _ACCOUNT.match(account) or len(account) > 200:
        raise MintRefused(422, "bad_account", "name the Google account you will sign in with (you@gmail.com)")
    try:
        services = google_oauth.delegated_services(services)
    except ValueError as exc:
        raise MintRefused(422, "bad_services", str(exc)) from exc
    if not team_lending.is_team(team):
        raise MintRefused(422, "not_a_team", "only a team can be lent an account; lend it to an agent instead")
    if not team_lending.may_lend(team, user):
        raise MintRefused(403, "not_a_team_admin", (
            "only an owner or admin of the team can lend it an account: every agent in it can then use it"))
    agents = team_lending.team_agents(team)
    if not agents:
        raise MintRefused(409, "no_agents", "the team has no agents yet: add one, then lend it the account")
    own = [a for a in agents if a.google_identity() == account]
    if own:
        raise MintRefused(422, "own_account", f"{account} is {own[0].slug}'s own Google account, in this team already")
    lender = lending_agent(None, user, account)
    name = delegated_entry_name(account)
    clash = team_lending.entries(team).filter(name=name).first()
    if clash is not None and clash.delegated_by_id != user.pk:
        raise MintRefused(409, "entry_taken", (
            f"{account} is already lent to this team by someone else; only they or a team admin can withdraw it"))
    if not google_oauth.google_client_id():
        raise MintRefused(503, "no_google_client", "this deployment has no Google OAuth client configured")
    carrier = runner = None
    for agent in agents:
        runners = eligible_runners(agent, user)
        if runners:
            carrier, runner = agent, runners[0]
            break
    if carrier is None:
        raise MintRefused(409, "no_mint_runner", (
            "No runner that may hold a credential of yours for this team's agents is online to finish the "
            "sign-in: a cloud runner that runs one of them, or a runner of your own. Start one (or wait for "
            "one to come back online), then try again."))
    with transaction.atomic():
        for old in AgentGoogleMint.objects.select_for_update().filter(for_team=team, delegated_by=user).exclude(
                status__in=AgentGoogleMint.FINISHED):
            _fail(old, "superseded", "superseded by a newer sign-in")
        mint = AgentGoogleMint.objects.create(agent=carrier, runner=runner, requested_by=user, for_team=team,
                                              delegated_by=user, delegated_by_agent=lender, expected_account=account,
                                              services=services, login_hint=account)
        _owed(mint)
        return mint


def get_team(team, mint_id, *, delegated_by) -> AgentGoogleMint | None:
    """A team sign-in by id, only the caller's own."""
    return _expire(AgentGoogleMint.objects.filter(for_team=team, pk=mint_id, delegated_by=delegated_by)
                   .select_related("runner").first())


def get(agent, mint_id, *, delegated_by=None) -> AgentGoogleMint | None:
    """The sign-in by id — with `delegated_by`, only that person's own delegated one."""
    rows = AgentGoogleMint.objects.filter(agent=agent, pk=mint_id, for_team__isnull=True)
    rows = rows.filter(delegated_by=delegated_by) if delegated_by is not None else rows.filter(
        delegated_by__isnull=True)
    return _expire(rows.select_related("runner").first())


# ---- the runner's side ------------------------------------------------------------

def claim(runner) -> tuple[AgentGoogleMint | None, str]:
    """The sign-in this runner owes work on — asked for a challenge, or handed a code —
    and the code, CONSUMED: it is spent on first use, and one left in a row is a
    credential nobody accounts for."""
    mint = _expire(AgentGoogleMint.objects.filter(runner=runner).exclude(
        status__in=AgentGoogleMint.FINISHED).select_related("agent", "delegated_by").order_by(
        "-created_at").first())
    if mint is None or mint.status not in (AgentGoogleMint.REQUESTED, AgentGoogleMint.COMPLETING):
        return None, ""
    # A taken code is the runner's to finish: it is not handed out twice.
    if mint.status == AgentGoogleMint.COMPLETING and not mint.code:
        return None, ""
    if not services.runner_may_hold_agent(runner, mint.agent):
        _fail(mint, "no-runner", f"{runner.name} may no longer hold {mint.agent.slug}")
        return None, ""
    if mint.delegated_by_id and runner.pk not in {
            k.runner_id for k in _accounts().delegated_devices(mint.agent, mint.delegated_by)}:
        _fail(mint, "no-runner", f"{runner.name} may no longer hold a credential of {mint.delegated_by.email}")
        return None, ""
    code = ""
    if mint.status == AgentGoogleMint.COMPLETING:
        # Taken in ONE statement: two polls of the same runner racing each read the row's code
        # before either cleared it, and the code was handed out twice. Only the poll whose
        # update changed the row gets it.
        taken = (AgentGoogleMint.objects.filter(pk=mint.pk, status=AgentGoogleMint.COMPLETING)
                 .exclude(code="").update(code="", updated_at=timezone.now()))
        if not taken:
            return None, ""
        code, mint.code = mint.code, ""
    return mint, code


def work(mint: AgentGoogleMint, code: str) -> dict:
    """What the runner needs for the step it owes: a challenge needs nothing; the
    exchange needs the code, the client, the account to insist on, and who to encrypt for."""
    agent = mint.agent
    out = {"id": str(mint.id), "agent": agent.slug, "status": mint.status}
    if mint.status == AgentGoogleMint.COMPLETING:
        client_id = google_oauth.google_client_id()
        out.update(code=code, redirect_uri=google_oauth.callback_url(), client_id=client_id,
                   client=google_oauth.MINTING_CLIENT,
                   expected_account=expected_for(mint),
                   agent_id=str(agent.pk), kv=agent.zk_kv,
                   recipients=[{"kind": kind, "target": target, "public_jwk": jwk}
                               for kind, target, jwk in zk_seal.recipients_for(agent)])
        if mint.delegated_by_id:
            # A person's own account: sealed to the machines that may hold a credential
            # of theirs and to their own vault key — never under the vault key, so the
            # box must not use one it holds (`delegated`), and under its own name.
            readers = (_team().recipients(mint.for_team, mint.delegated_by) if mint.for_team_id
                       else _accounts().recipients(agent, mint.delegated_by))
            out.update(delegated=True, name=delegated_entry_name(mint.expected_account), kv=agent.zk_kv,
                       recipients=[{"kind": kind, "target": target, "public_jwk": jwk}
                                   for kind, target, jwk in readers])
            if mint.for_team_id:
                # Lent to the team: bound to it, so every agent in it opens the one copy.
                out.update(binding_id=_team().binding_id(mint.for_team_id))
            if mint.session_minutes:
                # An access token only, sealed with its end: no refresh token is kept.
                out.update(session=True, session_minutes=mint.session_minutes)
    return out


def _runner_mint(runner, mint_id, status: str) -> AgentGoogleMint:
    mint = _expire(AgentGoogleMint.objects.filter(pk=mint_id, runner=runner).select_related("agent").first())
    if mint is None or mint.status != status:
        raise MintRefused(409, "not_waiting", "this runner owes no such step on that sign-in")
    return mint


def record_challenge(runner, mint_id, challenge: str) -> AgentGoogleMint:
    """The runner made (and kept) its verifier: build the consent link around its challenge."""
    mint = _runner_mint(runner, mint_id, AgentGoogleMint.REQUESTED)
    if not _CHALLENGE.match(challenge or ""):
        raise MintRefused(422, "bad_challenge", "code_challenge must be base64url (S256), 43-128 characters")
    agent = mint.agent
    client_id = google_oauth.google_client_id()
    state = google_oauth.sign_state(agent_slug=agent.slug, user_pk=mint.requested_by_id, mint=str(mint.id))
    hint = mint.login_hint or google_oauth.expected_account(agent) or f"{agent.slug}@dimagi-ai.com"
    scopes = (google_oauth.delegated_scopes(mint.services) if mint.delegated_by_id
              else google_oauth.scopes_for(agent))
    mint.code_challenge = challenge
    mint.authorize_url = google_oauth.authorize_url(client_id=client_id, state=state, login_hint=hint,
                                                    scopes=scopes, code_challenge=challenge,
                                                    session=bool(mint.delegated_by_id and mint.session_minutes))
    mint.status = AgentGoogleMint.AWAITING
    mint.save(update_fields=["code_challenge", "authorize_url", "status", "updated_at"])
    return mint


def runner_failed(runner, mint_id, *, outcome: str, detail: str, account: str = "") -> AgentGoogleMint:
    """The runner could not do its step (no challenge, or the exchange refused)."""
    mint = AgentGoogleMint.objects.filter(pk=mint_id, runner=runner).first()
    if mint is None or mint.status in AgentGoogleMint.FINISHED:
        raise MintRefused(409, "not_waiting", "no unfinished sign-in by that id on this runner")
    return _fail(mint, outcome if outcome in RUNNER_OUTCOMES else "exchange-failed",
                 detail or "the runner could not finish the sign-in", account=account)


def finish(runner, mint_id, *, kv: int, value_zk: str, account: str, name: str = "") -> AgentGoogleMint:
    """Store the token the runner encrypted for the agent — ciphertext only, checked to
    be for this agent's readers — once the account it names is the one the agent needs."""
    mint = _runner_mint(runner, mint_id, AgentGoogleMint.COMPLETING)
    if mint.delegated_by_id:
        return _finish_delegated(runner, mint, value_zk=value_zk, account=account, name=name)
    agent = mint.agent
    if not services.runner_may_hold_agent(runner, agent):
        return _fail(mint, "no-runner", f"{runner.name} may no longer hold {agent.slug}")
    expected = google_oauth.expected_account(agent)
    account = (account or "").strip()
    if not account:
        return _fail(mint, "no-email", "the runner did not say which Google account consented")
    if expected and account.lower() != expected:
        return _fail(mint, "wrong-account", f"Google signed in as {account}, not {expected}", account=account)
    if not (zk_seal.is_sealed(value_zk) or value_zk.startswith("zk1:")):
        raise MintRefused(422, "not_ciphertext", "value_zk must be zk1 or zks1 ciphertext — never a token")
    allowed = {(kind, target) for kind, target, _ in zk_seal.recipients_for(agent)}
    if zk_seal.sealed_targets(value_zk) - allowed:
        raise MintRefused(422, "foreign_reader", "the token is sealed to a reader that may not read this agent")
    from .accounts import refuse_delegated_names  # cycle: accounts -> services  # noqa: PLC0415

    try:
        refuse_delegated_names(agent, [GOG_TOKEN_REF])
        with transaction.atomic():
            locked = zk._locked(agent)
            zk.set_values(locked, kv=kv, values=[SimpleNamespace(name=GOG_TOKEN_REF, value_zk=value_zk)],
                          user=mint.requested_by)
    except zk.ZkError as exc:
        outcome = "zk-no-recipients" if exc.code in ("zk_no_recipients", "zk_no_vault_key") else "store-failed"
        return _fail(mint, outcome, f"the token could not be stored: {exc}", account=account)
    mint.status, mint.outcome, mint.account, mint.detail = AgentGoogleMint.DONE, "ok", account[:254], ""
    mint.save(update_fields=["status", "outcome", "account", "detail", "updated_at"])
    return mint


# ---- the browser's return trip -----------------------------------------------------

def receive_code(mint: AgentGoogleMint, *, code: str, error: str) -> AgentGoogleMint:
    """Google sent the person back: hold the code for the runner, or record the refusal."""
    mint = _expire(mint)
    if mint.status != AgentGoogleMint.AWAITING:
        return mint
    if error or not code:
        return _fail(mint, "denied", "the sign-in was cancelled on Google's side")
    mint.code, mint.status = code.strip(), AgentGoogleMint.COMPLETING
    with transaction.atomic():
        mint.save(update_fields=["code", "status", "updated_at"])
        _owed(mint)
    return mint


def _owed(mint: AgentGoogleMint) -> None:
    """Its runner owes work on it now (`claim`): move the box's sync version, ring it."""
    runner_sync.bump(mint.runner_id)
    runner_sync.ring_mint(mint.runner_id)


def _finish_delegated(runner, mint: AgentGoogleMint, *, value_zk: str, account: str, name: str) -> AgentGoogleMint:
    """Store a person's own Google token as a credential they delegated to the agent: only
    a `zks1` value sealed to the machines that may hold a credential of theirs (and their
    own vault key), under the name it was sealed with, from the account they named."""
    if mint.for_team_id:
        return _finish_team(runner, mint, value_zk=value_zk, account=account, name=name)
    accounts = _accounts()
    agent, person = mint.agent, mint.delegated_by
    if not services.runner_may_hold_agent(runner, agent):
        return _fail(mint, "no-runner", f"{runner.name} may no longer hold {agent.slug}")
    if not agent.is_admin(person):
        return _fail(mint, "not-admin", f"{person.email} is no longer an admin of {agent.slug}")
    lender = mint.delegated_by_agent
    try:
        now = lending_agent(agent, person, mint.expected_account)
    except MintRefused as exc:
        return _fail(mint, "not-the-lenders-owner", str(exc))
    if lender != now:
        return _fail(mint, "not-the-lenders-owner", f"whose Google account {mint.expected_account} is changed "
                     "during the sign-in; start again")
    account = (account or "").strip()
    if not account:
        return _fail(mint, "no-email", "the runner did not say which Google account consented")
    if account.lower() != mint.expected_account:
        return _fail(mint, "wrong-account", f"Google signed in as {account}, not {mint.expected_account}",
                     account=account)
    entry_name = delegated_entry_name(mint.expected_account)
    if (name or "").strip() != entry_name:
        # An older canopy CLI seals every Google token as the agent's own `gog-token`
        # (under its name, maybe under the vault key): stored here, no machine could open it.
        return _fail(mint, "outdated-runner", (
            f"{runner.name}'s canopy CLI cannot seal a delegated Google account yet — it updates "
            "itself; try again later"), account=account)
    if not zk_seal.is_sealed(value_zk):
        raise MintRefused(422, "not_sealed", "a delegated credential is sealed (zks1) to the machines that "
                          "may hold it — never a token, never under the vault key")
    try:
        zk_seal.check_sealed_value(value_zk, entry_name)
    except Exception as exc:  # noqa: BLE001 — the shape error names what is wrong
        raise MintRefused(422, "not_ciphertext", str(exc)) from exc
    devices = accounts.delegated_devices(agent, person)
    targets = zk_seal.sealed_targets(value_zk)
    if targets - accounts.allowed_targets(devices, person.pk):
        raise MintRefused(422, "foreign_reader", "the token is sealed to a reader that may not hold a "
                          f"credential of {person.email}'s for {agent.slug}")
    try:
        accounts.check_write(agent, entry_name, value_zk, devices, person)
    except zk.ZkError as exc:
        raise MintRefused(exc.status, exc.code, str(exc)) from exc
    if not any(kind == "device" for kind, _ in targets):
        return _fail(mint, "zk-no-recipients", f"no machine that runs {agent.slug} could open it", account=account)
    services_ = list(mint.services or google_oauth.DEFAULT_DELEGATED_SERVICES)
    identity = {"email": mint.expected_account}
    purpose = f"{agent.slug} uses {mint.expected_account}'s {', '.join(services_)}"
    if mint.session_minutes:
        # Lent for a session: it ends here (served no longer, then deleted) and at Google
        # (an access token with no refresh token), whichever the person does not end first.
        until = timezone.now() + dt.timedelta(minutes=mint.session_minutes)
        identity["session_until"] = until.isoformat()
        purpose += f" until {until:%H:%M} UTC (a session)"
    with transaction.atomic():
        agent = zk._locked(agent)
        clash = AgentCredential.objects.filter(agent=agent, name=entry_name).first()
        if clash is not None and (clash.account != "delegated" or clash.delegated_by_id != person.pk):
            return _fail(mint, "taken", f"{agent.slug} already holds {entry_name} from someone else",
                         account=account)
        AgentCredential.objects.update_or_create(
            agent=agent, name=entry_name,
            defaults={
                "value_zk": value_zk, "kv": agent.zk_kv, "updated_by": person,
                "account": "delegated", "delegated_by": person, "delegated_by_agent": lender,
                "provider": "google", "identity": identity,
                "purpose": purpose[:200],
                "scopes": list(google_oauth.delegated_scopes(services_)),
                "provider_expires_at": None, "checks": [], "checked_at": None, "checked_by": "",
            })
    mint.status, mint.outcome, mint.account, mint.detail = AgentGoogleMint.DONE, "ok", account[:254], ""
    mint.save(update_fields=["status", "outcome", "account", "detail", "updated_at"])
    return mint


def _finish_team(runner, mint: AgentGoogleMint, *, value_zk: str, account: str, name: str) -> AgentGoogleMint:
    """Store a Google token lent to a team (`start_team`): sealed only to the machines that may
    hold a credential of the lender's for an agent of the team, and to their own vault key,
    bound to the team. Checked as `_finish_delegated` checks one lent to an agent."""
    team_lending = _team()
    team, person = mint.for_team, mint.delegated_by
    if not team_lending.may_lend(team, person):
        return _fail(mint, "not-admin", f"{person.email} is no longer an owner or admin of the team")
    try:
        now = lending_agent(None, person, mint.expected_account)
    except MintRefused as exc:
        return _fail(mint, "not-the-lenders-owner", str(exc))
    if mint.delegated_by_agent != now:
        return _fail(mint, "not-the-lenders-owner", f"whose Google account {mint.expected_account} is changed "
                     "during the sign-in; start again")
    account = (account or "").strip()
    if not account:
        return _fail(mint, "no-email", "the runner did not say which Google account consented")
    if account.lower() != mint.expected_account:
        return _fail(mint, "wrong-account", f"Google signed in as {account}, not {mint.expected_account}",
                     account=account)
    entry_name = delegated_entry_name(mint.expected_account)
    if (name or "").strip() != entry_name:
        return _fail(mint, "outdated-runner", (
            f"{runner.name}'s canopy CLI cannot seal a delegated Google account yet — it updates "
            "itself; try again later"), account=account)
    if not zk_seal.is_sealed(value_zk):
        raise MintRefused(422, "not_sealed", "a lent credential is sealed (zks1) to the machines that "
                          "may hold it — never a token, never under a vault key")
    devices = team_lending.devices(team, person)
    if runner.pk not in {k.runner_id for k in devices}:
        return _fail(mint, "no-runner", f"{runner.name} may no longer hold a credential of {person.email}'s")
    targets = zk_seal.sealed_targets(value_zk)
    if targets - _accounts().allowed_targets(devices, person.pk):
        raise MintRefused(422, "foreign_reader", "the token is sealed to a reader that may not hold a "
                          f"credential of {person.email}'s for this team")
    try:
        team_lending.check_write(team, entry_name, value_zk, devices, person)
    except zk.ZkError as exc:
        raise MintRefused(exc.status, exc.code, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — the shape error names what is wrong
        raise MintRefused(422, "not_ciphertext", str(exc)) from exc
    if not any(kind == "device" for kind, _ in targets):
        return _fail(mint, "zk-no-recipients", "no machine that runs the team's agents could open it",
                     account=account)
    services_ = list(mint.services or google_oauth.DEFAULT_DELEGATED_SERVICES)
    with transaction.atomic():
        clash = team_lending.entries(team).select_for_update(of=("self",)).filter(name=entry_name).first()
        if clash is not None and clash.delegated_by_id != person.pk:
            return _fail(mint, "taken", f"{entry_name} is already lent to the team by someone else", account=account)
        team_lending.TeamCredential.objects.update_or_create(
            team=team, name=entry_name,
            defaults={
                "value_zk": value_zk, "kv": None, "updated_by": person,
                "account": "delegated", "delegated_by": person, "delegated_by_agent": mint.delegated_by_agent,
                "provider": "google", "identity": {"email": mint.expected_account, "services": services_},
                "purpose": f"the team's agents use {mint.expected_account}'s {', '.join(services_)}"[:200],
                "scopes": list(google_oauth.delegated_scopes(services_)),
                "provider_expires_at": None, "checks": [], "checked_at": None, "checked_by": "",
            })
    mint.status, mint.outcome, mint.account, mint.detail = AgentGoogleMint.DONE, "ok", account[:254], ""
    mint.save(update_fields=["status", "outcome", "account", "detail", "updated_at"])
    return mint
