"""Which algorithm may be WRITTEN for which kind of principal — settings, not code.

The registry (`apps/common/crypto_registry.py`) knows every algorithm canopy-web can
read; this module says which of them a new wrap, sealed entry, conversation key or
endorsement may use, per kind of principal, and which is preferred. Switching algorithm
is a settings change (`CRYPTO_POLICY`) plus a rotation run; the coverage report
(`apps/system/crypto_coverage.py`, `manage.py crypto_coverage`) shows what is still
stored under an alg the policy no longer allows. Design: docs/design/crypto-agility.md.

Policy is enforced where canopy-web ACCEPTS a write (`vault_engine.parse_wraps`,
`zk_seal.check_sealed_value`, `conversation_keys`, `private_attachments`); reading is
never refused by policy, so data written under an older policy stays readable until it
is rotated away.

`CRYPTO_POLICY` = {"kem": {principal: [alg, ...]}, "sig": {principal: [alg, ...]}}; the
first alg of a list is the preferred one, which writers (a later phase) will use. A
principal missing from the setting takes `DEFAULT_POLICY`'s list.

Principals:
  person           a person's vault key (made in their browser)
  device-hardware  a machine whose P-256 key is held in a Secure Enclave or a TPM (its RSA key
                   is sealed at rest by that key)
  device-software  a machine key in a 0600 file / DPAPI
  device-kms       a machine key held by AWS KMS (cloud runners, fleets)
  conversation     a sensitive conversation's own key
  service          a key canopy-web holds in KMS (the connections recipient key)
"""
from __future__ import annotations

from django.conf import settings

from . import crypto_registry as reg

PERSON, DEVICE_HARDWARE, DEVICE_SOFTWARE, DEVICE_KMS = "person", "device-hardware", "device-software", "device-kms"
CONVERSATION, SERVICE = "conversation", "service"
PRINCIPALS = (PERSON, DEVICE_HARDWARE, DEVICE_SOFTWARE, DEVICE_KMS, CONVERSATION, SERVICE)
DEVICES = (DEVICE_HARDWARE, DEVICE_SOFTWARE, DEVICE_KMS)

#: The policy in force until settings say otherwise: the decision (crypto-agility.md § The decision), in its
#: MIGRATION form. RSA-4096 is preferred for every principal — a Secure Enclave / TPM
#: machine too, which holds an RSA key sealed at rest by its hardware key, so that no
#: stored wrap is P-256 (crypto-agility.md § Hardware-bound machines); ecdh-es is still
#: allowed for every principal because every key stored today is P-256 and must keep
#: working until it is rotated; the hybrid post-quantum KEM is allowed nowhere (dormant).
DEFAULT_POLICY: dict[str, dict[str, list[str]]] = {
    "kem": {
        PERSON: [reg.RSA_OAEP_4096, reg.ECDH_ES],
        DEVICE_HARDWARE: [reg.RSA_OAEP_4096, reg.ECDH_ES],
        DEVICE_SOFTWARE: [reg.RSA_OAEP_4096, reg.ECDH_ES],
        DEVICE_KMS: [reg.RSA_OAEP_4096, reg.ECDH_ES],
        CONVERSATION: [reg.RSA_OAEP_4096, reg.ECDH_ES],
        SERVICE: [reg.RSA_OAEP_4096, reg.ECDH_ES],
    },
    "sig": {
        PERSON: [reg.RSA_PSS_4096, reg.ES256],
        DEVICE_HARDWARE: [reg.ES256, reg.RSA_PSS_4096],
        DEVICE_SOFTWARE: [reg.RSA_PSS_4096, reg.ES256],
        DEVICE_KMS: [reg.RSA_PSS_4096, reg.ES256],
        CONVERSATION: [],
        SERVICE: [reg.RSA_PSS_4096],
    },
}

