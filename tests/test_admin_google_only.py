"""The Django admin opens only to a staff person in a COMPLETE browser session
(`apps/common/admin_access.py`): Google, or a password with its second factor. Its own
password form is gone, and a password alone never opens it."""
from __future__ import annotations

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth import get_user_model
from django.test import Client

from tests.token_helpers import bearer_client
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
User = get_user_model()


@built_once
def superuser():
    return User.objects.create_superuser("root", "root@dimagi.com", "a-real-password")


def test_the_admin_login_form_is_gone(superuser):
    c = Client()
    r = c.get("/admin/login/?next=/admin/")
    assert r.status_code == 302 and r["Location"].startswith("/accounts/login/")
    # Posting the password the form used to take signs nobody in.
    r = c.post("/admin/login/?next=/admin/", {"username": "root", "password": "a-real-password"})
    assert r.status_code == 302 and r["Location"].startswith("/accounts/login/")
    assert c.get("/admin/").status_code == 302
    assert "_auth_user_id" not in c.session


def test_a_password_without_a_second_factor_does_not_open_the_admin(superuser):
    from allauth.account.models import EmailAddress

    EmailAddress.objects.create(user=superuser, email="root@dimagi.com", verified=True, primary=True)
    c = Client()
    c.post("/accounts/login/", {"login": "root@dimagi.com", "password": "a-real-password"})
    assert "_auth_user_id" in c.session  # signed in…
    r = c.get("/admin/")
    assert r.status_code == 302 and r["Location"] == "/accounts/2fa/"  # …but only to enrol
    assert not Authenticator.objects.filter(user=superuser).exists()


def test_a_staff_browser_session_opens_the_admin(superuser):
    c = Client()
    c.force_login(superuser)
    assert c.get("/admin/").status_code == 200
    r = c.get("/admin/login/?next=/admin/auth/user/")
    assert r.status_code == 302 and r["Location"] == "/admin/auth/user/"


def test_a_non_staff_person_is_refused_without_a_loop(db):
    c = Client()
    c.force_login(User.objects.create_user("pat", "pat@dimagi.com"))
    assert c.get("/admin/").status_code == 302                     # to admin:login
    assert c.get("/admin/login/?next=/admin/").status_code == 403


def test_a_superusers_token_does_not_open_the_admin(superuser):
    from apps.tokens.models import PersonalToken

    raw, _ = PersonalToken.create_for_user(user=superuser, label="t")
    assert bearer_client(raw).get("/admin/").status_code != 200


def test_the_login_never_redirects_off_site(superuser):
    c = Client()
    c.force_login(superuser)
    r = c.get("/admin/login/?next=https://evil.example/")
    assert r.status_code == 302 and r["Location"] == "/admin/"


def test_an_admin_can_reset_a_locked_out_persons_second_factor(superuser):
    """Lost the authenticator AND the recovery codes: staff remove the person's
    authenticators in the admin (allauth.mfa's own `Authenticator` admin); their next
    password sign-in enrols a new one."""
    from allauth.mfa.totp.internal.auth import TOTP

    person = User.objects.create_user("pw", "pw@partner.org", "pw-long-enough-123")
    TOTP.activate(person, "JBSWY3DPEHPK3PXP")
    authenticator = Authenticator.objects.get(user=person)
    c = Client()
    c.force_login(superuser)
    page = c.get(f"/admin/mfa/authenticator/{authenticator.pk}/delete/")
    assert page.status_code == 200
    c.post(f"/admin/mfa/authenticator/{authenticator.pk}/delete/", {"post": "yes"})
    assert not Authenticator.objects.filter(user=person).exists()
