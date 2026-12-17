"""An address at an allowlisted domain signs in with its organisation's Google account, never a password.

`apps/common/auth_domains.py::must_sign_in_with_google` is the one predicate: no password
account from an invite, none set or changed in Settings, no password sign-in (a password
stored before the rule is kept, unused), a password session from before it signed out, no
reset mail. Why: when someone leaves, IT disables their Google Workspace account, and a
password — even behind a second factor — would keep working, because the address still
passes the allowlist. Only while Google sign-in is configured (no lock-out without it).
Bearer tokens (agents, MCP) are untouched. ace-web holds the same rule.
"""
from __future__ import annotations

import re
import time

import pytest
from allauth.core import context
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client, RequestFactory

from apps.common import admin_access
from apps.common.auth_adapter import CustomSocialAccountAdapter
from apps.common.auth_domains import must_sign_in_with_google
from apps.common.mfa_enforcement import session_is_unfinished
from apps.passkeys.models import Passkey
from apps.passkeys.testing import grant_step_up
from apps.realtime.channels_auth import _session_user_sync
from apps.tokens.models import PersonalToken
from apps.workspaces import invites, services
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_user, a_workspace
from tests.fixtures.password_login import (
    PASSWORD,
    SECRET,
    google_login_double,
    google_sign_in,
    password_user,
    sign_in,
    signed_in,
    totp_code,
)
from tests.token_helpers import bearer_client

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_allowlist", "_fresh_rate_limits")]
User = get_user_model()
NEW_PASSWORD = "a-brand-new-long-password-42"
USE_GOOGLE = "accounts sign in with their organisation&#x27;s Google account"


@pytest.fixture()
def _allowlist(settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = "dimagi.com,dimagi-ai.com,dimagi-associate.com"


@pytest.fixture()
def _fresh_rate_limits():
    cache.clear()
    yield
    cache.clear()


def _google(settings, client_id: str) -> None:
    providers = dict(settings.SOCIALACCOUNT_PROVIDERS)
    providers["google"] = {**providers["google"],
                           "APP": {"client_id": client_id, "secret": "s" if client_id else "", "key": ""}}
    settings.SOCIALACCOUNT_PROVIDERS = providers


@pytest.fixture()
def google(settings):
    """Google sign-in configured, as in every deployment."""
    _google(settings, "test-client.apps.googleusercontent.com")


@pytest.fixture()
def no_google(settings):
    _google(settings, "")


def outside_member(email: str = "anne@partner.org", *, totp: bool = False):
    user = password_user(email, totp=totp)
    services.ensure_member(a_workspace("partner"), user, WorkspaceMembership.EDITOR)
    return user


# ── the predicate ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("email,expected", [
    ("pat@dimagi.com", True), ("Pat@DIMAGI.com", True), ("hal@dimagi-ai.com", True),
    ("sam@dimagi-associate.com", True), ("anne@partner.org", False), ("pat@notdimagi.com", False),
    ("", False),
])
def test_the_rule_is_the_allowlisted_domain(google, email, expected):
    assert must_sign_in_with_google(email) is expected


def test_the_rule_is_off_without_google(no_google):
    assert must_sign_in_with_google("pat@dimagi.com") is False


