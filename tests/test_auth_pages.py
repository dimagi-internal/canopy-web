"""The sign-in pages: one frame, labelled fields with the right keyboard and autofill hints,
Google's button first, and no aria reference to an element that is not on the page.

`templates/allauth/layouts/base.html` (the frame), `templates/allauth/_field.html` and
`apps/common/templatetags/auth_ui.py` (inputs), `templates/account/login.html`. Each test
names one rule a person (or their password manager, or their screen reader) relies on.
"""
from __future__ import annotations

import re
import time

import pytest
from allauth.account.forms import default_token_generator
from allauth.account.utils import user_pk_to_url_str
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client

from apps.passkeys.models import Passkey
from apps.passkeys.testing import SoftAuthenticator
from apps.workspaces import invites, services
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_user, a_workspace
from tests.fixtures.password_login import google_sign_in, password_user, sign_in, totp_code

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_allowlist", "_fresh_rate_limits")]
User = get_user_model()


@pytest.fixture()
def _allowlist(settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = "dimagi.com"


@pytest.fixture()
def _fresh_rate_limits():
    cache.clear()
    yield
    cache.clear()


def tag(html: str, name: str) -> str:
    """The `<input>` whose name is `name`."""
    found = re.search(rf'<input[^>]*\bname="{name}"[^>]*>', html)
    assert found, f"no input named {name}"
    return found.group(0)


def dangling_references(html: str) -> list[str]:
    """ids that aria-describedby / aria-controls / label[for] name and the page lacks."""
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    named = re.findall(r'\baria-(?:describedby|controls|labelledby)="([^"]+)"', html)
    named += re.findall(r'<label[^>]*\bfor="([^"]+)"', html)
    return [ref for refs in named for ref in refs.split() if ref not in ids]


def outside_member(email: str = "anne@partner.org", **kwargs):
    user = password_user(email, **kwargs)
    services.ensure_member(a_workspace("partner"), user, WorkspaceMembership.EDITOR)
    return user


def every_page() -> dict[str, str]:
    """Each sign-in page, in a state a person really reaches it in."""
    pages = {}
    pages["login"] = Client().get("/accounts/login/").content.decode()
    pages["login, refused"] = Client().post(
        "/accounts/login/", {"login": "nobody@partner.org", "password": "wrong-password-1"}).content.decode()
    pages["reset"] = Client().get("/accounts/password/reset/").content.decode()
    anne = outside_member(totp=True)
    c = Client()
    key = f"{user_pk_to_url_str(anne)}-{default_token_generator.make_token(anne)}"
    form_url = c.get(f"/accounts/password/reset/key/{key}/")["Location"]
    pages["new password"] = c.get(form_url).content.decode()
    pages["new password, refused"] = c.post(form_url, {"password1": "short", "password2": "x"}).content.decode()
    inv = invites.create_invite(workspace=a_workspace("partner"), email="new@partner.org",
                                role=WorkspaceMembership.EDITOR, invited_by=a_user())
    c = Client()
    pages["invite signup"] = c.get(c.get(f"/accounts/invite/{inv.token}/")["Location"]).content.decode()
    c.post("/accounts/signup/", {"email": "new@partner.org", "password1": "a-long-new-password-77",
                                 "password2": "a-long-new-password-77"})
    pages["email code"] = c.get("/accounts/confirm-email/").content.decode()
    c = Client()
    sign_in(c, anne.email)
    pages["second factor"] = c.get("/accounts/2fa/authenticate/").content.decode()
    c.post("/accounts/2fa/authenticate/", {"code": totp_code()})
    pages["two-factor page"] = c.get("/accounts/2fa/").content.decode()
    pages["sign out"] = c.get("/accounts/logout/").content.decode()
    session = c.session
    session["account_authentication_methods"] = [{"method": "password", "at": time.time() - 7200}]
    session.save()
    pages["re-authenticate"] = c.get("/accounts/reauthenticate/").content.decode()
    gina = User.objects.create_user("gina", "gina@dimagi.com")
    c = Client()
    google_sign_in(c, gina)
    pages["authenticator setup"] = c.get("/accounts/2fa/totp/activate/").content.decode()
    return pages


def test_every_sign_in_page_is_in_the_one_frame_and_names_only_what_it_has():
    for name, html in every_page().items():
        assert 'class="brand"' in html and "<svg" in html, name  # canopy's mark, one frame
        assert html.count("<h1") == 1, name  # one heading
        assert dangling_references(html) == [], name


def test_the_sign_in_page_puts_google_first_as_googles_own_button():
    html = Client().get("/accounts/login/?next=/app").content.decode()
    google = html.index('data-testid="google-sign-in"')
    assert google < html.index('data-testid="password-sign-in"')
    assert 'class="btn-google"' in html and 'fill="#4285F4"' in html  # the four-colour G, inline
    assert "Continue with Google" in html and "Dimagi staff: use your Dimagi Google account." in html
    assert 'class="divider"' in html and ">or<" in html
    assert "No account? You’ll need an invite from a workspace admin." in html
    # Plain words: no jargon, and the second factor is news only once it is asked for.
    assert "second factor" not in html and "Organisation addresses" not in html
    assert html.count("Canopy</span>") == 1 and "Sign in to Canopy" not in html


def test_the_sign_in_fields_carry_what_a_password_manager_and_a_phone_read():
    html = Client().get("/accounts/login/").content.decode()
    email, password = tag(html, "login"), tag(html, "password")
    for attr in ('type="email"', 'autocomplete="username"', 'inputmode="email"', 'autocapitalize="off"',
                 'spellcheck="false"', "required"):
        assert attr in email, attr
    assert 'autocomplete="current-password"' in password and 'type="password"' in password
    assert "placeholder" not in email and "placeholder" not in password  # a label, not a placeholder
    assert "aria-describedby" not in password  # it pointed at a help text the page never had
    assert re.search(r'<label for="id_login">Email</label>', html)
    toggle = re.search(r'<button[^>]*data-pw-toggle[^>]*>', html).group(0)
    assert 'type="button"' in toggle and 'aria-controls="id_password"' in toggle
    assert 'aria-pressed="false"' in toggle and 'aria-label="Show password"' in toggle
    forgot = html.index("Forgot password?")
    assert html.index('name="password"') < forgot < html.index('type="submit"')  # after the field
    assert 'data-busy-label="Signing in…"' in html  # the button says it is working


def test_a_refused_sign_in_says_why_above_the_form_and_announces_it():
    html = Client().post("/accounts/login/", {"login": "nobody@partner.org",
                                              "password": "wrong-password-1"}).content.decode()
    alert = re.search(r'<div class="alert" role="alert">.*?</div>', html, re.S)
    assert alert and "password you specified are not correct" in alert.group(0)
    assert html.index('role="alert"') < html.index('name="login"')


def test_a_field_error_is_tied_to_its_input():
    anne = outside_member(totp=True)
    c = Client()
    key = f"{user_pk_to_url_str(anne)}-{default_token_generator.make_token(anne)}"
    form_url = c.get(f"/accounts/password/reset/key/{key}/")["Location"]
    html = c.post(form_url, {"password1": "short", "password2": "x"}).content.decode()
    field = tag(html, "password1")
    assert 'aria-invalid="true"' in field
    assert 'aria-describedby="id_password1_helptext id_password1_error"' in field
    assert 'id="id_password1_error"' in html and 'autocomplete="new-password"' in field


def test_the_authenticator_setup_takes_six_digits_and_offers_the_key_to_copy():
    gina = User.objects.create_user("gina", "gina@dimagi.com")
    c = Client()
    google_sign_in(c, gina)
    html = c.get("/accounts/2fa/totp/activate/").content.decode()
    code = tag(html, "code")
    for attr in ('autocomplete="one-time-code"', 'inputmode="numeric"', 'pattern="[0-9]*"', 'maxlength="6"'):
        assert attr in code, attr
    assert 'class="qr"' in html and 'alt="QR code for your authenticator app"' in html
    secret = re.search(r'<code id="totp-secret" data-value="([A-Z2-7]+)"', html)
    assert secret and 'data-copy="totp-secret"' in html


def test_the_second_factor_box_takes_an_app_code_or_an_8_digit_recovery_code():
    user = outside_member(totp=True)
    device = SoftAuthenticator()
    Passkey.objects.create(user=user, credential_id=device.id, public_key=device._cose_public_key(), label="Mac")
    c = Client()
    sign_in(c, user.email)
    html = c.get("/accounts/2fa/authenticate/").content.decode()
    code = tag(html, "code")
    assert 'inputmode="numeric"' in code and 'maxlength="8"' in code and 'autocomplete="one-time-code"' in code
    # With a passkey, it is the primary way through; the code form is the alternative.
    assert html.index('data-testid="mfa-use-passkey"') < html.index('name="code"')
    assert re.search(r'<button type="button" id="use-passkey" class="btn btn-primary"', html)


def test_an_emailed_code_is_letters_so_no_number_pad():
    inv = invites.create_invite(workspace=a_workspace("partner"), email="new@partner.org",
                                role=WorkspaceMembership.EDITOR, invited_by=a_user())
    c = Client()
    c.get(f"/accounts/invite/{inv.token}/")
    c.post("/accounts/signup/", {"email": "new@partner.org", "password1": "a-long-new-password-77",
                                 "password2": "a-long-new-password-77"})
    code = tag(c.get("/accounts/confirm-email/").content.decode(), "code")
    assert 'autocomplete="one-time-code"' in code and "inputmode" not in code


def test_allauths_stock_pages_get_canopys_buttons():
    """A page canopy has not rewritten still renders through canopy's elements."""
    from django.template.loader import render_to_string

    html = render_to_string("account/account_inactive.html", {})
    assert 'class="brand"' in html and "<h1>" in html
    button = render_to_string("allauth/elements/button.html", {"attrs": {"type": "submit"}, "slots": {}})
    assert 'class="btn btn-primary"' in button
    danger = render_to_string("allauth/elements/button.html",
                              {"attrs": {"type": "submit", "tags": ["danger"]}, "slots": {}})
    assert "btn-danger" in danger
