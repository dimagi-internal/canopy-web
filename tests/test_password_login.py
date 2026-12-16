"""Email + password sign-in: the same login gate as Google, and never without a second factor.

`apps/common/auth_adapter.py` (the gate), `apps/common/mfa_enforcement.py` (the second
factor), `apps/passkeys/mfa_views.py` (a passkey from canopy's one list as that factor),
`apps/common/password_auth.py` (invite-only accounts). Each test names one rule.
"""
from __future__ import annotations

import json
import re
import time
from unittest.mock import Mock

import pytest
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, format_hotp_value, hotp_value, yield_hotp_counters_from_time
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client, RequestFactory

from apps.common.auth_adapter import CustomAccountAdapter, CustomSocialAccountAdapter
from apps.common.mfa_enforcement import session_needs_second_factor
from apps.passkeys.models import Passkey
from apps.passkeys.testing import SoftAuthenticator, grant_step_up
from apps.workspaces import invites, services
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_user, a_workspace
from tests.token_helpers import bearer_client

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_allowlist", "_fresh_rate_limits")]
User = get_user_model()
PASSWORD = "correct-horse-battery-staple-9"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


@pytest.fixture()
def _allowlist(settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = "dimagi.com"


@pytest.fixture()
def _fresh_rate_limits():
    cache.clear()  # allauth's rate limits and used-TOTP marks live in the cache
    yield
    cache.clear()


def password_user(email: str, *, active: bool = True, totp: bool = False):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD, is_active=active)
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    if totp:
        TOTP.activate(user, SECRET)
    return user


def give_passkey(user, label: str = "MacBook Touch ID") -> SoftAuthenticator:
    """A passkey in canopy's one list (`apps/passkeys`), held by a software authenticator."""
    device = SoftAuthenticator()
    Passkey.objects.create(user=user, credential_id=device.id, public_key=device._cose_public_key(),
                           label=label)
    return device


def passkey_options(page) -> dict:
    """The WebAuthn request options the challenge page hands the browser."""
    found = re.search(r'<script id="passkey-options" type="application/json">(.*?)</script>',
                      page.content.decode(), re.S)
    assert found, "the challenge page offers no passkey"
    return json.loads(found.group(1))


def answer_with_passkey(client: Client, device: SoftAuthenticator):
    options = passkey_options(client.get("/accounts/2fa/authenticate/"))
    return client.post("/accounts/2fa/authenticate/",
                       {"passkey_credential": json.dumps(device.get(options))})


def totp_code(secret: str = SECRET) -> str:
    return format_hotp_value(hotp_value(secret, next(yield_hotp_counters_from_time())))


def sign_in(client: Client, email: str, password: str = PASSWORD):
    return client.post("/accounts/login/", {"login": email, "password": password})


def signed_in(client: Client) -> bool:
    return "_auth_user_id" in client.session


def google_sign_in(client: Client, user) -> None:
    """A browser session as Google's sign-in leaves it: logged in, with allauth's
    `socialaccount` record of how."""
    client.force_login(user)
    session = client.session
    session["account_authentication_methods"] = [
        {"method": "socialaccount", "at": time.time(), "provider": "google", "uid": "g-1"}]
    session["account_authentication_methods_user"] = str(user.pk)
    session.save()


def google_login_double(email: str) -> Mock:
    """What `pre_social_login` sees for a Google Workspace sign-in with a verified address."""
    sociallogin = Mock()
    sociallogin.account.extra_data = {"email": email, "hd": email.rpartition("@")[2]}
    sociallogin.is_existing = False
    address = Mock(email=email, verified=True)
    sociallogin.email_addresses = [address]
    sociallogin.state = {}
    return sociallogin


def google_admits(email: str) -> bool:
    request = RequestFactory().get("/accounts/google/login/callback/")
    try:
        CustomSocialAccountAdapter().pre_social_login(request, google_login_double(email))
    except ImmediateHttpResponse:
        return False
    return True


# ── one gate, both doors ──────────────────────────────────────────────────


