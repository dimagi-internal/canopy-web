"""WebAuthn ceremonies over py_webauthn: register a passkey, assert one.

Every ceremony is two calls. `begin_*` issues a random challenge and keeps it in
the session; `finish_*` pops it (single use, and only for `CHALLENGE_TTL`) and
hands the browser's response to py_webauthn, which checks the signature, the
challenge, the origin and the relying-party id. Nothing here re-implements any
of that.

The relying party is `PASSKEY_RP_ID` / `PASSKEY_ORIGINS`, pinned to
`canopy.dimagi.com` in production (`config/settings/production.py`); unpinned
(dev, tests) it is the HOST the browser is on. A passkey is bound to its RP id by the authenticator itself, so one
registered on one host simply is not offered on another — the failure is a
"no passkey" prompt, never a bypass.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any

from allauth.mfa.models import Authenticator
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.passkeys.models import Passkey, UserVaultKeyset

CHALLENGE_TTL = 5 * 60
_REG_KEY = "passkeys.reg_challenge"
_AUTH_KEY = "passkeys.auth_challenge"


class CeremonyError(ValueError):
    """The browser's response did not verify — a 400 the person can retry."""


# ---- the relying party ------------------------------------------------------

def rp_id(request: HttpRequest) -> str:
    pinned = (getattr(settings, "PASSKEY_RP_ID", "") or "").strip()
    return pinned or request.get_host().split(":")[0]


def expected_origins(request: HttpRequest) -> list[str]:
    pinned = [o.strip().rstrip("/") for o in getattr(settings, "PASSKEY_ORIGINS", []) or [] if o.strip()]
    return pinned or [f"{request.scheme}://{request.get_host()}"]


def rp_name() -> str:
    return getattr(settings, "PASSKEY_RP_NAME", "") or "Canopy"


def _user_handle(user) -> bytes:
    # WebAuthn's user.id: opaque, stable per person, and not their email. A hash
    # of the pk under a fixed label — stable, so a second registration on the
    # same authenticator replaces rather than duplicates the account entry.
    return hashlib.sha256(f"canopy-web passkey user {user.pk}".encode()).digest()


# ---- challenges -------------------------------------------------------------

def _stash(request: HttpRequest, key: str, challenge: bytes, slot: str = "") -> None:
    """Keep a ceremony's challenge: in the session, or — for a caller with none (the
    embedded panel, signed in by its token) — in the cache under `slot`, a key the
    caller makes unique to what is being confirmed."""
    from webauthn.helpers import bytes_to_base64url

    entry = {"c": bytes_to_base64url(challenge), "at": time.time()}
    if slot:
        cache.set(f"{key}:{slot}", entry, CHALLENGE_TTL)
        return
    request.session[key] = entry


def _pop(request: HttpRequest, key: str, slot: str = "") -> bytes:
    from webauthn.helpers import base64url_to_bytes

    if slot:
        raw = cache.get(f"{key}:{slot}")
        cache.delete(f"{key}:{slot}")
    else:
        raw = request.session.pop(key, None)
    if not isinstance(raw, dict) or not raw.get("c"):
        raise CeremonyError("no passkey ceremony in progress — start again")
    if time.time() - float(raw.get("at") or 0) > CHALLENGE_TTL:
        raise CeremonyError("the passkey prompt expired — start again")
    return base64url_to_bytes(raw["c"])


def _descriptors(passkeys) -> list:
    from webauthn.helpers import base64url_to_bytes
    from webauthn.helpers.structs import AuthenticatorTransport, PublicKeyCredentialDescriptor

    known = {t.value for t in AuthenticatorTransport}
    return [
        PublicKeyCredentialDescriptor(
            id=base64url_to_bytes(p.credential_id),
            transports=[AuthenticatorTransport(t) for t in (p.transports or []) if t in known] or None,
        )
        for p in passkeys
    ]


# ---- registration -----------------------------------------------------------

def begin_registration(request: HttpRequest, *, upgrade: bool = False) -> dict[str, Any]:
    """Options for navigator.credentials.create(). Every passkey the person
    already has is excluded — except, on an UPGRADE, the ones that cannot hold
    a vault key (no PRF): the point is to replace such a passkey with one that
    can, and a password manager asked to exclude it refuses to make the new one
    for the same account."""
    from webauthn import generate_registration_options
    from webauthn.helpers import options_to_json_dict
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    user = request.user
    options = generate_registration_options(
        rp_id=rp_id(request),
        rp_name=rp_name(),
        user_id=_user_handle(user),
        user_name=user.email or user.get_username(),
        user_display_name=(user.get_full_name() or user.email or user.get_username()),
        # Touch ID / Windows Hello / a phone: the person must VERIFY, not just be present.
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=_descriptors(
            Passkey.objects.filter(user=user, prf_enabled=True) if upgrade else Passkey.objects.filter(user=user)),
    )
    _stash(request, _REG_KEY, options.challenge)
    return options_to_json_dict(options)


