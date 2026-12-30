"""Password sign-in helpers shared by the password and allowlisted-domain suites
(`tests/test_password_login.py`, `tests/test_allowlisted_domains_google_only.py`)."""
from __future__ import annotations

import time
from unittest.mock import Mock

from allauth.account.models import EmailAddress
from allauth.mfa.totp.internal.auth import TOTP, format_hotp_value, hotp_value, yield_hotp_counters_from_time
from django.contrib.auth import get_user_model
from django.test import Client

PASSWORD = "correct-horse-battery-staple-9"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def password_user(email: str, *, active: bool = True, totp: bool = False):
    user = get_user_model().objects.create_user(username=email, email=email, password=PASSWORD, is_active=active)
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    if totp:
        TOTP.activate(user, SECRET)
    return user


def totp_code(secret: str = SECRET) -> str:
    """The code for this moment: the middle one of those accepted (`MFA_TOTP_TOLERANCE` in the test settings)."""
    accepted = list(yield_hotp_counters_from_time())
    return format_hotp_value(hotp_value(secret, accepted[len(accepted) // 2]))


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