def _allowlisted():
    return "alice@dimagi.com"


def _invited_outside():
    ws = a_workspace("partner")
    invites.create_invite(workspace=ws, email="bob@partner.org", role=WorkspaceMembership.EDITOR,
                          invited_by=a_user())
    return "bob@partner.org"


def _member_outside():
    return "carol@partner.org"


def _uninvited_outside():
    return "eve@partner.org"


@pytest.mark.parametrize("scenario,admitted", [
    (_allowlisted, True), (_invited_outside, True), (_member_outside, True), (_uninvited_outside, False),
])
def test_password_and_google_admit_exactly_the_same_people(scenario, admitted):
    email = scenario()
    user = password_user(email)
    if scenario is _member_outside:
        services.ensure_member(a_workspace("partner"), user, WorkspaceMembership.EDITOR)
    assert google_admits(email) is admitted
    client = Client()
    response = sign_in(client, email)
    assert signed_in(client) is admitted
    if not admitted:
        assert response.status_code == 403
        assert b"no access to Canopy" in response.content


def test_removing_someones_standing_closes_their_next_password_sign_in():
    ws = a_workspace("partner")
    user = password_user("carol@partner.org")
    services.ensure_member(ws, user, WorkspaceMembership.EDITOR)
    c = Client()
    sign_in(c, user.email)
    assert signed_in(c)
    WorkspaceMembership.objects.filter(user=user).delete()
    c2 = Client()
    sign_in(c2, user.email)
    assert not signed_in(c2)


def test_an_inactive_account_is_refused_at_both_doors():
    user = password_user("alice@dimagi.com", active=False)
    c = Client()
    sign_in(c, user.email)
    assert not signed_in(c)
    # Google: allauth's pre_login (which our adapter runs first) answers an inactive user.
    request = RequestFactory().get("/")
    request.session = c.session
    response = CustomAccountAdapter(request).pre_login(
        request, user, email_verification="none", signal_kwargs={"sociallogin": Mock()},
        email=None, signup=False, redirect_url=None)
    assert response is not None


def test_an_agents_login_never_signs_in_with_a_password():
    from apps.agents.models import Agent

    user = password_user("bot@dimagi.com")
    Agent.objects.create(slug="bot", name="Bot", workspace=a_workspace("partner"), user=user)
    c = Client()
    assert sign_in(c, user.email).status_code == 403
    assert not signed_in(c)


# ── the second factor ─────────────────────────────────────────────────────


def test_a_password_session_without_a_second_factor_reaches_only_enrolment():
    user = password_user("alice@dimagi.com")
    c = Client()
    sign_in(c, user.email)
    assert signed_in(c)
    assert session_needs_second_factor(c.session, user)  # what the socket handshake asks too
    page = c.get("/app")
    assert page.status_code == 302 and page["Location"] == "/accounts/2fa/"
    api = c.get("/api/me/")
    assert api.status_code == 403 and api.json()["error"] == "mfa_required"
    assert c.get("/accounts/2fa/").status_code == 200
    assert c.get("/accounts/2fa/totp/activate/").status_code == 200
    assert b"Add a passkey" in c.get("/accounts/2fa/").content  # canopy's one passkey list
    c.post("/accounts/logout/")
    assert not signed_in(c)


# A real commit: allauth announces the new factor on commit, inside the request, as in production.
@pytest.mark.django_db(transaction=True)
def test_enrolling_a_factor_completes_the_session_and_returns_where_it_was_going():
    user = password_user("alice@dimagi.com")
    c = Client()
    sign_in(c, user.email)
    c.get("/w/partner/agents")  # where they were going
    assert c.get("/accounts/2fa/totp/activate/").status_code == 200
    secret = c.session["mfa.totp.secret"]
    c.post("/accounts/2fa/totp/activate/", {"code": totp_code(secret)})
    assert Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).exists()
    assert c.get("/api/me/").status_code == 200
    assert b'href="/w/partner/agents"' in c.get("/accounts/2fa/").content


