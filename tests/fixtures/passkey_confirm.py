"""Confirming an act-as-you permission with a passkey, as the panel does: a real
WebAuthn assertion (`apps.passkeys.testing.SoftAuthenticator`) through the panel's
own token, at `/api/embed/host-grant/confirm/begin|finish`."""
from __future__ import annotations

import json

from django.test import Client

from apps.passkeys.models import Passkey
from apps.passkeys.testing import SoftAuthenticator
from tests.token_helpers import bearer_client as panel


def give_passkey(user) -> SoftAuthenticator:
    """Register a software passkey for `user` and return it."""
    auth = SoftAuthenticator()
    Passkey.objects.create(user=user, credential_id=auth.id, public_key=auth._cose_public_key(),
                           sign_count=0, label="test")
    return auth


def begin(raw_token: str):
    return panel(raw_token).post("/api/embed/host-grant/confirm/begin", content_type="application/json")


def finish(raw_token: str, credential: dict, window_seconds: int | None = None):
    body = {"credential": credential, **({"window_seconds": window_seconds} if window_seconds is not None else {})}
    return panel(raw_token).post("/api/embed/host-grant/confirm/finish",
                                 data=json.dumps(body),
                                 content_type="application/json")


def confirm(raw_token: str, auth: SoftAuthenticator, window_seconds: int | None = None):
    """The whole ceremony: begin, sign the challenge, finish. Returns finish's response."""
    started = begin(raw_token)
    assert started.status_code == 200, started.content
    return finish(raw_token, auth.get(started.json()["options"]), window_seconds)


def approve_approval(user, approval_id: int, *, comment: str = "", auth: SoftAuthenticator | None = None,
                     choice: str = "", attachment: dict | None = None, api: str = "/api"):
    """Approve a passkey kind's approval request as `user` in their browser, as its page does: begin,
    sign the challenge made for that request, finish. Gives `user` a passkey unless `auth` is theirs.
    Returns the first refusal (begin's) or finish's response. `api`: `/api/w/<workspace>` to pin the calls to one."""
    browser = Client()
    browser.force_login(user)
    auth = auth or give_passkey(user)
    started = browser.post(f"{api}/approvals/{approval_id}/approve/begin", content_type="application/json")
    if started.status_code != 200:
        return started
    return browser.post(f"{api}/approvals/{approval_id}/approve/finish",
                        data=json.dumps({"credential": auth.get(started.json()["options"]), "comment": comment,
                                         "choice": choice, "attachment": attachment}),
                        content_type="application/json")
