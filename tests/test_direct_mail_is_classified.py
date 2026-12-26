"""Every module that sends mail itself, rather than through an alert, says why.

An alert — a problem a person can fix — is raised through `apps/attention/alerts.py`,
whose fan-out does the telling; it never mails by itself (docs/architecture/alerts.md).
So a direct `send_mail` / `EmailMessage` / `EmailMultiAlternatives` is allowed only in a
module listed in `DIRECT_MAIL` with the reason it is not an alert: a notice (§ Notices,
not alerts), a message between people, or mail as the product.

A new direct send fails this test: if it reports a problem someone must fix, raise an
alert instead; if it is a notice, add it here AND to alerts.md § Notices, not alerts.
A module that stops sending mail directly fails it too, so the list never goes stale.
"""
from __future__ import annotations

import ast

import pytest

from tests._source import iter_app_sources

pytestmark = pytest.mark.guard

SENDERS = {"send_mail", "send_mass_mail", "EmailMessage", "EmailMultiAlternatives"}

#: module → why it may mail by itself.
DIRECT_MAIL = {
    # The shared senders the alert framework and other notices go through.
    "apps/workspaces/notifications.py": "the shared send path (`_send`), used by the alert fan-out itself",
    # Notices (alerts.md § Notices, not alerts).
    "apps/agents/credentials/vault_keeper.py": "notice: a keeper granted someone a vault's key",
    "apps/admission/notices.py": "notice: an admission rule rejected a turn (the work is its board ask)",
    "apps/harness/runner_refresh.py": "notice: a runner refresh finished",
    "apps/harness/credential_notify.py": "notice: a Claude usage cap or API-key fallback",
    "apps/harness/device_key_notify.py": "notice: a runner invitation",
    # Messages between people, or a request for someone's yes (not a fault).
    "apps/agents/ideas.py": "a person posted an idea on a project",
    "apps/reviews/notify.py": "a person suggested edits to someone's work",
    "apps/beta_requests/services.py": "an access request (an attention row, not an alert)",
    # Mail is the product.
    "apps/common/auth_adapter.py": "sign-in and account mail (allauth)",
    "apps/mail/agent_mail.py": "the mail product: a person's or agent's own message",
    "apps/mail/product_mail.py": "the mail product: a product's own automatic message to one person",
    "apps/workspace_apps/services.py": "mail a workspace app's author configured it to send",
}


def _sends(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            # `super().send_mail(...)` inside an override is still that module sending.
            if name in SENDERS:
                return True
    return False


def test_every_direct_mail_sender_is_classified():
    found = {src.rel for src in iter_app_sources(("apps",)) if _sends(src.tree)}
    new = sorted(found - set(DIRECT_MAIL))
    gone = sorted(set(DIRECT_MAIL) - found)
    assert not new, (
        f"{new} send mail directly. If it reports a problem someone must fix, raise an alert "
        "(apps/attention/alerts.py) instead; if it is a notice, add it to DIRECT_MAIL here and to "
        "docs/architecture/alerts.md § Notices, not alerts.")
    assert not gone, f"{gone} no longer send mail directly: delete their DIRECT_MAIL entries."
