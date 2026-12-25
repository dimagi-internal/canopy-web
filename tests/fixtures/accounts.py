"""The people, browsers and workspaces most suites start from. Plain helpers, imported by
name (a suite that wants its own short name imports `as` it:
`from tests.fixtures.accounts import logged_in as _client`).

The second half is fixture bodies. A suite makes its fixture from one, under the name its
tests ask for: `owner = pytest.fixture(jj_signs_up)`. The arguments of such a body
(`owner`, `user`) are the fixtures it needs from that suite.

For the default tenant and an idempotent member, see `apps.workspaces.testing`; for small
worlds of a person, a workspace and an agent, `tests.fixtures.small_worlds`.
"""
from __future__ import annotations

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client

from apps.passkeys.testing import grant_step_up
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_workspace


def user_named(name: str):
    """A new user `name`, at `<name>@dimagi.com`, with no usable password."""
    return get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")


def user_with_password(name: str, **fields):
    """A new user `name`, at `<name>@dimagi.com`, whose password is `pw`."""
    return get_user_model().objects.create_user(name, **{"email": f"{name}@dimagi.com", "password": "pw", **fields})


def user_at(email: str = "a@dimagi.com", **fields):
    """A new user whose username is their address."""
    return get_user_model().objects.create(username=email, email=email, **fields)


def verified_person(name: str, ws=None):
    """`user_with_password`, their address verified; an editor of `ws` if one is given."""
    user = user_with_password(name)
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if ws is not None:
        join(ws, user, WorkspaceMembership.EDITOR)
    return user


def logged_in(user) -> Client:
    """A test client signed in as `user` (no passkey step-up; see `stepped_up`)."""
    c = Client()
    c.force_login(user)
    return c


def stepped_up(user, step_up: bool = True) -> Client:
    """`logged_in`, with a fresh passkey step-up unless `step_up=False`."""
    c = logged_in(user)
    if step_up:
        grant_step_up(c)
    return c


def join(ws, user, role: str = WorkspaceMembership.EDITOR) -> WorkspaceMembership:
    """Make `user` a member of `ws`."""
    return WorkspaceMembership.objects.create(workspace=ws, user=user, role=role)


def member_named(ws, name: str, role: str = WorkspaceMembership.EDITOR, **fields):
    """A `user_with_password` who is a member of `ws`."""
    user = user_with_password(name, **fields)
    join(ws, user, role)
    return user


def owned_workspace(slug: str, owner, **fields) -> Workspace:
    """A new workspace `slug` with `owner` as its one member, an owner."""
    ws = Workspace.objects.create(slug=slug, created_by=owner, **{"display_name": slug.title(), **fields})
    join(ws, owner, WorkspaceMembership.OWNER)
    return ws


def workspace_nobody_can_join(slug: str) -> Workspace:
    """Workspace `slug`, owned by a stranger, with no self-join domain. Idempotent once made."""
    owner = user_at(f"owner-{slug}@{slug}.example")
    ws, _ = Workspace.objects.get_or_create(
        slug=slug, defaults={"display_name": slug, "created_by": owner, "access_request_domains": []})
    return ws


# --- Fixture bodies: people ----------------------------------------------------------------


def jj_signs_up():
    return user_with_password("jj")


def owner_signs_up():
    return user_with_password("owner")


def outside_owner_signs_up():
    return user_with_password("owner", email="owner@example.org")


def stranger_signs_up():
    """Authenticated, but a member of nothing, and at a domain no workspace lets join."""
    return user_with_password("stranger", email="stranger@example.org")


def owner_of_dimagi(db):
    """`owner@dimagi.com`, who owns a new `dimagi` workspace, so read-models that filter by the
    caller's workspaces see what they upload."""
    user = get_user_model().objects.create_user(username="owner@dimagi.com", email="owner@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=user)
    wsvc.ensure_member(ws, user, WorkspaceMembership.OWNER)
    return user


def owner_who_is_an_editor(db):
    """`owner@dimagi.com`, an editor of the default workspace: an author, not an admin. Content
    with no workspace is visible to no member."""
    user = get_user_model().objects.create_user(username="owner@dimagi.com", email="owner@dimagi.com")
    wsvc.ensure_member(a_workspace(), user, WorkspaceMembership.EDITOR)
    return user


# --- Fixture bodies: browsers --------------------------------------------------------------


def browser_of_owner(owner):
    return logged_in(owner)


def browser_of_user(user):
    return logged_in(user)


def browser_of_stranger(stranger):
    return logged_in(stranger)


def stepped_up_browser_of_user(user):
    return stepped_up(user)


def browser_of_a_tester(db):
    """A browser signed in as someone at dimagi.com."""
    return logged_in(user_with_password("tester", password="irrelevant"))


def alice_and_her_browser(db, client):
    """`(client, alice)`, the client signed in as her."""
    alice = user_with_password("alice")
    client.force_login(alice)
    return client, alice


# --- Fixture bodies: workspaces ------------------------------------------------------------


def canopy_of_owner(owner):
    return owned_workspace("canopy", owner)


def canopy_of_user(user):
    return owned_workspace("canopy", user)


def connect_of_owner(owner):
    return owned_workspace("connect", owner)


def dimagi_of_owner(owner):
    return owned_workspace("dimagi", owner)


def dimagi_of_user(user):
    return owned_workspace("dimagi", user)


def dimagi_with_two_editors(owner, admin, stranger):
    ws = owned_workspace("dimagi", owner)
    for user in (admin, stranger):
        join(ws, user, WorkspaceMembership.EDITOR)
    return ws


# --- Fixture bodies: settings --------------------------------------------------------------


def only_dimagi_signs_in(settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = "dimagi.com"
