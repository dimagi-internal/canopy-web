"""A password is never enough: every password sign-in needs a second factor.

allauth.mfa asks for the second factor at sign-in only when the person already HAS one;
it never makes anyone enrol. This module closes that gap, and decides it from one fact:
how THIS browser session signed in, as allauth recorded it
(`allauth.account.internal.flows.login.record_authentication`, kept in the session).

- A session whose last sign-in was **Google** is exempt (Google holds the second factor,
  and its own gate is `auth_adapter.CustomSocialAccountAdapter.pre_social_login`).
- A session whose last sign-in was a **password** (or a password signup) is complete only
  once a second factor is recorded after it: a code or a passkey at sign-in, or enrolling
  one (an authenticator app, or a passkey in canopy's one passkey list, `apps/passkeys`)
  in this session. Until then it reaches only enrolment and sign-out
  (`SecondFactorRequiredMiddleware`), over a socket nothing at all
  (`apps/realtime/channels_auth.py`), and never the admin (`admin_access.has_permission`).
- A password session of an address that signs in with Google only
  (`auth_domains.must_sign_in_with_google`) — one opened before that rule, since
  `auth_adapter.CustomAccountAdapter.pre_login` refuses any new one — can never be
  completed: it is signed out on its next request (`is_refused_password_session`), refused
  a socket and the admin. A second factor does not save it.
- A token (bearer, MCP, a minted session: `views_debug.is_machine`) is never a password
  sign-in and is untouched. Nor is a session that recorded no sign-in at all — one from
  before password sign-in existed, when a stored password signed nobody in.

Re-authentication inside a session (`reauthenticated` records) never changes how the
session signed in: a Google session that confirms with its password is still Google's.
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from allauth.account.internal.flows.login import (
    _AUTHENTICATION_METHODS_USER_SESSION_KEY,
    AUTHENTICATION_METHODS_SESSION_KEY,
    record_authentication,
)
from allauth.mfa.adapter import get_adapter as get_mfa_adapter
from allauth.mfa.stages import AuthenticateStage
from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from apps.api.errors import TYPE_FORBIDDEN, problem_response
from apps.common.auth_domains import must_sign_in_with_google
from apps.common.script_prefix import self_full_path
from apps.common.views_debug import is_machine

#: The machine-readable refusal an API caller gets from an unfinished password session.
MFA_REQUIRED = "mfa_required"
#: Where an unfinished session was going, so enrolment can offer the way back.
AFTER_MFA_SESSION_KEY = "canopy_after_mfa"

GOOGLE = "socialaccount"
#: The `type` of an "mfa" record answered with one of canopy's passkeys (`apps/passkeys`).
PASSKEY = "passkey"
#: How a session can have signed in, as allauth names the record. Anything else (an "mfa"
#: record, a re-authentication) says nothing about which door the session came in by.
_PRIMARY = {"password", "code", GOOGLE}


def _records(session: Mapping[str, Any], user) -> list[dict]:
    if user is None or getattr(user, "pk", None) is None:
        return []
    try:
        if session.get(_AUTHENTICATION_METHODS_USER_SESSION_KEY) != str(user.pk):
            return []
        records = session.get(AUTHENTICATION_METHODS_SESSION_KEY)
    except Exception:  # noqa: BLE001 — an unreadable session proves nothing
        return []
    return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []


def _last_sign_in(records: list[dict]) -> dict | None:
    signed_in = [r for r in records if r.get("method") in _PRIMARY and not r.get("reauthenticated")]
    return signed_in[-1] if signed_in else None


def session_needs_second_factor(session: Mapping[str, Any], user) -> bool:
    """True when this session signed in with a password and has no second factor since."""
    records = _records(session, user)
    last = _last_sign_in(records)
    if last is None or last.get("method") == GOOGLE:
        return False
    at = last.get("at") or 0
    return not any(r.get("method") == "mfa" and (r.get("at") or 0) >= at for r in records)


def is_refused_password_session(session: Mapping[str, Any], user) -> bool:
    """This session signed in with a password, and its address now signs in with Google
    only (`auth_domains.must_sign_in_with_google`): a session to end, not to complete."""
    last = _last_sign_in(_records(session, user))
    if last is None or last.get("method") == GOOGLE:
        return False
    return must_sign_in_with_google(getattr(user, "email", "") or "")


def session_is_unfinished(session: Mapping[str, Any], user) -> bool:
    """A password session that may not act: no second factor yet, or one to be signed out.
    What a socket and the admin ask."""
    return session_needs_second_factor(session, user) or is_refused_password_session(session, user)


def _browser_session(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or is_machine(request):
        return None, None
    return getattr(request, "session", None), user


def request_needs_second_factor(request) -> bool:
    session, user = _browser_session(request)
    return session is not None and session_needs_second_factor(session, user)


def request_is_unfinished(request) -> bool:
    session, user = _browser_session(request)
    return session is not None and session_is_unfinished(session, user)


def signed_in_recently(request, within: float) -> bool:
    """A sign-in (any door, or a re-authentication) this session made in the last
    `within` seconds — fresh enough to count as re-authentication."""
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if session is None:
        return False
    now = time.time()
    return any(
        r.get("method") in (_PRIMARY | {"mfa"}) and now - (r.get("at") or 0) < within
        for r in _records(session, user)
    )


def signed_in_with_google_recently(request, within: float) -> bool:
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if session is None:
        return False
    now = time.time()
    return any(r.get("method") == GOOGLE and now - (r.get("at") or 0) < within
               for r in _records(session, user))


# What an unfinished password session may reach: enrolling a second factor (allauth.mfa's
# pages, which re-authenticate with the password just used), confirming the password
# again, and signing out. Everything else, connecting a Google account included, waits.
_ALLOWED_PREFIXES = ("/accounts/2fa/", "/accounts/logout/", "/accounts/reauthenticate/",
                     "/static/", "/assets/", "/api/csrf/", "/health/")
# ...and registering a passkey, from the enrolment page: exactly the two calls of the
# ceremony. Not the list, not delete, not the step-up, nor anything else under
# /api/passkeys/ — those wait for a complete session like every other API.
_ALLOWED_EXACT = frozenset({"/api/passkeys/register/begin", "/api/passkeys/register/finish"})
# ...but never, under /accounts/2fa/, what only a COMPLETE session may do: make or read
# recovery codes (codes made by a session that proved nothing but the password would be a
# second factor in the hands of whoever holds the password), or remove a factor.
_REFUSED_PREFIXES = ("/accounts/2fa/recovery-codes/", "/accounts/2fa/totp/deactivate/")


def _allowed(path: str) -> bool:
    if any(path.startswith(p) for p in _REFUSED_PREFIXES):
        return False
    return path in _ALLOWED_EXACT or any(path.startswith(p) for p in _ALLOWED_PREFIXES)


class SecondFactorRequiredMiddleware:
    """Confine a password session with no second factor to enrolment and sign-out."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session, user = _browser_session(request)
        if session is not None and is_refused_password_session(session, user):
            # A password session from before its address had to sign in with Google: end it.
            # The request continues signed out, so the login gate answers it as it would
            # anyone (an API 401, a page's redirect to sign in).
            logout(request)
            return self.get_response(request)
        if _allowed(request.path_info) or not request_needs_second_factor(request):
            return self.get_response(request)
        if request.path_info.startswith("/api/"):
            return problem_response(
                403, type=TYPE_FORBIDDEN, title="Second factor required", error=MFA_REQUIRED,
                detail="This session signed in with a password. Set up two-factor "
                       "authentication to continue.")
        if request.method == "GET":
            request.session[AFTER_MFA_SESSION_KEY] = self_full_path(request)
        return HttpResponseRedirect(reverse("mfa_index"))