def finish_registration(request: HttpRequest, credential: dict, label: str = "") -> Passkey:
    from webauthn import verify_registration_response
    from webauthn.helpers import bytes_to_base64url

    challenge = _pop(request, _REG_KEY)
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id(request),
            expected_origin=expected_origins(request),
            require_user_verification=True,
        )
    except Exception as exc:  # noqa: BLE001 - every parse/verify failure is the same 400
        raise CeremonyError(f"the passkey could not be verified: {exc}") from exc

    cred_id = bytes_to_base64url(verified.credential_id)
    if Passkey.objects.filter(credential_id=cred_id).exists():
        raise CeremonyError("that passkey is already registered")
    transports = credential.get("response", {}).get("transports") if isinstance(credential, dict) else None
    # The PRF extension: registration asks `extensions.prf`,
    # and the browser answers `prf.enabled`. Absent = it was not reported.
    ext = credential.get("clientExtensionResults") if isinstance(credential, dict) else None
    prf = ext.get("prf") if isinstance(ext, dict) else None
    prf_enabled = prf.get("enabled") if isinstance(prf, dict) and isinstance(prf.get("enabled"), bool) else None
    return Passkey.objects.create(
        prf_enabled=prf_enabled,
        user=request.user,
        credential_id=cred_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        transports=[str(t) for t in (transports or [])][:8],
        label=(label or "").strip()[:120],
        aaguid=str(verified.aaguid or ""),
        backed_up=bool(verified.credential_backed_up),
    )


# ---- assertion (the step-up) ------------------------------------------------

def begin_assertion(request: HttpRequest, *, slot: str = "", user=None) -> dict[str, Any] | None:
    """Options for navigator.credentials.get(), or None when the caller has no passkey.
    `slot` keeps the challenge in the cache rather than the session (`_stash`).
    `user` is whose passkeys to ask for, when it is not `request.user`: the person a
    password sign-in is challenging, not yet signed in (`mfa_enforcement`)."""
    from webauthn import generate_authentication_options
    from webauthn.helpers import options_to_json_dict
    from webauthn.helpers.structs import UserVerificationRequirement

    passkeys = list(Passkey.objects.filter(user=user if user is not None else request.user))
    if not passkeys:
        return None
    options = generate_authentication_options(
        rp_id=rp_id(request),
        allow_credentials=_descriptors(passkeys),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    _stash(request, _AUTH_KEY, options.challenge, slot)
    return options_to_json_dict(options)


def finish_assertion(request: HttpRequest, credential: dict, *, slot: str = "", user=None) -> Passkey:
    """Verify the assertion against one of the CALLER's own passkeys (or `user`'s, as
    `begin_assertion`)."""
    from webauthn import verify_authentication_response

    challenge = _pop(request, _AUTH_KEY, slot)
    cred_id = credential.get("id") if isinstance(credential, dict) else None
    # Scoped to request.user: a valid assertion from SOMEONE ELSE's passkey is
    # not a step-up for this session, however good its signature.
    owner = user if user is not None else request.user
    passkey = Passkey.objects.filter(user=owner, credential_id=cred_id or "").first()
    if passkey is None:
        raise CeremonyError("that passkey is not registered to you")
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id(request),
            expected_origin=expected_origins(request),
            credential_public_key=bytes(passkey.public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
    except Exception as exc:  # noqa: BLE001 - every parse/verify failure is the same 400
        raise CeremonyError(f"the passkey could not be verified: {exc}") from exc

    passkey.sign_count = verified.new_sign_count
    passkey.last_used_at = timezone.now()
    passkey.save(update_fields=["sign_count", "last_used_at"])
    return passkey


# ---- removal ----------------------------------------------------------------

@transaction.atomic
def remove_passkey(passkey: Passkey) -> None:
    """Remove one passkey, and everything that only it gave meaning to.

    The ONE way a passkey goes — the person's own delete (`api.delete_passkey`) and an
    admin's reset of their two-step sign-in (`second_factor.reset_second_factors`) both
    come here, so neither leaves anything behind:

    - its seal of the person's vault key (`UserVaultKeyset.seals`, `alg: prf`): it opens
      with nothing once the passkey is gone, and a seal naming no passkey of theirs is
      exactly what `zk.check_seal` refuses on the next write;
    - their sign-in recovery codes, once no factor is left for them to stand in for
      (no authenticator app, no other passkey) — as allauth drops them with the last
      authenticator app (`allauth.mfa.base.internal.flows.delete_dangling_recovery_codes`).
    """
    user = passkey.user
    ks = UserVaultKeyset.objects.select_for_update().filter(user=user).first()
    if ks is not None and any(s.get("cred") == passkey.credential_id for s in ks.seals):
        ks.seals = [s for s in ks.seals if s.get("cred") != passkey.credential_id]
        ks.save(update_fields=["seals", "updated_at"])
    passkey.delete()
    remaining = Authenticator.objects.filter(user=user).exclude(type=Authenticator.Type.RECOVERY_CODES)
    if not remaining.exists() and not Passkey.objects.filter(user=user).exists():
        Authenticator.objects.filter(user=user, type=Authenticator.Type.RECOVERY_CODES).delete()