def test_with_an_authenticator_the_sign_in_needs_its_code():
    user = password_user("alice@dimagi.com", totp=True)
    c = Client()
    response = sign_in(c, user.email)
    assert response.status_code == 302 and response["Location"] == "/accounts/2fa/authenticate/"
    assert not signed_in(c)
    c.post("/accounts/2fa/authenticate/", {"code": "000000" if totp_code() != "000000" else "111111"})
    assert not signed_in(c)
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert signed_in(c)
    assert c.get("/api/me/").status_code == 200


def test_a_recovery_code_signs_in_once():
    user = password_user("alice@dimagi.com", totp=True)
    code = RecoveryCodes.activate(user).get_unused_codes()[0]
    c = Client()
    sign_in(c, user.email)
    c.post("/accounts/2fa/authenticate/", {"code": code})
    assert signed_in(c) and c.get("/api/me/").status_code == 200
    again = Client()
    sign_in(again, user.email)
    again.post("/accounts/2fa/authenticate/", {"code": code})
    assert not signed_in(again)


def test_a_bearer_token_is_untouched_by_the_second_factor_rule():
    from apps.tokens.models import PersonalToken

    user = password_user("alice@dimagi.com")  # a password, no factor
    raw, _ = PersonalToken.create_for_user(user=user, label="cli")
    assert bearer_client(raw).get("/api/me/").status_code == 200


def test_a_google_session_is_not_asked_for_a_second_factor():
    user = password_user("alice@dimagi.com")  # even one that has a password
    c = Client()
    google_sign_in(c, user)
    assert not session_needs_second_factor(c.session, user)
    assert c.get("/api/me/").status_code == 200


@pytest.mark.parametrize("factor", ["totp", "passkey"])
def test_google_sign_in_skips_the_challenge_a_password_sign_in_gets(factor):
    from allauth.account.models import Login

    from apps.common.mfa_enforcement import PasswordSecondFactorStage

    user = password_user("alice@dimagi.com", totp=factor == "totp")
    if factor == "passkey":
        give_passkey(user)
    request = RequestFactory().get("/")
    request.session = Client().session
    google = PasswordSecondFactorStage(Mock(), request, Login(user=user, signal_kwargs={"sociallogin": Mock()}))
    password = PasswordSecondFactorStage(Mock(), request, Login(user=user))
    assert google._should_handle(request) is False
    assert password._should_handle(request) is True


def test_re_authenticating_with_a_password_keeps_a_google_session_googles():
    user = password_user("alice@dimagi.com")
    c = Client()
    google_sign_in(c, user)
    session = c.session
    session["account_authentication_methods"] = [*session["account_authentication_methods"],
                                                 {"method": "password", "at": time.time(), "reauthenticated": True}]
    session.save()
    assert len(c.session["account_authentication_methods"]) == 2
    assert not session_needs_second_factor(c.session, user)


# ── reset ─────────────────────────────────────────────────────────────────


def test_a_reset_never_signs_in_and_the_next_sign_in_still_needs_the_factor():
    user = password_user("alice@dimagi.com", totp=True)
    c = Client()
    mail.outbox.clear()
    c.post("/accounts/password/reset/", {"email": user.email})
    assert len(mail.outbox) == 1
    link = re.search(r"https?://[^/\s]+(/accounts/password/reset/key/\S+/)", mail.outbox[0].body).group(1)
    form_url = c.get(link)["Location"]
    c.post(form_url, {"password1": "a-new-long-password-77", "password2": "a-new-long-password-77"})
    user.refresh_from_db()
    assert user.check_password("a-new-long-password-77")
    assert not signed_in(c)
    response = sign_in(c, user.email, "a-new-long-password-77")
    assert response["Location"] == "/accounts/2fa/authenticate/" and not signed_in(c)


def test_a_reset_answers_the_same_whether_or_not_the_account_exists():
    password_user("alice@dimagi.com")
    mail.outbox.clear()
    known = Client().post("/accounts/password/reset/", {"email": "alice@dimagi.com"})
    unknown = Client().post("/accounts/password/reset/", {"email": "nobody@dimagi.com"})
    assert (known.status_code, known["Location"]) == (unknown.status_code, unknown["Location"])
    assert [m.to for m in mail.outbox] == [["alice@dimagi.com"]]


