"""Test people, the agent half: who may make one, its token, and the vault it is sealed into.

A test person is a login made for testing a workspace as one of its people would use it (an
app member of one app, say), made in one call with no human and no Google step. The account,
its membership and its marker are `apps/workspaces/test_people.py`; this module adds:

* **Who may.** Whoever holds `members.manage` in the workspace themselves: a workspace admin
  or owner, or an agent whose own login one of them made a workspace admin (an agent acting for
  them). Never on another's authority, and never with a credential that may not mint one
  (`tokens.middleware.minting_refusal`: a caller, act-as or OAuth token), which the route asks.
* **Its token, never shown.** A PAT for the new login is minted and sealed straight into the
  REQUESTING agent's vault under the name the caller gives (`set_agent_credentials`,
  add-only: it never replaces a value already there). An agent's login seals only into its
  own vault; a person names an agent they administer in the same organisation. The raw value
  never leaves `create`. The token lapses with the test person.
* **Delete** revokes its tokens, takes the vault entry out, and removes the account
  (`workspaces.test_people.remove`). Expiry does the same, from a tick.
"""
from __future__ import annotations

import hashlib
import re

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.tokens.models import PersonalToken
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces import test_people as wtp
from apps.workspaces.models import TestPerson, Workspace

from .credentials import zk_seal
from .credentials.zk import ZkError
from .models import Agent, AgentCredential
from .services import set_agent_credentials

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


def create(*, workspace: Workspace, caller, email: str, role: str, scope, vault_name: str, agent_slug: str = "",
           expires_in_days: int | None = None) -> TestPerson:
    """Make the test person and seal its token into the requesting agent's vault. All or nothing."""
    by, own = accountable(caller, workspace)
    agent = vault_agent(caller, own, agent_slug, workspace)
    vault_name = (vault_name or "").strip()
    if not VAULT_NAME.match(vault_name):
        raise Refused("vault_name must look like an environment variable: A-Z, 0-9 and _, starting with a letter")
    if AgentCredential.objects.filter(agent=agent, name=vault_name).exists():
        raise Refused(f"{agent.slug}'s vault already holds {vault_name}: a test person's token never replaces "
                      "a value; pick another name or delete the old test person", 409)
    if not zk_seal.recipients_for(agent):
        raise Refused(f"nobody can open {agent.slug}'s vault yet, so its token would have nowhere to go", 409)
    stored_role, vouched = wtp.check_role(workspace, role, scope, by)
    address = wtp.check_address(workspace, email)
    if Agent.objects.filter(email__iexact=address).exists():
        # An agent's mailbox: a login there would read as that agent's own (harness.initiator).
        raise Refused(f"{address} is an agent's mailbox address, so it cannot be a test person's", 409)
    try:
        with transaction.atomic():
            tp = wtp.create(workspace=workspace, email=address, role=stored_role, scope=vouched, by=by,
                            days=expires_in_days, agent_slug=agent.slug, vault_name=vault_name)
            raw, _token = PersonalToken.create_for_user(
                user=tp.user, label=f"test person for {agent.slug}", ttl=tp.expires_at - timezone.now())
            set_agent_credentials(agent, {vault_name: raw}, user=caller, add_only=True)
            del raw
            tp.vault_value_sha = _sha(AgentCredential.objects.get(agent=agent, name=vault_name).value_zk)
            tp.save(update_fields=["vault_value_sha"])
    except (IntegrityError, ValueError, ZkError) as exc:  # a race on the address or the name; no vault reader
        raise Refused(f"could not make the test person: {exc}", 409) from exc
    return tp


def _sha(value: str) -> str:
    return hashlib.sha256((value or "").encode()).hexdigest()


def _revoke_tokens(user) -> None:
    PersonalToken.objects.filter(user=user, revoked_at__isnull=True).update(revoked_at=timezone.now())


def renew(tp: TestPerson, days: int | None = None) -> TestPerson:
    """Push the expiry out, and its tokens' with it."""
    tp = wtp.renew(tp, days)
    PersonalToken.objects.filter(user=tp.user, revoked_at__isnull=True).update(expires_at=tp.expires_at)
    return tp


def remove(tp: TestPerson, *, by=None) -> None:
    """Revoke its tokens, take its token out of the agent's vault, and remove the account."""
    with transaction.atomic():
        _revoke_tokens(tp.user)
        if tp.agent_slug and tp.vault_name and tp.vault_value_sha:
            # Only while it is still this test person's token: a value written there since stays.
            for cred in AgentCredential.objects.filter(agent__slug=tp.agent_slug, name=tp.vault_name):
                if _sha(cred.value_zk) == tp.vault_value_sha:
                    cred.delete()
        wtp.remove(tp, by=by)


def sweep_expired() -> int:
    """The tick: every lapsed test person removed. Returns how many."""
    n = 0
    for tp in wtp.expired():
        remove(tp)
        n += 1
    return n

