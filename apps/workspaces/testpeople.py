"""Test people: logins made for testing a workspace as one of its people would use it.

The workspace half (the account, its membership, the marker every reader asks). Who may make
one, its token and the agent vault it is sealed into are `apps/agents/testpeople.py`.
See docs/architecture/access.md § Getting into a workspace.

The rails, each a refusal here (`TestPersonRefusedError`, with its HTTP status):

* the address is on one of the workspace's OWN verified canopy-hosted mail domains: it
  controls that DNS and so who holds addresses there (`login_gate.verified_domain_workspace`,
  the same proof sign-in trusts);
* the address is not a canopy user already, at any case, nor one with a pending invite or a
  proved sign-in: a test person is always a NEW account and never stands where a person might;
* the role is `app_member` (with a scope its app vouches for), `viewer` or `editor` — never
  admin, owner or superuser.

An ADOPTED test account is an existing account instead (`check_adoptable`, `adopt`): at an
address on the workspace's own verified domain, holding only test roles and only here, never
staff, an agent's login or mailbox, or an agent's owner. A workspace owner approves it with a
passkey (`apps/approvals/kinds/test_account_adopt.py`); lapsing or deleting it `release`s it.
"""
from __future__ import annotations

import datetime as dt

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone

from . import guests, login_gate, services
from .invites import pending_invites_for
from .models import TestPerson, Workspace, WorkspaceMembership, is_test_person

#: The roles a test person may hold. Never admin, owner or superuser: a test login stands in
#: for someone who USES the workspace, never for someone who runs it.
ROLES = (WorkspaceMembership.GUEST, WorkspaceMembership.VIEWER, WorkspaceMembership.EDITOR)
DEFAULT_DAYS = 30
MAX_DAYS = 90


class TestPersonRefusedError(Exception):
    def __init__(self, message: str, status: int = 422):
        self.status = status
        super().__init__(message)


def is_test(user) -> bool:
    """Is `user` a test person? The marker every reader that leaves them out asks."""
    return is_test_person(user)


def test_user_ids(user_ids) -> set[int]:
    """The test people among `user_ids`, in one query."""
    ids = [i for i in user_ids if i]
    return set(TestPerson.objects.filter(user_id__in=ids).values_list("user_id", flat=True)) if ids else set()


def test_addresses(emails) -> set[str]:
    """The lowercased addresses among `emails` that are made test people's: email to them is
    suppressed. An adopted test account's mail is delivered (it is routed to its agent, and an
    invite reaching it is part of what is tested)."""
    wanted = {str(e).strip().lower() for e in emails if e}
    if not wanted:
        return set()
    rows = TestPerson.objects.filter(user__email__in=wanted, adopted=False)
    return {e.lower() for e in rows.values_list("user__email", flat=True)}


def _days(days: int | None) -> int:
    days = DEFAULT_DAYS if days is None else int(days)
    if not 1 <= days <= MAX_DAYS:
        raise TestPersonRefusedError(f"expires_in_days must be between 1 and {MAX_DAYS}")
    return days


def check_address(workspace: Workspace, email: str) -> str:
    """The address, normalised, when it is on a verified canopy-hosted mail domain of
    `workspace` or a workspace above it and is not a canopy user yet; else refused."""
    email = (email or "").strip().lower()
    if email.count("@") != 1 or not email.split("@")[0]:
        raise TestPersonRefusedError("a test person needs an email address")
    owner = login_gate.verified_domain_workspace(email.split("@")[1])
    if owner is None or owner.slug != workspace.slug:
        raise TestPersonRefusedError(
            f"{email} is not on a verified canopy-hosted mail domain of {workspace.slug}: a test person's "
            "address must be at a domain this workspace itself runs its mail on (Settings → Mail)", 422)
    User = get_user_model()  # noqa: N806
    if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
        raise TestPersonRefusedError(
            f"{email} is already a canopy user: a test person is always a new account, never an existing one", 409)
    # An address someone has been invited at, or has proved, may be a person's: a test person
    # holding it could accept their invite or catch their first sign-in.
    if pending_invites_for(email) or EmailAddress.objects.filter(email__iexact=email).exists():
        raise TestPersonRefusedError(
            f"{email} has a pending invite or a sign-in on record: it may be a person's, so it cannot be a "
            "test person's", 409)
    return email


def _on_own_domain(workspace: Workspace, email: str) -> str:
    email = (email or "").strip().lower()
    if email.count("@") != 1 or not email.split("@")[0]:
        raise TestPersonRefusedError("a test account needs an email address")
    owner = login_gate.verified_domain_workspace(email.split("@")[1])
    if owner is None or owner.slug != workspace.slug:
        raise TestPersonRefusedError(
            f"{email} is not on a verified canopy-hosted mail domain of {workspace.slug}: a test account's "
            "address must be at a domain this workspace itself runs its mail on (Settings → Mail)", 422)
    return email