# ── accounts come from invites ────────────────────────────────────────────


def _invite(email: str):
    return invites.create_invite(workspace=a_workspace("partner"), email=email,
                                 role=WorkspaceMembership.EDITOR, invited_by=a_user())


def test_an_invite_makes_a_password_account_for_its_address_only():
    inv = _invite("new@partner.org")
    c = Client()
    entry = c.get(f"/accounts/invite/{inv.token}/")
    assert entry.status_code == 302 and entry["Location"].startswith("/accounts/signup/")
    assert c.get(entry["Location"]).status_code == 200
    mail.outbox.clear()
    c.post(entry["Location"], {"email": "someone-else@partner.org",  # ignored: the field is fixed
                               "password1": PASSWORD, "password2": PASSWORD})
    user = User.objects.get(email="new@partner.org")
    assert not User.objects.filter(email="someone-else@partner.org").exists()
    assert not signed_in(c)  # not until the mailbox is proved, in this browser
    assert mail.outbox[-1].to == ["new@partner.org"] and mail.outbox[-1].subject.startswith("[Canopy]")
    code = re.search(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b", mail.outbox[-1].body).group(1)
    c.post("/accounts/confirm-email/", {"code": code})
    assert signed_in(c)
    assert EmailAddress.objects.filter(user=user, email="new@partner.org", verified=True).exists()
    # Signed up with a password: held to a second factor like any password sign-in.
    assert c.get("/api/me/").status_code == 403


def test_an_invite_never_sets_a_password_on_an_existing_account():
    google_only = User.objects.create_user("bob", "bob@partner.org")  # no password
    inv = _invite("bob@partner.org")
    c = Client()
    page = c.get(f"/accounts/invite/{inv.token}/")
    assert page.status_code == 200 and b"already exists" in page.content
    # Even a browser that reached the form while the address was free cannot use it now.
    session = c.session
    session["canopy_signup_invite"] = inv.token
    session.save()
    c.post("/accounts/signup/", {"password1": PASSWORD, "password2": PASSWORD})
    google_only.refresh_from_db()
    assert not google_only.has_usable_password()
    assert User.objects.filter(email__iexact="bob@partner.org").count() == 1


def test_signup_is_closed_without_a_live_invite():
    inv = _invite("new@partner.org")
    invites.revoke_invite(invite=inv)
    c = Client()
    assert c.get(f"/accounts/invite/{inv.token}/").status_code == 403
    c.post("/accounts/signup/", {"email": "new@partner.org", "password1": PASSWORD, "password2": PASSWORD})
    assert not User.objects.filter(email="new@partner.org").exists()


def test_an_allowlisted_address_is_sent_to_google_not_given_a_password_account(settings):
    # Google sign-in configured, as in every deployment (`auth_domains.must_sign_in_with_google`).
    settings.SOCIALACCOUNT_PROVIDERS = {"google": {**settings.SOCIALACCOUNT_PROVIDERS["google"],
                                                   "APP": {"client_id": "c", "secret": "s", "key": ""}}}
    inv = _invite("newhire@dimagi.com")
    page = Client().get(f"/accounts/invite/{inv.token}/")
    assert page.status_code == 200 and b"Continue with Google" in page.content
    assert "canopy_signup_invite" not in Client().session


def test_adding_a_password_needs_a_second_factor_first():
    user = User.objects.create_user("alice", "alice@dimagi.com")  # Google only
    c = Client()
    google_sign_in(c, user)
    response = c.get("/accounts/password/set/")
    assert response.status_code == 302 and response["Location"] == "/accounts/2fa/"
    TOTP.activate(user, SECRET)
    assert c.get("/accounts/password/set/").status_code == 200  # fresh Google sign-in: no re-auth


def test_a_stale_google_session_re_authenticates_with_google_to_change_its_factors():
    user = User.objects.create_user("alice", "alice@dimagi.com")
    user.socialaccount_set.create(provider="google", uid="g-1")
    c = Client()
    google_sign_in(c, user)
    session = c.session
    session["account_authentication_methods"] = [{"method": "socialaccount", "at": time.time() - 3600}]
    session.save()
    response = c.get("/accounts/2fa/totp/activate/")
    assert response.status_code == 302
    assert response["Location"].startswith("/accounts/reauthenticate/google/?next=")
    assert c.get(response["Location"])["Location"].startswith("/accounts/google/login/?process=login")


# ── the sign-in page and the stored passwords before it ───────────────────


def test_the_sign_in_page_offers_both_doors():
    html = Client().get("/accounts/login/?next=/app").content.decode()
    assert 'href="/accounts/google/login/?next=/app"' in html.replace("%2F", "/")
    assert 'name="password"' in html and 'name="login"' in html
    assert "/accounts/signup/" not in html


def test_passwords_stored_before_password_sign_in_are_retired():
    from importlib import import_module

    from django.apps import apps

    migration = import_module("apps.common.migrations.0001_retire_stored_passwords")
    old = User.objects.create_user("root", "root@dimagi.com", "set-by-createsuperuser")
    none = User.objects.create_user("g", "g@dimagi.com")
    migration.retire_stored_passwords(apps, None)
    old.refresh_from_db()
    none.refresh_from_db()
    assert not old.has_usable_password() and not none.has_usable_password()


def test_google_never_inherits_a_password_whose_mailbox_was_never_proved():
    squatted = User.objects.create_user("x", "newhire@dimagi.com", "someone-elses-password")
    EmailAddress.objects.create(user=squatted, email="newhire@dimagi.com", verified=False, primary=True)
    sociallogin = google_login_double("newhire@dimagi.com")
    CustomSocialAccountAdapter._connect_jit_identity(RequestFactory().get("/"), sociallogin,
                                                     "newhire@dimagi.com")
    squatted.refresh_from_db()
    assert not squatted.has_usable_password()
    sociallogin.connect.assert_called_once()


def test_the_settings_that_hold_the_line():
    from django.conf import settings

    assert settings.ACCOUNT_LOGIN_ON_PASSWORD_RESET is False
    assert settings.ACCOUNT_EMAIL_VERIFICATION == "mandatory"
    assert settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED is True
    assert "code" not in settings.ACCOUNT_REAUTHENTICATION_METHODS
    assert settings.MFA_TRUST_ENABLED is False and settings.MFA_PASSKEY_LOGIN_ENABLED is False
    assert "totp" in settings.MFA_SUPPORTED_TYPES and "recovery_codes" in settings.MFA_SUPPORTED_TYPES


# ── a password always keeps a factor behind it ────────────────────────────


def _signed_in_with_totp(client: Client, user) -> None:
    sign_in(client, user.email)
    client.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert signed_in(client) and not session_needs_second_factor(client.session, user)


def test_a_password_account_cannot_deactivate_its_only_authenticator():
    from apps.passkeys.second_factor import CanopyMFAAdapter

    user = password_user("pat@dimagi.com", totp=True)
    totp = Authenticator.objects.get(user=user, type=Authenticator.Type.TOTP)
    assert CanopyMFAAdapter().can_delete_authenticator(totp) is False
    # With a passkey too, the authenticator app may go.
    give_passkey(user)
    assert CanopyMFAAdapter().can_delete_authenticator(totp) is True
    Passkey.objects.filter(user=user).delete()
    # Without a password (a Google-only account), the last factor may go.
    user.set_unusable_password()
    user.save()
    totp = Authenticator.objects.get(pk=totp.pk)  # its cached `user` predates the change
    assert CanopyMFAAdapter().can_delete_authenticator(totp) is True


def test_the_deactivate_page_refuses_the_last_factor_of_a_password_account():
    user = password_user("pat@dimagi.com", totp=True)
    client = Client()
    _signed_in_with_totp(client, user)
    client.post("/accounts/2fa/totp/deactivate/", {})
    assert Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP).exists()


