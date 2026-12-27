"""Shared fixtures: a workspace with an owner, an editor, a viewer and an outsider, and Hiring installed."""
from __future__ import annotations

import pytest

from apps.workspace_apps.models import AppInstallation, AppRoleGrant
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_with_password as _user
from tests.fixtures.workspace_apps import _client


@pytest.fixture()
def world():
    admin, editor, viewer, outsider = (_user(n) for n in ("admin", "editor", "viewer", "outsider"))
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=admin)
    Workspace.objects.create(slug="other", display_name="Other", created_by=outsider)
    for u, role in ((admin, WorkspaceMembership.OWNER), (editor, WorkspaceMembership.EDITOR),
                    (viewer, WorkspaceMembership.VIEWER)):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=role)
    WorkspaceMembership.objects.create(user=outsider, workspace_id="other", role=WorkspaceMembership.OWNER)
    return dict(ws=ws, admin=admin, editor=editor, viewer=viewer, outsider=outsider)


@pytest.fixture()
def hiring(world):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"template": "hiring"}, content_type="application/json")
    assert r.status_code == 201, r.content
    inst = AppInstallation.objects.get(workspace_id="dimagi", key="hiring")
    # Recruiter goes to admins and to people named for it — the editor here is the recruiter.
    AppRoleGrant.objects.create(installation=inst, user=world["editor"], role="recruiter", granted_by=world["admin"])
    return inst


@pytest.fixture()
def emailing(world, hiring, settings, monkeypatch):
    """App email on at every switch and every message approved, with the provider's one call captured. The bundled
    messages are tested as they ship, so nothing here rewrites them."""
    from django.utils import timezone

    from apps.workspace_apps.app_email import control, screen, sender, words

    settings.WORKSPACE_APPS_SEND_EMAIL = True
    settings.WORKSPACE_APPS_SES_CONFIGURATION_SET = "test-set"
    row = control.server()
    row.events_heard_at = timezone.now()
    row.save()
    control.set_app(hiring, on=True, user=world["admin"], reply_to="people@dimagi.com")
    m = hiring.manifest
    for name, i, _a, _e in screen.emails_of(m):
        control.set_message(hiring, m, action=name, effect=i, digest=words.digest(hiring, m, name, i),
                            user=world["admin"], stopped=False)
    return Provider(monkeypatch, sender)


class Provider:
    """The mail provider: keeps what it was handed, or fails as told (`fail`: an exception, or a list used in turn)."""

    def __init__(self, monkeypatch, sender):
        self.sent, self.fail, self.sender = [], None, sender
        monkeypatch.setattr(sender, "deliver", self._deliver)

    def _deliver(self, *, sender, to, raw, uid):
        from email import message_from_bytes
        from email.policy import default

        fail = self.fail.pop(0) if isinstance(self.fail, list) and self.fail else self.fail
        if fail:
            raise fail
        self.sent.append({"to": to, "from": sender, "uid": uid, "msg": message_from_bytes(raw, policy=default)})
        return f"id-{len(self.sent)}"

    def go(self, monkeypatch=None, **later):
        """Time passes (the undo window by default), and the clock's job runs."""
        import datetime as dt

        from apps.workspace_apps.models import AppEmail

        by = dt.timedelta(**(later or {"minutes": 3}))
        for row in AppEmail.objects.filter(state=AppEmail.QUEUED):
            AppEmail.objects.filter(pk=row.pk).update(send_at=row.send_at - by)
        return self.sender.tick()

    @property
    def to(self):
        return sorted(m["to"] for m in self.sent)

    def text(self, i=0):
        return self.sent[i]["msg"].get_body(("plain",)).get_content()