def check_adoptable(workspace: Workspace, user) -> None:
    """Refused unless `user` may be adopted as a test account of `workspace`: an active account at
    an address on the workspace's OWN verified domain (it controls who holds addresses there),
    that is a member of this workspace only and only in a test role (never admin or owner), never
    staff or superuser, and not already a test account. The agent-side rails (an agent's login,
    mailbox or owner) are `apps/agents/testpeople.py::check_adoptable`."""
    if user is None or not user.is_active:
        raise TestPersonRefusedError("there is no such active account", 404)
    _on_own_domain(workspace, user.email)
    if user.is_staff or user.is_superuser:
        raise TestPersonRefusedError(f"{user.email} is canopy staff: never a test account", 403)
    if TestPerson.objects.filter(user=user).exists():
        raise TestPersonRefusedError(f"{user.email} is already a test account", 409)
    # authz-exempt: the target's own rows, to refuse an account that stands anywhere else
    rows = list(WorkspaceMembership.objects.filter(user=user).values_list("workspace_id", "role"))
    if not rows or any(ws != workspace.slug for ws, _ in rows):
        raise TestPersonRefusedError(
            f"{user.email} must be a member of {workspace.slug} and of no other workspace to be adopted "
            "as its test account", 409)
    if any(role not in ROLES for _, role in rows):
        raise TestPersonRefusedError(
            f"{user.email} holds more than a test role here (app_member, viewer or editor): never adopted", 403)


def adopt(*, workspace: Workspace, user, by, days: int | None = None, agent_slug: str = "",
          vault_name: str = "") -> TestPerson:
    """Mark an existing account as a test account. The caller has checked `check_adoptable` and
    who may (an owner's approval, `apps/agents/testpeople.py::adopt`)."""
    return TestPerson.objects.create(
        user=user, workspace=workspace, created_by=by, agent_slug=agent_slug, vault_name=vault_name,
        adopted=True, expires_at=timezone.now() + dt.timedelta(days=_days(days)))


def release(tp: TestPerson) -> None:
    """End an adopted test account's adoption: the marker goes, the account and its memberships
    stay. The caller revokes its tokens and takes its vault entry out first."""
    tp.delete()


def check_role(workspace: Workspace, role: str, scope, by) -> tuple[str, dict | None]:
    """The stored role and the vouched-for scope, or refused: never admin, owner or superuser."""
    role = guests.stored_role((role or "").strip())
    if role not in ROLES:
        raise TestPersonRefusedError(
            f"a test person may be app_member, viewer or editor, not {role or 'nothing'}: "
            "never an admin or owner", 403 if role in WorkspaceMembership.ROLE_RANK else 422)
    if role != WorkspaceMembership.GUEST:
        if scope:
            raise TestPersonRefusedError("only an app_member test person carries a scope")
        return role, None
    try:
        return role, guests.validate_scope(workspace.slug, scope, by=by)
    except guests.ScopeError as exc:
        raise TestPersonRefusedError(str(exc), exc.status) from exc


def create(*, workspace: Workspace, email: str, role: str, scope: dict | None, by, days: int | None = None,
           agent_slug: str = "", vault_name: str = "") -> TestPerson:
    """The new account, its membership (no invite to accept) and its marker, in one transaction.
    The caller has checked who may (`apps/agents/testpeople.py`) and validated `role`/`scope`
    with `check_role` and the address with `check_address`."""
    User = get_user_model()  # noqa: N806
    with transaction.atomic():
        user = User.objects.create_user(username=email, email=email)
        user.set_unusable_password()
        user.save(update_fields=["password"])
        services._grant(workspace, user, role, invited_by=by, scope=scope)
        return TestPerson.objects.create(
            user=user, workspace=workspace, created_by=by, agent_slug=agent_slug, vault_name=vault_name,
            expires_at=timezone.now() + dt.timedelta(days=_days(days)))


def renew(tp: TestPerson, days: int | None = None) -> TestPerson:
    tp.expires_at = timezone.now() + dt.timedelta(days=_days(days))
    tp.save(update_fields=["expires_at"])
    return tp


def remove(tp: TestPerson, *, by=None) -> None:
    """Take the test person out of every workspace (each removal sweeps what it carried) and
    end the account: deleted, or, when something keeps it, made inactive (no token or session
    of an inactive user authenticates). The caller revokes its tokens first."""
    user = tp.user
    # authz-exempt: the target's own rows
    for slug in WorkspaceMembership.objects.filter(user=user).values_list("workspace_id", flat=True):
        try:
            services.remove_member(workspace=Workspace.objects.get(slug=slug), user_id=user.pk, by=by)
        except services.MemberError:
            pass
    user.is_active = False
    user.save(update_fields=["is_active"])
    try:
        user.delete()
    except ProtectedError:
        pass  # kept, inactive and still marked a test person


def expired():
    return (TestPerson.objects.filter(expires_at__lte=timezone.now(), user__is_active=True)
            .select_related("user", "workspace"))