def test_allauths_own_webauthn_registry_is_off():
    """One passkey list: canopy's (apps/passkeys). allauth's WebAuthn pages do not exist."""
    from django.conf import settings

    assert "webauthn" not in settings.MFA_SUPPORTED_TYPES
    user = password_user("pat@dimagi.com", totp=True)
    client = Client()
    _signed_in_with_totp(client, user)
    assert client.get("/accounts/2fa/webauthn/").status_code == 404
    assert client.get("/accounts/2fa/webauthn/add/").status_code == 404


# ── a passkey (canopy's one list) is a second factor ──────────────────────


def test_a_password_user_with_only_a_passkey_is_challenged_and_answers_with_it():
    user = password_user("alice@dimagi.com")
    device = give_passkey(user)
    c = Client()
    response = sign_in(c, user.email)
    assert response.status_code == 302 and response["Location"] == "/accounts/2fa/authenticate/"
    assert not signed_in(c)
    page = c.get("/accounts/2fa/authenticate/")
    assert page.status_code == 200 and b'name="code"' not in page.content  # no app to ask a code of
    # Someone else's passkey, however good its signature, is not this person's factor.
    stranger = SoftAuthenticator()
    c.post("/accounts/2fa/authenticate/",
           {"passkey_credential": json.dumps(stranger.get(passkey_options(c.get("/accounts/2fa/authenticate/"))))})
    assert not signed_in(c)
    answer_with_passkey(c, device)
    assert signed_in(c) and not session_needs_second_factor(c.session, user)
    assert c.get("/api/me/").status_code == 200
    assert Passkey.objects.get(user=user).last_used_at is not None


