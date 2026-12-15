"""allauth's mail is an allowlist (`auth_adapter._SENT_MAIL`).

A password-reset POST mints a working link to whoever holds the inbox, so it goes only
to an account that already HAS a password: a Google-only account never gets a password
through its inbox (that would be a door that skips Google). An address with no account
gets nothing — canopy never mails an arbitrary address ("unknown account" notices would
let anyone make canopy mail anyone from its SES domain).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("address", ["known@dimagi.com", "stranger@example.org"])
def test_password_reset_sends_nothing_without_a_password(address):
    user = get_user_model().objects.create(username="known", email="known@dimagi.com")
    user.set_unusable_password()
    user.save()
    mail.outbox.clear()

    Client().post("/accounts/password/reset/", data={"email": address})

    assert mail.outbox == []


def test_an_unlisted_allauth_message_fails_closed():
    from allauth.account.adapter import get_adapter

    mail.outbox.clear()
    get_adapter().send_mail("account/email/unknown_account", "anyone@example.org", {})
    get_adapter().send_mail("account/email/account_already_exists", "anyone@example.org", {})
    assert mail.outbox == []
