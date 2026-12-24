from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from pydantic import Field

from apps.common.schemas import StrictModel


class PasskeyOut(StrictModel):
    id: int
    #: The WebAuthn credential id (base64url) — matches a vault keyset's
    #: `passkeys[].credential_id`, so a page can say which passkey unlocks the vault.
    credential_id: str
    label: str
    created_at: dt.datetime
    last_used_at: dt.datetime | None = None
    #: Synced through a password manager (iCloud Keychain…) rather than device-bound.
    backed_up: bool
    #: Reported the WebAuthn PRF extension at registration — can hold a vault
    #: key seal. None: registered before PRF support was recorded.
    prf_enabled: bool | None = None


class PasskeyOptionsOut(StrictModel):
    #: PublicKeyCredentialCreationOptions / RequestOptions in their JSON form
    #: (binary fields base64url) — what navigator.credentials.create/get take
    #: once those fields are decoded.
    options: dict[str, Any]


class PasskeyRegisterIn(StrictModel):
    #: The browser's PublicKeyCredential, serialized to JSON (base64url fields).
    credential: dict[str, Any]
    label: str = Field(default="", max_length=120)


class PasskeyAssertIn(StrictModel):
    credential: dict[str, Any]


class StepUpStatusOut(StrictModel):
    #: A passkey was confirmed on this browser session within the window.
    active: bool
    until: dt.datetime | None = None
    has_passkey: bool
    #: Only a person at a browser can step up; a token never can.
    browser: bool
    window_seconds: int


# ---- the person's zero-knowledge vault keyset --------------

class VaultSetupOut(StrictModel):
    #: The SPA must ask for a passkey and a vault key before anything else: a
    #: person at a browser with no vault key yet. False for a token or a
    #: token-minted session, which can never make one.
    required: bool
    has_passkey: bool
    has_vault_key: bool



class AppKeyCopyIn(StrictModel):
    vault_id: UUID
    #: The app key's version this copy is of.
    kv: int
    #: The app's key, wrapped in the browser to the NEW vault key.
    wrap: dict[str, Any]


class AppKeyCopyOut(StrictModel):
    vault_id: UUID
    #: What the wrap is bound to.
    binding_id: str
    #: The app's name and workspace.
    name: str
    workspace: str
    kv: int
    #: Opens only with the caller's vault key.
    wrap: dict[str, Any]
    #: The other people who hold this app's key. None: only the caller can open its data.
    others: list[str]


class VaultKeysetIn(StrictModel):
    #: EC P-256 PUBLIC JWK {kty, crv, x, y}.
    public_jwk: dict[str, Any]
    #: Every seal to keep — the list is replaced. docs/vault/zk-v1 §4.
    seals: list[dict[str, Any]]
    #: Start a NEW key pair (drops every member wrap to the old one).
    replace: bool = False
    #: With `replace`, when the person can still open the old key: `{issued_at, sig}`, the
    #: OLD key's P-256 signature over `canopy-vault/v1/succession|<user id>|<old jkt>|<new
    #: jkt>|<issued_at>`. Keepers then give the new key every vault the old one had.
    succession: dict[str, Any] | None = None
    #: The person's RSA-4096 key, made in the browser: `{public_jwk: {kty: "RSA", n, e},
    #: binding: {sig_alg: "es256", by_kid, sig}, stash?}`. The binding is `public_jwk`'s
    #: es256 signature over `canopy-vault/v3/rsa-key|<user id>|<P-256 jkt>|rsa-oaep-4096|<RSA
    #: kid>`. Omitted: the stored RSA key is kept (dropped with a replaced P-256 key).
    rsa: dict[str, Any] | None = None
    #: With `replace`: the caller's copies of apps' keys (`GET /app-keys`), wrapped to the new
    #: key and stored in the same transaction.
    app_copies: list[AppKeyCopyIn] = []
    #: Replace the key even though an app's data that only the caller can open is then lost.
    leave_app_data: bool = False


class VaultRsaKeyIn(StrictModel):
    #: {kty: "RSA", n, e}: exactly 4096 bits, e = 65537.
    public_jwk: dict[str, Any]
    #: {sig_alg: "es256", by_kid: <the P-256 key's thumbprint>, sig}.
    binding: dict[str, Any]
    #: {alg: "scalar-hkdf", n, ct}: the RSA PKCS#8 for the seals made before it (required
    #: while any seal is v1, which is every seal until one is re-sealed as v3).
    stash: dict[str, Any] | None = None


class VaultKeysetPasskeyOut(StrictModel):
    credential_id: str
    label: str
    #: The authenticator reported PRF support at registration (None: unknown).
    prf_enabled: bool | None = None
    #: The keyset has a seal for this passkey.
    sealed: bool


class VaultKeysetOut(StrictModel):
    #: The caller's user id as a string — bound into the seal and member wraps.
    user_id: str
    #: base64url SHA-256("canopy-vault/v1/prf|{user_id}") — `prf.eval.first`.
    prf_input: str
    exists: bool
    public_jwk: dict[str, Any] | None = None
    seals: list[dict[str, Any]] = Field(default_factory=list)
    passkeys: list[VaultKeysetPasskeyOut] = Field(default_factory=list)
    updated_at: dt.datetime | None = None
    #: An agent's own login holding its TEST vault key (`login_test_key`), not a person's.
    test_key: bool = False
    #: The key's successions, oldest first (each signed by the key it replaced).
    successions: list[dict[str, Any]] = Field(default_factory=list)
    #: The person's RSA-4096 key ({} / "" until made), its binding by `public_jwk`, and the
    #: transitional stash of its private half (docs/architecture/vault-crypto.md § A person's keys).
    rsa_public_jwk: dict[str, Any] = Field(default_factory=dict)
    rsa_kid: str = ""
    rsa_binding: dict[str, Any] = Field(default_factory=dict)
    rsa_stash: dict[str, Any] = Field(default_factory=dict)
    #: What a writer may wrap to a person, preferred first (`CRYPTO_POLICY`): the caller's own
    #: copy of a vault key follows it too.
    kem_algs: list[str] | None = None


class VaultClientReportIn(StrictModel):
    """What the browser saw while unlocking or setting up. Never a secret."""

    #: Where: "unlock" | "setup" | "change_passphrase" | "recover" | "approve_runner" | …
    stage: str = Field(max_length=40)
    #: How the person tried: "passkey" | "passphrase" | "recovery" | "none".
    method: str = Field(max_length=20)
    #: "ok" | "failed" | "cancelled" | "unsupported".
    outcome: str = Field(max_length=20)
    #: The error's name/message (already user-facing text; no secret is ever in one).
    error: str = Field(default="", max_length=300)
    #: `PublicKeyCredential.getClientCapabilities()['extension:prf']`; None = unreported.
    browser_prf: bool | None = None
    #: Unlock options the prompt offered: subset of "passkey", "passphrase".
    asked: list[str] = Field(default_factory=list, max_length=4)
    #: Whether this browser already remembered a Secret Key (the key itself is never sent).
    secret_key_remembered: bool | None = None
    page: str = Field(default="", max_length=100)


class OwnTestKeyIn(StrictModel):
    """An agent's own login turns its own test vault key on or off."""

    enabled: bool


class OwnTestKeyOut(StrictModel):
    """The agent login's own test vault key: the switch, and the key if one was made.
    `conversations` counts the sensitive conversations it holds a copy of the key to."""

    agent: str = Field(description="The slug of the agent whose login this is.")
    enabled: bool
    has_key: bool = False
    key_jkt: str = ""
    key_made_at: dt.datetime | None = None
    conversations: int = 0