def test_the_rule_is_off_without_an_allowlist(google, settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = ""
    assert must_sign_in_with_google("pat@dimagi.com") is False


# ── no password is set or changed ─────────────────────────────────────────


def test_settings_refuses_a_password_to_an_allowlisted_account_even_with_a_factor(google):
    user = User.objects.create_user("pat", "pat@dimagi.com")  # Google only
    TOTP.activate(user, SECRET)  # a factor: without the domain rule the page would open
    c = Client()
    google_sign_in(c, user)
    page = c.get("/accounts/password/set/")
    assert page.status_code == 403
    assert "@dimagi.com " + USE_GOOGLE in page.content.decode()
    assert c.post("/accounts/password/set/", {"password1": NEW_PASSWORD,
                                              "password2": NEW_PASSWORD}).status_code == 403
    user.refresh_from_db()
    assert not user.has_usable_password()


def test_an_old_password_cannot_be_changed_either(google):
    user = password_user("pat@dimagi.com", totp=True)
    c = Client()
    google_sign_in(c, user)
    for url in ("/accounts/password/change/", "/accounts/password/set/"):
        assert c.get(url).status_code == 403, url
    c.post("/accounts/password/change/", {"oldpassword": PASSWORD, "password1": NEW_PASSWORD,
                                          "password2": NEW_PASSWORD})
    user.refresh_from_db()
    assert user.check_password(PASSWORD)


def test_settings_still_offers_a_password_to_an_outside_member(google):
    user = outside_member()
    user.set_unusable_password()
    user.save()
    TOTP.activate(user, SECRET)
    c = Client()
    google_sign_in(c, user)
    assert c.get("/accounts/password/set/").status_code == 200


def test_me_says_who_signs_in_with_google_only(google):
    pat = User.objects.create_user("pat", "pat@dimagi.com")
    anne = outside_member()
    for user, expected in ((pat, True), (anne, False)):
        c = Client()
        google_sign_in(c, user)
        assert c.get("/api/me/").json()["google_only"] is expected


# ── no password sign-in (the stored password is kept) ─────────────────────


def test_an_allowlisted_password_sign_in_is_refused_and_the_password_kept(google):
    user = password_user("pat@dimagi.com", totp=True)
    c = Client()
    response = sign_in(c, user.email)
    assert response.status_code == 403
    body = response.content.decode()
    assert "@dimagi.com " + USE_GOOGLE in body
    assert 'data-testid="google-sign-in"' in body and "/accounts/google/login/" in body
    assert not signed_in(c)
    assert "account_authentication_methods" not in c.session  # nothing half-signed-in left
    user.refresh_from_db()
    assert user.has_usable_password()  # nothing deleted


def test_an_associate_address_is_refused_a_password_too(google):
    password_user("sam@dimagi-associate.com", totp=True)
    c = Client()
    assert sign_in(c, "sam@dimagi-associate.com").status_code == 403
    assert not signed_in(c)


def test_an_unknown_allowlisted_address_gets_the_same_answer_as_a_wrong_password(google):
    """Only the right password reaches the use-Google page; anything else is the form's
    usual error, so the page says nothing the domain itself does not."""
    password_user("pat@dimagi.com")
    unknown = sign_in(Client(), "nobody@dimagi.com")
    wrong = sign_in(Client(), "pat@dimagi.com", "not-the-password-at-all")
    for response in (unknown, wrong):
        body = response.content.decode()
        assert response.status_code == 200
        assert "password you specified are not correct" in body
        assert "use-google-message" not in body


def test_an_outside_member_still_signs_in_with_a_password_and_its_factor(google):
    user = outside_member(totp=True)
    c = Client()
    response = sign_in(c, user.email)
    assert response["Location"] == "/accounts/2fa/authenticate/" and not signed_in(c)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert signed_in(c) and c.get("/api/me/").status_code == 200


def test_without_google_configured_an_allowlisted_password_still_works(no_google):
    """No Google door to send them to: refusing the password would lock them out."""
    user = password_user("pat@dimagi.com", totp=True)
    c = Client()
    sign_in(c, user.email)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert signed_in(c) and c.get("/api/me/").status_code == 200
    assert c.get("/api/me/").json()["google_only"] is False


# ── a password session from before the rule is signed out ────────────────


def _complete_password_session(settings, user) -> Client:
    _google(settings, "")  # before the rule: no Google, so the password signs in
    c = Client()
    sign_in(c, user.email)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert c.get("/api/me/").status_code == 200  # a complete password session
    return c


def test_a_password_session_from_before_the_rule_is_signed_out(settings):
    user = password_user("pat@dimagi.com", totp=True)
    c = _complete_password_session(settings, user)
    _google(settings, "test-client")  # the rule applies
    assert session_is_unfinished(c.session, user)  # the socket refuses it too
    assert c.get("/api/me/").status_code == 401
    assert not signed_in(c)


def test_a_socket_refuses_such_a_session(settings):
    user = password_user("pat@dimagi.com", totp=True)
    c = _complete_password_session(settings, user)
    cookie = f"{settings.SESSION_COOKIE_NAME}={c.session.session_key}".encode()
    scope = {"type": "websocket", "headers": [(b"cookie", cookie)]}
    assert _session_user_sync(scope) == (user, False)
    _google(settings, "test-client")
    assert _session_user_sync(scope) is None


def test_a_signed_out_page_request_goes_to_sign_in(settings):
    settings.REQUIRE_AUTH = True
    user = password_user("pat@dimagi.com", totp=True)
    c = _complete_password_session(settings, user)
    _google(settings, "test-client")
    page = c.get("/app")
    assert page.status_code == 302 and "/accounts/login/" in page["Location"]
    assert not signed_in(c)


def test_the_admin_refuses_such_a_session(settings):
    user = password_user("pat@dimagi.com", totp=True)
    user.is_staff = True
    user.save()
    c = _complete_password_session(settings, user)
    request = RequestFactory().get("/admin/")
    request.session, request.user = c.session, user
    assert admin_access.has_permission(request)
    _google(settings, "test-client")
    assert not admin_access.has_permission(request)


def test_a_google_session_of_an_allowlisted_account_is_untouched(google):
    user = password_user("pat@dimagi.com")  # even one with a stored password
    c = Client()
    google_sign_in(c, user)
    assert not session_is_unfinished(c.session, user)
    assert c.get("/api/me/").status_code == 200
    assert signed_in(c)


def test_an_outside_members_password_session_is_untouched(google):
    user = outside_member(totp=True)
    c = Client()
    sign_in(c, user.email)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    for _ in range(2):
        assert c.get("/api/me/").status_code == 200
    assert signed_in(c)


# ── no reset mail ─────────────────────────────────────────────────────────


def test_no_reset_mail_for_an_allowlisted_account_and_the_same_answer(google):
    password_user("pat@dimagi.com")
    outside_member()
    mail.outbox.clear()
    answers = [Client().post("/accounts/password/reset/", {"email": email})
               for email in ("pat@dimagi.com", "anne@partner.org", "nobody@dimagi.com")]
    assert len({(a.status_code, a["Location"]) for a in answers}) == 1
    assert [m.to for m in mail.outbox] == [["anne@partner.org"]]


# ── invites: an allowlisted invitee goes to Google; an outsider still gets a password ─


def _invite(email: str):
    return invites.create_invite(workspace=a_workspace("partner"), email=email,
                                 role=WorkspaceMembership.EDITOR, invited_by=a_user())


def test_an_allowlisted_invitee_is_sent_to_google(google):
    inv = _invite("newhire@dimagi-associate.com")
    c = Client()
    page = c.get(f"/accounts/invite/{inv.token}/")
    assert page.status_code == 200 and b"Continue with Google" in page.content
    assert "canopy_signup_invite" not in c.session
    session = c.session
    session["canopy_signup_invite"] = inv.token  # as if it had come through the link
    session.save()
    c.post("/accounts/signup/", {"password1": PASSWORD, "password2": PASSWORD})
    assert not User.objects.filter(email="newhire@dimagi-associate.com").exists()


def test_an_outside_invitee_still_makes_a_password_account_held_to_a_factor(google):
    inv = _invite("new@partner.org")
    c = Client()
    entry = c.get(f"/accounts/invite/{inv.token}/")
    assert entry.status_code == 302 and entry["Location"].startswith("/accounts/signup/")
    mail.outbox.clear()
    c.post(entry["Location"], {"password1": PASSWORD, "password2": PASSWORD})
    code = re.search(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b", mail.outbox[-1].body).group(1)
    c.post("/accounts/confirm-email/", {"code": code})
    assert signed_in(c)
    assert User.objects.get(email="new@partner.org").has_usable_password()
    me = c.get("/api/me/")
    assert me.status_code == 403 and me.json()["error"] == "mfa_required"


# ── Google: a Workspace account of an allowlisted domain, dimagi-associate.com included ─


def _google_admits(sociallogin) -> bool:
    try:
        CustomSocialAccountAdapter().pre_social_login(
            RequestFactory().get("/accounts/google/login/callback/"), sociallogin)
    except ImmediateHttpResponse:
        return False
    return True


@pytest.mark.parametrize("email", ["sam@dimagi-associate.com", "pat@dimagi.com", "hal@dimagi-ai.com"])
def test_google_admits_each_allowlisted_workspace(google, email):
    """dimagi-associate.com is its own Google Workspace: its accounts carry
    `hd=dimagi-associate.com`, not dimagi.com."""
    assert _google_admits(google_login_double(email))


@pytest.mark.parametrize("hd", [None, "", "gmail.com", "elsewhere.org"])
def test_google_refuses_a_consumer_account_at_an_associate_address(google, hd):
    sociallogin = google_login_double("sam@dimagi-associate.com")
    sociallogin.account.extra_data = {"email": "sam@dimagi-associate.com", "hd": hd}
    assert not _google_admits(sociallogin)


# ── bearer tokens (agents, MCP, the CLI) are untouched ────────────────────


def test_an_allowlisted_bearer_token_keeps_working(google):
    user = password_user("hal@dimagi-ai.com")
    raw, _ = PersonalToken.create_for_user(user=user, label="cli")
    me = bearer_client(raw).get("/api/me/")
    assert me.status_code == 200 and me.json()["email"] == "hal@dimagi-ai.com"
    assert bearer_client(raw).get("/api/me/").status_code == 200  # not signed out after one call


def test_a_google_session_records_survive_the_middleware(google):
    """A Google session's record is `socialaccount`, never refused, however old."""
    user = User.objects.create_user("pat", "pat@dimagi.com")
    c = Client()
    google_sign_in(c, user)
    session = c.session
    session["account_authentication_methods"] = [
        {"method": "socialaccount", "at": time.time() - 86400}]
    session.save()
    assert c.get("/api/me/").status_code == 200



# ── a kept password is no door: not to re-authenticate, not to hold a factor ─


def _stale_google_session(c: Client, user) -> None:
    """A Google session old enough that changing a factor asks for a fresh proof."""
    user.socialaccount_set.get_or_create(provider="google", uid=f"g-{user.pk}")
    google_sign_in(c, user)
    session = c.session
    session["account_authentication_methods"] = [
        {"method": "socialaccount", "at": time.time() - 3600, "provider": "google", "uid": "g-1"}]
    session.save()


def test_a_kept_password_never_re_authenticates_a_google_session(google):
    from apps.common.auth_adapter import CustomAccountAdapter

    user = password_user("pat@dimagi.com", totp=True)  # a password stored before the rule
    c = Client()
    _stale_google_session(c, user)
    assert [m["id"] for m in CustomAccountAdapter().get_reauthentication_methods(user)] == [
        "google", "mfa_reauthenticate"]
    # Changing a factor goes to Google first, not to the password form.
    response = c.get("/accounts/2fa/totp/deactivate/")
    assert response["Location"].startswith("/accounts/reauthenticate/google/?next=")
    # The password form is not offered, and the right password proves nothing.
    assert c.get("/accounts/reauthenticate/")["Location"].startswith("/accounts/reauthenticate/google/")
    c.post("/accounts/reauthenticate/", {"password": PASSWORD})
    assert not any(r.get("reauthenticated") for r in c.session["account_authentication_methods"])
    request = RequestFactory().post("/accounts/reauthenticate/", REMOTE_ADDR="10.0.0.1")
    request.user = user
    with context.request_context(request):
        assert CustomAccountAdapter().reauthenticate(user, PASSWORD) is False
    assert "Use your password" not in c.get("/accounts/2fa/reauthenticate/").content.decode()


def test_an_outside_member_still_re_authenticates_with_its_password(google):
    from apps.common.auth_adapter import CustomAccountAdapter

    user = outside_member(totp=True)
    ids = [m["id"] for m in CustomAccountAdapter().get_reauthentication_methods(user)]
    assert ids[0] == "reauthenticate"
    c = Client()
    sign_in(c, user.email)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    page = c.get("/accounts/reauthenticate/")
    assert page.status_code == 200 and 'name="password"' in page.content.decode()


def test_a_kept_password_does_not_pin_the_last_factor(google):
    """Its password cannot sign in, so it needs no factor behind it: the last one may go."""
    from apps.passkeys.second_factor import CanopyMFAAdapter, is_last_passkey_factor_of_password_account

    user = password_user("pat@dimagi.com", totp=True)
    totp = Authenticator.objects.get(user=user, type=Authenticator.Type.TOTP)
    assert CanopyMFAAdapter().can_delete_authenticator(totp) is True
    totp.delete()
    passkey = Passkey.objects.create(user=user, credential_id=b"k1", public_key=b"pk", label="Mac")
    assert is_last_passkey_factor_of_password_account(passkey) is False
    # An outside member's password does sign in: its last factor stays.
    anne = outside_member(totp=True)
    assert CanopyMFAAdapter().can_delete_authenticator(
        Authenticator.objects.get(user=anne, type=Authenticator.Type.TOTP)) is False


def test_a_kept_password_does_not_pin_the_last_passkey_in_the_api(google):
    user = password_user("pat@dimagi.com")
    passkey = Passkey.objects.create(user=user, credential_id=b"k1", public_key=b"pk", label="Mac")
    c = Client()
    google_sign_in(c, user)
    grant_step_up(c)
    assert c.delete(f"/api/passkeys/{passkey.pk}").status_code == 204


def test_without_google_a_password_still_pins_the_last_factor(no_google):
    """The rule off (no Google to sign in with), the password signs in, so it keeps its factor."""
    from apps.passkeys.second_factor import CanopyMFAAdapter

    user = password_user("pat@dimagi.com", totp=True)
    totp = Authenticator.objects.get(user=user, type=Authenticator.Type.TOTP)
    assert CanopyMFAAdapter().can_delete_authenticator(totp) is False
