"""The people and browsers most suites start from: a user, the test client signed in as
them, and a workspace they own. Plain helpers, imported by name (a suite that wants its
own short name imports `as` it: `from tests.fixtures.accounts import logged_in as _client`).

For the default tenant and an idempotent member, see `apps.workspaces.testing`.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import Client

from apps.workspaces.models import Workspace, WorkspaceMembership


def user_named(name: str):
    """A new user `name`, at `<name>@dimagi.com`, with no usable password."""
    return get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")


def logged_in(user) -> Client:
    """A test client signed in as `user` (no passkey step-up; see `apps.passkeys.testing`)."""
    c = Client()
    c.force_login(user)
    return c


def owned_workspace(slug: str, owner) -> Workspace:
    """A new workspace `slug` with `owner` as its one member, an owner."""
    ws = Workspace.objects.create(slug=slug, display_name=slug.title(), created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    return ws