def test_a_user_with_an_app_and_a_passkey_may_answer_with_either():
    user = password_user("alice@dimagi.com", totp=True)
    device = give_passkey(user)
    by_code, by_passkey = Client(), Client()
    sign_in(by_code, user.email)
    page = by_code.get("/accounts/2fa/authenticate/")
    assert b'name="code"' in page.content and b'id="passkey-options"' in page.content
    by_code.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    assert signed_in(by_code) and by_code.get("/api/me/").status_code == 200
    sign_in(by_passkey, user.email)
    answer_with_passkey(by_passkey, device)
    assert signed_in(by_passkey) and by_passkey.get("/api/me/").status_code == 200


def test_enrolling_a_passkey_from_an_unfinished_session_completes_it():
    user = password_user("alice@dimagi.com")
    c = Client()
    sign_in(c, user.email)
    assert session_needs_second_factor(c.session, user)
    begin = c.post("/api/passkeys/register/begin")
    assert begin.status_code == 200, begin.content
    device = SoftAuthenticator()
    finish = c.post("/api/passkeys/register/finish", content_type="application/json",
                    data={"credential": device.create(begin.json()["options"]), "label": "MacBook"})
    assert finish.status_code == 201, finish.content
    assert not session_needs_second_factor(c.session, user)
    assert c.get("/api/me/").status_code == 200
    # And the next sign-in is challenged for it.
    again = Client()
    assert sign_in(again, user.email)["Location"] == "/accounts/2fa/authenticate/"
    answer_with_passkey(again, device)
    assert signed_in(again)


