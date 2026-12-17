"""A person's passkeys — canopy's one passkey list, for step-up and for sign-in.

Canopy Vault. A passkey is the second factor a person presents, at a browser,
before the few actions that hand over or change a secret: revealing an agent
credential, setting one from the browser, approving a runner's device key. The
same passkeys are the second factor of an email + password sign-in
(`apps/passkeys/mfa_views.py`, beside an authenticator app) — never a FIRST factor:
no one signs in with a passkey alone. allauth.mfa's own WebAuthn registry is off,
so there is one list, managed in Settings → Security and shown on /accounts/2fa/.

One row per authenticator, several per person (a laptop's Touch ID, a phone, a
security key). The public key is stored; nothing secret is.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models


class Passkey(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="passkeys",
    )
    #: The authenticator's credential id, base64url without padding — the form the
    #: browser reports it in, so a lookup never has to re-encode.
    credential_id = models.CharField(max_length=1024, unique=True)
    #: COSE-encoded public key, exactly as `verify_registration_response` returns it.
    public_key = models.BinaryField()
    #: The authenticator's signature counter. Platform passkeys report 0 forever;
    #: a hardware key that goes BACKWARDS is a cloned key, which py_webauthn refuses.
    sign_count = models.PositiveBigIntegerField(default=0)
    #: What the browser said it can reach the authenticator over ("internal",
    #: "hybrid", "usb"…), echoed back in allowCredentials so it picks the right one.
    transports = models.JSONField(default=list, blank=True)
    #: The person's own name for it ("MacBook Touch ID").
    label = models.CharField(max_length=120, blank=True)
    aaguid = models.CharField(max_length=64, blank=True)
    #: Synced (iCloud Keychain, Google Password Manager) rather than device-bound.
    backed_up = models.BooleanField(default=False)
    #: The authenticator reported the WebAuthn PRF extension at registration
    #: (`clientExtensionResults.prf.enabled`) — it can seal a vault keyset
    #: None: registered before PRF support was recorded.
    prf_enabled = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["user_id", "created_at"]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"{self.label or 'passkey'} ({self.user_id})"


class UserVaultKeyset(models.Model):
    """A person's zero-knowledge vault identity (Canopy Vault Phase 2;
    formats in docs/vault/zk-v1/zk_v1_reference.py §4).

    A P-256 ECDH key pair generated in the person's browser. Only the PUBLIC
    half is readable here (`public_jwk`, which other members wrap agents' vault
    keys to). The private scalar exists only as `seals`: one per PRF-capable
    passkey, each AES-GCM under a key derived from that passkey's WebAuthn PRF
    output — which never leaves the browser. canopy-web checks the seals' shape
    and that each names one of the person's own passkeys; it cannot open one.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="vault_keyset",
    )
    #: {kty, crv, x, y} — EC P-256, public members only.
    public_jwk = models.JSONField()
    #: [{"alg": "prf", "cred", "s", "n", "ct"}, ...] — one per passkey.
    seals = models.JSONField(default=list)
    #: When the person last started over with a NEW key pair (`replace`): every vault
    #: must let them in again, and keepers will not, since a changed key is what a
    #: swapped one looks like — so the people holding each key are told at once.
    replaced_at = models.DateTimeField(null=True, blank=True)
    #: The person's key successions, oldest first: each a statement signed by the key it
    #: replaced (`zk.succession_msg`), {user_id, old_jkt, new_jkt, old_jwk, issued_at, sig}.
    #: Keepers follow them from the key they pinned to the current one, so a new key the
    #: old one vouched for needs no admin. Capped at `zk.MAX_SUCCESSIONS`.
    successions = models.JSONField(default=list, blank=True)
    #: How the CURRENT key was set up: {how: "first"|"succession"|"fresh", seal:
    #: "passkey"|"passphrase", at, browser}. What an admin confirming a new key is shown.
    key_setup = models.JSONField(default=dict, blank=True)
    #: The person's RSA-4096 key (docs/architecture/vault-crypto.md § A person's keys), beside
    #: the P-256 one: the public JWK {kty: "RSA", n, e} and its RFC 7638 thumbprint. Made in
    #: their browser at an unlock; its PKCS#8 is sealed with the P-256 scalar in every v3
    #: seal (`zk.check_seal`). {} / "" until made.
    rsa_public_jwk = models.JSONField(default=dict, blank=True)
    rsa_kid = models.CharField(max_length=64, blank=True, default="")
    #: The P-256 key's es256 signature over `zk.rsa_binding_msg`: what makes the RSA key the
    #: person's, for a writer that trusts their P-256 key. {sig_alg, by_kid, sig}.
    rsa_binding = models.JSONField(default=dict, blank=True)
    #: TRANSITIONAL: the RSA PKCS#8 sealed under a key derived from the P-256 scalar, so a seal
    #: made before the RSA key (v1, scalar only) still opens it. Exists only while such a seal
    #: does (`zk.put_keyset` drops it once every seal is v3): a P-256 break would open it.
    rsa_stash = models.JSONField(default=dict, blank=True)
    rsa_added_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"vault-keyset:{self.user_id}"
