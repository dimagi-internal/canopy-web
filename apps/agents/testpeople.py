"""Test people, the agent half: who may make one, its token, and the vault it is sealed into.

A test person is a login made for testing a workspace as one of its people would use it (an
app member of one app, say), made in one call with no human and no Google step. The account,
its membership and its marker are `apps/workspaces/testpeople.py`; this module adds:

* **Who may.** Whoever holds `members.manage` in the workspace themselves: a workspace admin
  or owner, or an agent whose own login one of them made a workspace admin (an agent acting for
  them). Never on another's authority, and never with a credential that may not mint one
  (`tokens.middleware.minting_refusal`: a caller, act-as or OAuth token), which the route asks.
* **Its token, never shown, stored by the agent.** A PAT for the new login is minted and locked
  to the one machine that asked (a box that runs the agent, proved by its device key), in a
  short-lived `AgentVaultMint` (`credentials/agent_mints.py`); that machine stores it `zk1` under
  the agent's vault key, under the name the caller gives, add-only (`canopy test-person create`
  does both in one command). An agent's login stores only into its own vault; a person names an
  agent they administer in the same organisation. The raw value never leaves `create`. Not
  stored in time, the test person is removed. The token lapses with the test person.
* **Delete** revokes its tokens, takes the vault entry out, and removes the account
  (`workspaces.testpeople.remove`). Expiry does the same, from a tick.
* **Adopting an existing account** (`check_adoptable`, `adopt`). An agent acting for a workspace
  admin ASKS (`POST /api/workspaces/{slug}/test-people/adopt`), which files an approval
  (`apps/approvals/kinds/test_account_adopt.py`); a workspace OWNER who administers the agent
  approves it with a passkey touch made for that request, and only then is the account marked; the
  agent then asks for its token (`issue_token`, `canopy test-person token`), stored as on create.
  Never the account itself approving. Renewing is the agent's own act, as for a made test person.
  Delete and expiry RELEASE an adopted account (tokens and vault entry gone, the account and its
  memberships kept), never delete it.
"""
from __future__ import annotations

import hashlib
import re

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.tokens.models import PersonalToken
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces import testpeople as wtp
from apps.workspaces.models import TestPerson, Workspace

from .credentials import agent_mints
from .credentials.google_mint import delegated_entry_name
from .credentials.zk import ZkError
from .models import Agent, AgentCredential, AgentVaultMint, VaultEntryAccount

Refused = wtp.TestPersonRefusedError

#: A vault name a caller may give: an environment variable's shape.
VAULT_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,99}$")


def own_agent(user) -> Agent | None:
    """The agent `user` is the login of, or None for a person."""
    if not getattr(user, "pk", None):
        return None
    return Agent.objects.filter(user_id=user.pk).select_related("owner", "workspace").first()


def accountable(caller, workspace: Workspace) -> tuple[object, Agent | None]:
    """`(the caller, the caller's own agent or None)` when the caller itself holds
    `members.manage` here (an acting cap applies: `perms.can` reads it); else refused."""
    if not perms.can(caller, workspace, perms.MEMBERS_MANAGE):
        raise Refused("making a test person takes a workspace admin or owner, or an agent whose login is one", 403)
    return caller, own_agent(caller)


def vault_agent(caller, own: Agent | None, slug: str, workspace: Workspace) -> Agent:
    """The agent whose vault receives the token: the caller's own; a person names one they
    administer, in the same organisation as `workspace`."""
    if own is not None:
        if slug and slug != own.slug:
            raise Refused(f"an agent seals a test person's token only into its own vault ({own.slug})", 403)
        agent = own
    elif not slug:
        raise Refused("name the agent whose vault receives the test person's token (agent)")
    else:
        agent = Agent.objects.filter(slug=slug).select_related("workspace").first()
        if agent is None or not agent.is_admin(caller):
            raise Refused(f"no agent {slug!r} you administer", 404)
    slug = agent.slug
    roots = wsvc.tree_roots({agent.workspace_id, workspace.slug})
    if roots[agent.workspace_id] != roots[workspace.slug]:
        raise Refused(f"{slug} is in another organisation than {workspace.slug}", 403)
    return agent


