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
`apps/passkeys/api.py::delete_passkey` — is refused while the account has a password that
can sign in (`has_sign_in_password`: not one kept, unused, for an address that signs in with
Google only). An admin clearing a locked-out person's factors (`reset_second_factors`, the
admin's "Reset two-step sign-in") is deliberate and not held to that rule.

Recovery codes are a backup for EITHER factor — a passkey-only person may generate them
(`GenerateRecoveryCodesForm`, `CanopyMFAAdapter.is_mfa_enabled`) and answer the sign-in
challenge with one — but they are never a factor on their own: `has_second_factor` does not
count them, so they neither satisfy enrolment nor keep a last factor deletable.
"""
from __future__ import annotations

from dataclasses import dataclass

from allauth.mfa import signals
from allauth.mfa.adapter import DefaultMFAAdapter, get_adapter
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.forms import GenerateRecoveryCodesForm as BaseGenerateRecoveryCodesForm
from django import forms
from django.db import transaction

from apps.common.auth_domains import must_sign_in_with_google
from apps.events.models import SettingChange
from apps.passkeys import services, vault_log
from apps.passkeys.models import Passkey, UserVaultKeyset


def has_second_factor(user, *, except_totp: int | None = None, except_passkey: int | None = None) -> bool:
    """`user` has an authenticator app or a passkey (leaving out the one named)."""
    totp = Authenticator.objects.filter(user=user, type=Authenticator.Type.TOTP)
    passkeys = Passkey.objects.filter(user=user)
    if except_totp is not None:
        totp = totp.exclude(pk=except_totp)
    if except_passkey is not None:
        passkeys = passkeys.exclude(pk=except_passkey)
    return totp.exists() or passkeys.exists()


def has_sign_in_password(user) -> bool:
    """`user` has a password that can sign in. One stored for an address that signs in with
    its organisation's Google account only (`auth_domains.must_sign_in_with_google`) cannot —
    it is kept, unused — so it needs no factor behind it, and is no reason to keep one."""
    return user.has_usable_password() and not must_sign_in_with_google(user.email or "")


def is_last_factor_of_password_account(authenticator: Authenticator) -> bool:
    if authenticator.type != Authenticator.Type.TOTP:
        return False
    user = authenticator.user
    return has_sign_in_password(user) and not has_second_factor(user, except_totp=authenticator.pk)


def is_last_passkey_factor_of_password_account(passkey: Passkey) -> bool:
    user = passkey.user
    return has_sign_in_password(user) and not has_second_factor(user, except_passkey=passkey.pk)


LAST_FACTOR_MESSAGE = ("This is your only second factor, and your account has a password. "
                       "Add another passkey or an authenticator app first: a password always "
                       "needs a second factor behind it.")
NO_FACTOR_FOR_CODES_MESSAGE = ("Recovery codes are a backup for a second factor. Add a passkey "
                               "or an authenticator app first.")


class CanopyMFAAdapter(DefaultMFAAdapter):
    error_messages = {**DefaultMFAAdapter.error_messages,
                      "cannot_delete_authenticator": LAST_FACTOR_MESSAGE,
                      "cannot_generate_recovery_codes": NO_FACTOR_FOR_CODES_MESSAGE}

    def can_delete_authenticator(self, authenticator: Authenticator) -> bool:
        return not is_last_factor_of_password_account(authenticator)

    def has_second_factor(self, user) -> bool:
        """An authenticator app or a passkey — what a password sign-in is challenged for."""
        return user is not None and has_second_factor(user)

    def is_mfa_enabled(self, user, types=None) -> bool:
        """Asked with no types ("is two-factor on at all?" — the two-factor page, which
        offers recovery codes only then), a passkey counts as an authenticator app does,
        and recovery codes alone never do. Asked for particular allauth types, allauth's
        own answer: a passkey is none of them."""
        if types is None:
            return not getattr(user, "is_anonymous", True) and has_second_factor(user)
        return super().is_mfa_enabled(user, types=types)


class GenerateRecoveryCodesForm(BaseGenerateRecoveryCodesForm):
    """allauth's form (`MFA_FORMS["generate_recovery_codes"]`), which allows codes only
    beside an allauth authenticator — so a person whose only factor is a passkey could
    never have a backup. Here any second factor will do: a passkey or an authenticator app."""

    def clean(self):
        if not has_second_factor(self.user):
            raise get_adapter().validation_error("cannot_generate_recovery_codes")
        return forms.Form.clean(self) or {}


# ---- an admin resets a locked-out person's two-step sign-in -------------------------


@dataclass(frozen=True)
class ResetConsequences:
    """What resetting `user`'s two-step sign-in takes away — what the admin is shown
    before confirming, and what the audit row records."""

    user_id: int
    email: str
    totp: bool
    recovery_codes: bool
    passkeys: list[str]
    #: Passkeys whose seal opens the person's vault key (`UserVaultKeyset.seals`, `prf`).
    sealing_passkeys: list[str]
    #: The vault key's other seals, which survive: a passphrase + Secret Key (`2skd`), a
    #: vault recovery code (`recovery`).
    other_seals: list[str]
    has_vault_key: bool
    #: Agents and shared vaults whose key is wrapped to the person's vault key.
    agent_vaults: int
    shared_vaults: int

    @property
    def nothing_to_reset(self) -> bool:
        return not (self.totp or self.recovery_codes or self.passkeys)

    @property
    def vault_key_lost(self) -> bool:
        """Every seal of their vault key goes with the passkeys: nothing opens it after."""
        return self.has_vault_key and bool(self.sealing_passkeys) and not self.other_seals

    def as_record(self) -> dict:
        return {"totp": self.totp, "recovery_codes": self.recovery_codes, "passkeys": len(self.passkeys),
                "sealing_passkeys": len(self.sealing_passkeys), "other_seals": self.other_seals,
                "vault_key_lost": self.vault_key_lost, "agent_vaults": self.agent_vaults,
                "shared_vaults": self.shared_vaults}


def reset_consequences(user) -> ResetConsequences:
    from apps.agents.models import AgentVaultWrap, VaultKeyWrap  # noqa: PLC0415 — agents imports passkeys

    passkeys = list(Passkey.objects.filter(user=user))
    ks = UserVaultKeyset.objects.filter(user=user).first()
    seals = list(ks.seals) if ks is not None else []
    sealed = {s.get("cred") for s in seals if s.get("alg") == "prf"}
    types = set(Authenticator.objects.filter(user=user).values_list("type", flat=True))
    return ResetConsequences(
        user_id=user.pk, email=user.email or user.get_username(),
        totp=Authenticator.Type.TOTP in types, recovery_codes=Authenticator.Type.RECOVERY_CODES in types,
        passkeys=[p.label or "passkey" for p in passkeys],
        sealing_passkeys=[p.label or "passkey" for p in passkeys if p.credential_id in sealed],
        other_seals=sorted({str(s.get("alg")) for s in seals if s.get("alg") != "prf"}),
        has_vault_key=ks is not None,
        agent_vaults=AgentVaultWrap.objects.filter(user=user, kind=AgentVaultWrap.MEMBER)
        .values("agent_id").distinct().count(),
        shared_vaults=VaultKeyWrap.objects.filter(user=user, kind=VaultKeyWrap.MEMBER)
        .values("vault_id").distinct().count(),
    )


@transaction.atomic
def reset_second_factors(user, *, by, request=None) -> ResetConsequences:
    """Remove every second factor `user` has — their authenticator app, their sign-in
    recovery codes and every passkey — for a person locked out of them. Staff only, from
    the admin (`apps/passkeys/admin.py`); deliberately not held to the last-factor rule,
    which exists to stop a person's OWN session stripping their account.

    Each passkey goes by `services.remove_passkey`, the person's own delete, so its vault
    seal goes with it. Their next password sign-in has no factor to answer with and is
    confined to enrolling one (`mfa_enforcement`). Recorded in the settings audit
    (`SettingChange`, operation `reset_second_factors`, via `admin`) and the vault log."""
    before = reset_consequences(user)
    for passkey in Passkey.objects.filter(user=user):
        services.remove_passkey(passkey)
    removed = list(Authenticator.objects.filter(user=user))
    for authenticator in removed:
        authenticator.delete()

    def announce() -> None:
        for authenticator in removed:
            signals.authenticator_removed.send(sender=Authenticator, request=request, user=user,
                                               authenticator=authenticator)

    transaction.on_commit(announce)
    SettingChange.objects.create(
        workspace=None, actor=by, actor_email=getattr(by, "email", "") or "", via="admin",
        operation="reset_second_factors", method="POST",
        path=(getattr(request, "path", "") or "")[:500], target=before.email[:300],
        summary=f"{getattr(by, 'email', '') or 'staff'} reset the two-step sign-in of {before.email}"[:500],
        user_agent=((getattr(request, "META", None) or {}).get("HTTP_USER_AGENT", ""))[:200],
        changes=[{"scope": f"auth.user:{user.pk}", "before": before.as_record(),
                  "after": {"totp": False, "recovery_codes": False, "passkeys": 0, "sealing_passkeys": 0}}],
    )
    vault_log.logger.warning(
        "vault.second_factor_reset user=%s by=%s totp=%s recovery_codes=%s passkeys=%s sealing_passkeys=%s "
        "other_seals=%s vault_key_lost=%s", user.pk, getattr(by, "pk", None), before.totp, before.recovery_codes,
        len(before.passkeys), len(before.sealing_passkeys), ",".join(before.other_seals) or "-",
        before.vault_key_lost)
    return before