#: The policy the rollout ENDS on (docs/design/crypto-agility.md § Rollout, "enforce"):
#: every STORED wrap and sealed entry is RSA-4096, for every principal. A vault is only as
#: strong as its weakest stored wrap, so a hardware-bound machine takes RSA too (its P-256
#: key protects the RSA key on the machine, and never yields ciphertext canopy-web stores).
#: Its P-256 key still signs DPoP proofs (authentication, outside this policy). Set
#: `CRYPTO_POLICY = TARGET_POLICY` once the coverage report shows nothing else left on it.
TARGET_POLICY: dict[str, dict[str, list[str]]] = {
    "kem": {
        PERSON: [reg.RSA_OAEP_4096],
        DEVICE_HARDWARE: [reg.RSA_OAEP_4096],
        DEVICE_SOFTWARE: [reg.RSA_OAEP_4096],
        DEVICE_KMS: [reg.RSA_OAEP_4096],
        CONVERSATION: [reg.RSA_OAEP_4096],
        SERVICE: [reg.RSA_OAEP_4096],
    },
    "sig": {
        PERSON: [reg.RSA_PSS_4096],
        DEVICE_HARDWARE: [reg.ES256, reg.RSA_PSS_4096],
        DEVICE_SOFTWARE: [reg.RSA_PSS_4096],
        DEVICE_KMS: [reg.RSA_PSS_4096],
        CONVERSATION: [],
        SERVICE: [reg.RSA_PSS_4096],
    },
}

_HARDWARE_STORES = {"secure-enclave", "tpm"}
_KMS_STORES = {"aws-kms", "kms-broker"}


class AlgRefused(ValueError):
    """A write that names an algorithm the policy does not allow for that principal."""

    code = "crypto_alg_not_allowed"


def policy() -> dict[str, dict[str, list[str]]]:
    """The policy in force: `CRYPTO_POLICY` over `DEFAULT_POLICY`, per family and principal."""
    custom = getattr(settings, "CRYPTO_POLICY", None) or {}
    return {fam: {p: list((custom.get(fam) or {}).get(p, DEFAULT_POLICY[fam][p])) for p in PRINCIPALS}
            for fam in ("kem", "sig")}


def allowed(family: str, alg: str, principal: str) -> bool:
    return alg in policy()[family].get(principal, [])


def preferred(family: str, principal: str) -> str | None:
    algs = policy()[family].get(principal, [])
    return algs[0] if algs else None


def require(family: str, alg: str, principal: str, what: str) -> None:
    """Refuse (AlgRefused) a write of `alg` for `principal`. For a principal named only by
    kind ("device" in a sealed entry, whose key the shape check does not resolve), pass
    `DEVICES`' union through `require_any`."""
    if not allowed(family, alg, principal):
        raise AlgRefused(f"{what}: {alg!r} is not allowed for a {principal} key by policy "
                         f"(allowed: {policy()[family].get(principal) or 'none'})")


def require_any(family: str, alg: str, principals, what: str) -> None:
    """Refuse `alg` unless the policy allows it for at least one of `principals`."""
    if not any(allowed(family, alg, p) for p in principals):
        raise AlgRefused(f"{what}: {alg!r} is not allowed by policy for any {'/'.join(principals)} key")


def device_principal(device_key) -> str:
    """The policy principal of a RunnerDeviceKey's ECDH key. `ecdh_store` is what the box
    SAYS (nothing attests it yet), falling back on the signing key's kind."""
    store = getattr(device_key, "ecdh_store", "") or ""
    if store in _HARDWARE_STORES:
        return DEVICE_HARDWARE
    if store in _KMS_STORES:
        return DEVICE_KMS
    if store == "software":
        return DEVICE_SOFTWARE
    return DEVICE_HARDWARE if getattr(device_key, "kind", "") in _HARDWARE_STORES else DEVICE_SOFTWARE


def sealed_entry_principals(kind: str) -> tuple[str, ...]:
    """The principals a sealed entry's `kind` may be: a member is a person; a device any device."""
    return (PERSON,) if kind == "member" else DEVICES
