"""A sign-in code a test makes is still good when its 30 seconds end before the request that carries it.

Without this, any test that signs in with a code fails when it happens to run across the change, and the merge
queue drops whatever pull request it was testing.
"""
import time

import pytest
from django.test import Client

from tests.fixtures.password_login import password_user, sign_in, signed_in, totp_code


@pytest.mark.django_db
def test_a_code_made_in_the_last_moment_of_its_window_still_signs_in(monkeypatch):
    password_user("late@dimagi.com", totp=True)
    c = Client()
    sign_in(c, "late@dimagi.com")
    start = (int(time.time()) // 30 + 1) * 30
    monkeypatch.setattr("allauth.mfa.totp.internal.auth.time.time", lambda: start + 29.9)
    code = totp_code()
    monkeypatch.setattr("allauth.mfa.totp.internal.auth.time.time", lambda: start + 30.1)
    c.post("/accounts/2fa/authenticate/", {"code": code})
    assert signed_in(c)


def test_only_the_tests_allow_a_late_code():
    from config.settings import base

    assert not hasattr(base, "MFA_TOTP_TOLERANCE")