def create(*, workspace: Workspace, caller, email: str, role: str, scope, vault_name: str, agent: Agent,
           device_key, expires_in_days: int | None = None) -> tuple[TestPerson, AgentVaultMint]:
    """Make the test person and lock its token to `device_key` (the machine that asked, which
    stores it in `agent`'s vault: `agent_mints`). `agent` is `vault_agent`'s answer. All or nothing."""
    by, _own = accountable(caller, workspace)
    vault_name = (vault_name or "").strip()
    if not VAULT_NAME.match(vault_name):
        raise Refused("vault_name must look like an environment variable: A-Z, 0-9 and _, starting with a letter")
    if AgentCredential.objects.filter(agent=agent, name=vault_name).exists():
        raise Refused(f"{agent.slug}'s vault already holds {vault_name}: a test person's token never replaces "
                      "a value; pick another name or delete the old test person", 409)
    stored_role, vouched = wtp.check_role(workspace, role, scope, by)
    address = wtp.check_address(workspace, email)
    if Agent.objects.filter(email__iexact=address).exists():
        # An agent's mailbox: a login there would read as that agent's own (harness.initiator).
        raise Refused(f"{address} is an agent's mailbox address, so it cannot be a test person's", 409)
    try:
        with transaction.atomic():
            tp = wtp.create(workspace=workspace, email=address, role=stored_role, scope=vouched, by=by,
                            days=expires_in_days, agent_slug=agent.slug, vault_name=vault_name)
            m = _mint(tp, agent=agent, caller=caller, device_key=device_key)
    except (IntegrityError, ValueError, ZkError) as exc:  # a race on the address
        raise Refused(f"could not make the test person: {exc}", 409) from exc
    return tp, m


def _mint(tp: TestPerson, *, agent: Agent, caller, device_key) -> AgentVaultMint:
    """A token for the test person, locked to `device_key` until the agent stores it."""
    label = _label(tp) if tp.adopted else f"test person for {agent.slug}"
    raw, token = PersonalToken.create_for_user(user=tp.user, label=label, ttl=tp.expires_at - timezone.now())
    try:
        return agent_mints.mint(agent, name=tp.vault_name, raw=raw, device_key=device_key, requested_by=caller,
                                purpose=AgentVaultMint.TEST_PERSON, token=token, test_person=tp)
    finally:
        del raw


def issue_token(tp: TestPerson, *, caller, device_key) -> AgentVaultMint:
    """A token for a test person whose agent's vault does not hold one: an ADOPTED account once its
    adoption was approved, or one whose first token was never stored. Asked by the agent's own
    login or an admin of it, from a machine that runs it; stored as on create."""
    agent = Agent.objects.filter(slug=tp.agent_slug).select_related("workspace").first()
    if agent is None or not (own_agent(caller) == agent or agent.is_admin(caller)):
        raise Refused("no test person here whose agent you are or administer", 404)
    if not tp.vault_name:
        raise Refused("this test person has no vault name to store a token under", 409)
    if tp.vault_value_sha or AgentCredential.objects.filter(agent=agent, name=tp.vault_name).exists():
        raise Refused(f"{agent.slug}'s vault already holds {tp.vault_name}; delete the test person (or "
                      "that value) first", 409)
    with transaction.atomic():
        return _mint(tp, agent=agent, caller=caller, device_key=device_key)