def test_an_unfinished_session_reaches_only_the_two_passkey_registration_calls():
    user = password_user("alice@dimagi.com")
    keep = give_passkey(User.objects.create_user("bob", "bob@dimagi.com"))
    c = Client()
    sign_in(c, user.email)
    refused = [
        c.get("/api/passkeys/"),
        c.get("/api/passkeys/step-up"),
        c.post("/api/passkeys/step-up/begin"),
        c.post("/api/passkeys/step-up/finish", content_type="application/json", data={"credential": {}}),
        c.delete(f"/api/passkeys/{Passkey.objects.get(credential_id=keep.id).pk}"),
        c.get("/api/vault/keyset"),
        c.get("/api/me/"),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert all(r.json()["error"] == "mfa_required" for r in refused)
    assert c.post("/api/passkeys/register/begin").status_code == 200
    assert c.get("/app")["Location"] == "/accounts/2fa/"


def test_the_two_factor_page_lists_the_same_passkeys_as_settings():
    user = password_user("alice@dimagi.com", totp=True)
    give_passkey(user, label="Work laptop")
    client = Client()
    _signed_in_with_totp(client, user)
    html = client.get("/accounts/2fa/").content.decode()
    assert "Passkeys (Touch ID, Face ID, security key) — used to sign in and to confirm sensitive actions." in html
    assert "Work laptop" in html and 'href="/settings#passkeys"' in html
    assert "Security Keys" not in html  # allauth's separate list is gone


def test_a_passkey_counts_as_the_factor_a_password_needs():
    user = User.objects.create_user("alice", "alice@dimagi.com")  # Google only
    c = Client()
    google_sign_in(c, user)
    assert c.get("/accounts/password/set/")["Location"] == "/accounts/2fa/"
    give_passkey(user)
    assert c.get("/accounts/password/set/").status_code == 200


def test_a_password_account_cannot_delete_its_last_passkey():
    user = password_user("pat@dimagi.com")
    device = give_passkey(user)
    client = Client()
    sign_in(client, user.email)
    answer_with_passkey(client, device)
    grant_step_up(client)
    passkey = Passkey.objects.get(user=user)
    refused = client.delete(f"/api/passkeys/{passkey.pk}")
    assert refused.status_code == 409 and refused.json()["error"] == "last_second_factor"
    assert "only second factor" in refused.json()["detail"]
    assert Passkey.objects.filter(pk=passkey.pk).exists()
    # With an authenticator app too, the passkey may go.
    TOTP.activate(user, SECRET)
    assert client.delete(f"/api/passkeys/{passkey.pk}").status_code == 204


def test_a_google_only_account_may_delete_its_last_passkey():
    user = User.objects.create_user("alice", "alice@dimagi.com")  # no password
    give_passkey(user)
    c = Client()
    google_sign_in(c, user)
    grant_step_up(c)
    assert c.delete(f"/api/passkeys/{Passkey.objects.get(user=user).pk}").status_code == 204


def test_a_google_session_registering_a_passkey_records_no_second_factor():
    """Only an unfinished password session is completed by a registration; a Google one
    gains no fresh "mfa" record (which would count as a re-authentication)."""
    user = User.objects.create_user("alice", "alice@dimagi.com")
    c = Client()
    google_sign_in(c, user)
    begin = c.post("/api/passkeys/register/begin")
    c.post("/api/passkeys/register/finish", content_type="application/json",
           data={"credential": SoftAuthenticator().create(begin.json()["options"])})
    assert Passkey.objects.filter(user=user).exists()
    assert [r["method"] for r in c.session["account_authentication_methods"]] == ["socialaccount"]


# ── recovery codes back up either factor, and are never one alone ─────────


def _codes(user) -> list[str]:
    return Authenticator.objects.get(user=user, type=Authenticator.Type.RECOVERY_CODES).wrap().get_unused_codes()


def test_a_passkey_only_person_can_make_recovery_codes_and_sign_in_with_one_once():
    user = password_user("alice@dimagi.com")
    device = give_passkey(user)
    c = Client()
    sign_in(c, user.email)
    answer_with_passkey(c, device)
    assert b'href="/accounts/2fa/recovery-codes/generate/"' in c.get("/accounts/2fa/").content
    made = c.post("/accounts/2fa/recovery-codes/generate/", {})
    assert made.status_code == 302 and made["Location"] == "/accounts/2fa/recovery-codes/", made.content[:300]
    code = _codes(user)[0]
    # The challenge now takes a code too — and that code signs in in place of the passkey, once.
    by_code = Client()
    sign_in(by_code, user.email)
    page = by_code.get("/accounts/2fa/authenticate/")
    assert b'name="code"' in page.content and b"recovery codes" in page.content
    by_code.post("/accounts/2fa/authenticate/", {"code": code})
    assert signed_in(by_code) and by_code.get("/api/me/").status_code == 200
    again = Client()
    sign_in(again, user.email)
    again.post("/accounts/2fa/authenticate/", {"code": code})
    assert not signed_in(again)


def test_recovery_codes_alone_are_no_second_factor():
    from apps.passkeys.second_factor import CanopyMFAAdapter, GenerateRecoveryCodesForm

    user = password_user("alice@dimagi.com")
    RecoveryCodes.activate(user)
    adapter = CanopyMFAAdapter()
    assert adapter.is_mfa_enabled(user) is False and adapter.has_second_factor(user) is False
    assert GenerateRecoveryCodesForm(user=user, data={}).is_valid() is False
    # Not challenged for them, and the session that signs in still has to enrol.
    c = Client()
    assert sign_in(c, user.email)["Location"] != "/accounts/2fa/authenticate/"
    assert session_needs_second_factor(c.session, user)
    assert c.get("/api/me/").status_code == 403
    # Nor do they keep the last real factor deletable.
    give_passkey(user)
    assert adapter.is_mfa_enabled(user) is True
    passkey = Passkey.objects.get(user=user)
    from apps.passkeys.second_factor import is_last_passkey_factor_of_password_account

    assert is_last_passkey_factor_of_password_account(passkey)
    # Nor satisfy the factor a new password needs.
    google_only = User.objects.create_user("bob", "bob@dimagi.com")
    RecoveryCodes.activate(google_only)
    g = Client()
    google_sign_in(g, google_only)
    assert g.get("/accounts/password/set/")["Location"] == "/accounts/2fa/"


def test_an_unfinished_session_can_neither_make_nor_read_recovery_codes():
    """A session that proved only the password must not mint itself a second factor —
    not even after the person adds a passkey elsewhere."""
    user = password_user("alice@dimagi.com")
    c = Client()
    sign_in(c, user.email)
    give_passkey(user)  # added in another browser since
    for path in ("/accounts/2fa/recovery-codes/generate/", "/accounts/2fa/recovery-codes/",
                 "/accounts/2fa/recovery-codes/download/"):
        assert c.get(path)["Location"] == "/accounts/2fa/", path
    assert c.post("/accounts/2fa/recovery-codes/generate/", {})["Location"] == "/accounts/2fa/"
    assert not Authenticator.objects.filter(user=user).exists()


def test_deactivating_the_app_keeps_the_recovery_codes_a_passkey_still_needs():
    user = password_user("pat@dimagi.com", totp=True)
    RecoveryCodes.activate(user)
    give_passkey(user)
    client = Client()
    _signed_in_with_totp(client, user)
    client.post("/accounts/2fa/totp/deactivate/", {})
    assert list(Authenticator.objects.filter(user=user).values_list("type", flat=True)) == [
        Authenticator.Type.RECOVERY_CODES]


def test_deleting_the_last_passkey_takes_its_seal_and_the_codes_left_with_no_factor():
    from apps.passkeys.models import UserVaultKeyset

    user = User.objects.create_user("alice", "alice@dimagi.com")  # Google only: may delete its last
    give_passkey(user)
    passkey = Passkey.objects.get(user=user)
    other = {"alg": "2skd", "kdf": "pbkdf2-sha256", "i": 650000, "s": "s", "n": "n", "ct": "c"}
    UserVaultKeyset.objects.create(user=user, public_jwk={"kty": "EC"}, seals=[
        {"alg": "prf", "cred": passkey.credential_id, "s": "s", "n": "n", "ct": "c"}, other])
    RecoveryCodes.activate(user)
    c = Client()
    google_sign_in(c, user)
    grant_step_up(c)
    assert c.delete(f"/api/passkeys/{passkey.pk}").status_code == 204
    assert UserVaultKeyset.objects.get(user=user).seals == [other]
    assert not Authenticator.objects.filter(user=user).exists()
