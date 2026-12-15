"""Local signup is closed to everyone without a live invite.

allauth's URLconf is mounted whole, which ships an OPEN /accounts/signup/ by
default. Open, it would let a stranger register ANY address (including one at an
allowlisted domain) with a password of their choosing. It opens only to a browser
that came through a live invite's password-account link, for that invite's address
(apps/common/password_auth.py; tests/test_password_login.py covers that path).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

pytestmark = pytest.mark.django_db


def test_signup_page_offers_no_form():
    # allauth renders its "signup closed" template with a 200, so assert on the
    # thing that matters: no credential form is offered.
    html = Client().get("/accounts/signup/").content.decode()
    for field in ('name="password1"', 'name="password2"', 'name="username"'):
        assert field not in html, f"signup form still exposes {field}"


def test_signup_post_creates_no_user():
    User = get_user_model()
    before = User.objects.count()
    Client().post(
        "/accounts/signup/",
        data={
            "username": "intruder",
            "email": "intruder@dimagi.com",
            "password1": "hunter2-hunter2",
            "password2": "hunter2-hunter2",
        },
    )
    assert User.objects.count() == before
    assert not User.objects.filter(email__iexact="intruder@dimagi.com").exists()


def test_account_adapter_reports_signup_closed():
    from allauth.account.adapter import get_adapter

    assert get_adapter().is_open_for_signup(None) is False