def after_second_factor_url(request) -> str:
    """Where to continue once the session has its second factor: where it was going."""
    target = (getattr(request, "session", None) or {}).get(AFTER_MFA_SESSION_KEY) or ""
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts=None):
        return target
    return settings.LOGIN_REDIRECT_URL


def record_enrolment(sender, request=None, user=None, authenticator=None, **kwargs):
    """Enrolling a factor in a session proves it there: the person just typed its code
    (or touched the key). Record it, so the session that enrolled is complete."""
    if request is None or user is None or authenticator is None:
        return
    if authenticator.type == authenticator.Type.RECOVERY_CODES:
        return  # generated, not proven
    record_authentication(request, user, method="mfa", type=authenticator.type, enrolled=True)


def record_passkey_enrolment(request, passkey_id: int) -> None:
    """Registering a passkey completes an unfinished password session, as enrolling an
    authenticator app does: the person just verified with it (user verification is
    required). Only an unfinished session is marked — a complete session's first passkey
    needs no confirmation, and marking it would count as a fresh re-authentication for
    changing the password or a factor (`signed_in_recently`)."""
    if request_needs_second_factor(request):
        record_authentication(request, request.user, method="mfa", type=PASSKEY,
                              passkey=passkey_id, enrolled=True)


class PasswordSecondFactorStage(AuthenticateStage):
    """allauth.mfa's sign-in challenge, skipped for a Google sign-in, and asked of a person
    with a passkey as well as of one with an authenticator app.

    Google holds the second factor for its own sign-in; asking a Google user who has also
    set up a factor for it would be a second, redundant one. Every other sign-in (a
    password) is challenged when the person has a factor: allauth's own test (an
    authenticator app), or a passkey, which allauth does not know of — asked of the MFA
    adapter (`apps/passkeys/second_factor.py`; this layer never imports apps.passkeys).
    The challenge page (`apps/passkeys/mfa_views.py::authenticate`) takes either."""

    def _should_handle(self, request) -> bool:
        if "sociallogin" in (self.login.signal_kwargs or {}):
            return False
        return super()._should_handle(request) or get_mfa_adapter().has_second_factor(self.login.user)