def check_adoptable(*, workspace: Workspace, user, vault_name: str, agent: Agent) -> str:
    """Everything adopting `user` for `agent` needs, short of the approval: the workspace rails
    (`workspaces.testpeople.check_adoptable`), never an agent's login, mailbox or owner, and a
    free, well-formed vault name in a vault someone can open. Returns the vault name."""
    wtp.check_adoptable(workspace, user)
    if Agent.objects.filter(user_id=user.pk).exists() or Agent.objects.filter(email__iexact=user.email).exists():
        raise Refused(f"{user.email} is an agent's login or mailbox: never a test account", 409)
    if Agent.objects.filter(owner_id=user.pk).exists():
        raise Refused(f"{user.email} owns an agent: never a test account", 403)
    vault_name = (vault_name or "").strip()
    if not VAULT_NAME.match(vault_name):
        raise Refused("vault_name must look like an environment variable: A-Z, 0-9 and _, starting with a letter")
    if AgentCredential.objects.filter(agent=agent, name=vault_name).exists():
        raise Refused(f"{agent.slug}'s vault already holds {vault_name}: a test account's token never replaces "
                      "a value; pick another name", 409)
    if not agent.zk_kv:
        raise Refused(f"{agent.slug} has no vault key yet, so its token would have nowhere to go", 409)
    return vault_name


def adopt(*, workspace: Workspace, user, approver, agent: Agent, vault_name: str,
          expires_in_days: int | None = None) -> TestPerson:
    """Mark `user` as `agent`'s test account, as the APPROVER (a workspace owner who administers the
    agent, `kinds/test_account_adopt.py`). No token yet: the agent asks for one from a machine that
    runs it (`issue_token`), which stores it under the vault key. All or nothing."""
    vault_name = check_adoptable(workspace=workspace, user=user, vault_name=vault_name, agent=agent)
    try:
        with transaction.atomic():
            tp = wtp.adopt(workspace=workspace, user=user, by=approver, days=expires_in_days,
                           agent_slug=agent.slug, vault_name=vault_name)
    except (IntegrityError, ValueError, ZkError) as exc:
        raise Refused(f"could not adopt the test account: {exc}", 409) from exc
    return tp


def _sha(value: str) -> str:
    return hashlib.sha256((value or "").encode()).hexdigest()


def _label(tp: TestPerson) -> str:
    return f"adopted test account for {tp.agent_slug}"


def _tokens(tp: TestPerson):
    """The test account's live tokens: all of a made one's; of an adopted one, only those adopting
    it minted (the account may hold others, which are not the test's to touch)."""
    qs = PersonalToken.objects.filter(user=tp.user, revoked_at__isnull=True)
    return qs.filter(label=_label(tp)) if tp.adopted else qs


def _revoke_tokens(tp: TestPerson) -> None:
    _tokens(tp).update(revoked_at=timezone.now())


def renew(tp: TestPerson, days: int | None = None) -> TestPerson:
    """Push the expiry out, and its tokens' with it."""
    tp = wtp.renew(tp, days)
    _tokens(tp).update(expires_at=tp.expires_at)
    return tp


def remove(tp: TestPerson, *, by=None) -> None:
    """Revoke its tokens, take its token out of the agent's vault, and remove the account — or,
    for an adopted one, release it (the account and its memberships stay)."""
    with transaction.atomic():
        _revoke_tokens(tp)
        agent_mints.close_for(tp)
        if tp.agent_slug and tp.vault_name and tp.vault_value_sha:
            # Only while it is still this test person's token: a value written there since stays.
            for cred in AgentCredential.objects.filter(agent__slug=tp.agent_slug, name=tp.vault_name):
                if _sha(cred.value_zk) == tp.vault_value_sha:
                    cred.delete()
        if tp.adopted:
            # The account's Google sign-in its agent was given for it (`google_mint.start_delegated`,
            # how it signs in as the account with Google): released with it, never left behind.
            AgentCredential.objects.filter(agent__slug=tp.agent_slug, account=VaultEntryAccount.DELEGATED,
                                           name=delegated_entry_name(tp.user.email)).delete()
            wtp.release(tp)
        else:
            wtp.remove(tp, by=by)


def sweep_expired() -> int:
    """The tick: every lapsed test person removed. Returns how many."""
    n = 0
    for tp in wtp.expired():
        remove(tp)
        n += 1
    return n

