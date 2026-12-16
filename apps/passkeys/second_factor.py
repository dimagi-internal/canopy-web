"""What a second factor is, and a password account always keeps one behind it.

A second factor is one of two things, and only these: an authenticator app (allauth.mfa's
TOTP `Authenticator`, its recovery codes a fallback for it) or a passkey — one of the
person's `apps.passkeys.Passkey` rows, the same list that confirms sensitive actions.
allauth.mfa's own WebAuthn registry is switched off (`MFA_SUPPORTED_TYPES`), so a person
registers a Touch ID or a security key once, in one place.

This lives with the passkeys, not in `apps/common` (a lower layer, which never imports
this app): `apps/common` asks through allauth's MFA adapter, `MFA_ADAPTER` naming
`CanopyMFAAdapter` here — `has_second_factor` for the sign-in challenge
(`mfa_enforcement.PasswordSecondFactorStage`) and for `password_auth.set_password`.

`password_auth.set_password` refuses a password until a factor is enrolled, because a
password with no factor lets whoever first signs in with it enrol THEIR authenticator.
The same hole reopens if the person later removes their last factor, so removing the
last one — the authenticator app here (`CanopyMFAAdapter`), a passkey in
`apps/passkeys/api.py::delete_passkey` — is refused while the account has a usable
password. An admin clearing a locked-out person's factors is deliberate and not routed
through here.
"""
from __future__ import annotations

from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.models import Authenticator

from apps.passkeys.models import Passkey


def has_second_factor(user, *, except_totp: int | None = None, except_passkey: int | None = None) -> bool:
    """`user` has an authenticator app or a passkey (leaving out the one named)."""
    totp = Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP)
    passkeys = Passkey.objects.filter(user=user)
    if except_totp is not None:
        totp = totp.exclude(pk=except_totp)
    if except_passkey is not None:
        passkeys = passkeys.exclude(pk=except_passkey)
    return totp.exists() or passkeys.exists()


def is_last_factor_of_password_account(authenticator: Authenticator) -> bool:
    if authenticator.type != Authenticator.Type.TOTP:
        return False
    user = authenticator.user
    return user.has_usable_password() and not has_second_factor(user, except_totp=authenticator.pk)


def is_last_passkey_factor_of_password_account(passkey: Passkey) -> bool:
    user = passkey.user
    return user.has_usable_password() and not has_second_factor(user, except_passkey=passkey.pk)


LAST_FACTOR_MESSAGE = ("This is your only second factor, and your account has a password. "
                       "Add another passkey or an authenticator app first: a password always "
                       "needs a second factor behind it.")


class CanopyMFAAdapter(DefaultMFAAdapter):
    error_messages = {**DefaultMFAAdapter.error_messages,
                      "cannot_delete_authenticator": LAST_FACTOR_MESSAGE}

    def can_delete_authenticator(self, authenticator: Authenticator) -> bool:
        return not is_last_factor_of_password_account(authenticator)

    def has_second_factor(self, user) -> bool:
        """An authenticator app or a passkey — what a password sign-in is challenged for."""
        return user is not None and has_second_factor(user)
