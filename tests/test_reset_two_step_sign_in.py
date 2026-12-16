"""Staff reset a locked-out person's two-step sign-in from the admin (`apps/passkeys/admin.py`):
every factor goes — the authenticator app, the recovery codes, every passkey, each passkey by
`services.remove_passkey` so its vault seal goes too — after a confirmation that says what is
lost, recorded in the settings audit; and only a complete staff session can do it."""
from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client

from apps.common.mfa_enforcement import session_needs_second_factor
from apps.events.models import SettingChange
from apps.passkeys import services
from apps.passkeys.models import Passkey, UserVaultKeyset
from apps.passkeys.testing import SoftAuthenticator

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_allowlist", "_fresh_rate_limits")]
User = get_user_model()
PASSWORD = "correct-horse-battery-staple-9"
SKD_SEAL = {"alg": "2skd", "kdf": "pbkdf2-sha256", "i": 650000, "s": "s", "n": "n", "ct": "c"}
USERS = "/admin/auth/user/"


@pytest.fixture()
def _allowlist(settings):
    settings.AUTH_ALLOWED_EMAIL_DOMAIN = "dimagi.com"


@pytest.fixture()
def _fresh_rate_limits():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture()
def staff():
    c = Client()
    c.force_login(User.objects.create_superuser("root", "root@dimagi.com", "a-real-password-1"))
    return c


def locked_out(email: str = "pat@dimagi.com", *, other_seals=()):
    """A password account with every kind of factor: an app, recovery codes, two passkeys
    (one sealing their vault key)."""
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    TOTP.activate(user, "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    RecoveryCodes.activate(user)
    keys = [SoftAuthenticator(), SoftAuthenticator()]
    for device, label in zip(keys, ("Laptop", "Phone"), strict=True):
        Passkey.objects.create(user=user, credential_id=device.id, public_key=device._cose_public_key(), label=label)
    UserVaultKeyset.objects.create(user=user, public_jwk={"kty": "EC"}, seals=[
        {"alg": "prf", "cred": keys[0].id, "s": "s", "n": "n", "ct": "c"}, *other_seals])
    return user


def reset(client: Client, user, *, confirm: bool):
    data = {"action": "reset_two_step_sign_in", "_selected_action": [user.pk]}
    if confirm:
        data["post"] = "yes"
    return client.post(USERS, data)


def test_the_admin_asks_first_and_says_what_is_lost(staff):
    user = locked_out()
    page = reset(staff, user, confirm=False)
    assert page.status_code == 200
    html = page.content.decode()
    assert "pat@dimagi.com" in html and "authenticator app" in html and "2 passkeys (Laptop, Phone)" in html
    assert 'data-testid="reset-vault-key-lost"' in html and "Their vault key will be lost." in html
    # Asking removed nothing.
    assert Authenticator.objects.filter(user=user).count() == 2 and Passkey.objects.filter(user=user).count() == 2


def test_a_vault_key_with_another_seal_is_not_called_lost(staff):
    html = reset(staff, locked_out(other_seals=[SKD_SEAL]), confirm=False).content.decode()
    assert 'data-testid="reset-vault-key-lost"' not in html and 'data-testid="reset-vault-key-kept"' in html


def test_the_reset_removes_every_factor_through_the_passkey_service_and_is_audited(staff, monkeypatch):
    user = locked_out(other_seals=[SKD_SEAL])
    removed = []
    real = services.remove_passkey
    monkeypatch.setattr(services, "remove_passkey", lambda p: (removed.append(p.label), real(p)))
    done = reset(staff, user, confirm=True)
    assert done.status_code == 302 and done["Location"] == USERS
    assert not Authenticator.objects.filter(user=user).exists()
    assert not Passkey.objects.filter(user=user).exists()
    assert sorted(removed) == ["Laptop", "Phone"]
    assert UserVaultKeyset.objects.get(user=user).seals == [SKD_SEAL]  # the passkey's seal went with it
    row = SettingChange.objects.get(operation="reset_second_factors")
    assert row.via == "admin" and row.actor.email == "root@dimagi.com" and row.target == "pat@dimagi.com"
    assert row.changes[0]["before"]["passkeys"] == 2 and row.changes[0]["before"]["totp"] is True
    assert LogEntry.objects.filter(object_id=str(user.pk)).exists()
    # Their next password sign-in has nothing to answer with, so it must enrol.
    c = Client()
    response = c.post("/accounts/login/", {"login": user.email, "password": PASSWORD})
    assert response["Location"] != "/accounts/2fa/authenticate/"
    assert session_needs_second_factor(c.session, user)
    assert c.get("/app")["Location"] == "/accounts/2fa/"


@pytest.mark.parametrize("who", ["not staff", "unfinished password session"])
def test_only_a_complete_staff_session_can_reset(who):
    user = locked_out()
    c = Client()
    if who == "not staff":
        c.force_login(User.objects.create_user("bob", "bob@dimagi.com"))
    else:
        admin = User.objects.create_superuser("root", "root@dimagi.com", PASSWORD)
        EmailAddress.objects.create(user=admin, email=admin.email, verified=True, primary=True)
        c.post("/accounts/login/", {"login": admin.email, "password": PASSWORD})
        assert session_needs_second_factor(c.session, admin)
    response = reset(c, user, confirm=True)
    assert response.status_code in (302, 403)
    assert response.get("Location", "") != USERS
    assert Authenticator.objects.filter(user=user).count() == 2 and Passkey.objects.filter(user=user).count() == 2
    assert not SettingChange.objects.filter(operation="reset_second_factors").exists()


def test_passkeys_are_read_only_in_the_admin(staff):
    user = locked_out()
    passkey = Passkey.objects.filter(user=user).first()
    assert staff.get("/admin/passkeys/passkey/").status_code == 200
    assert staff.get(f"/admin/passkeys/passkey/{passkey.pk}/delete/").status_code == 403
    assert staff.get("/admin/passkeys/passkey/add/").status_code == 403
