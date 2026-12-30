"""Vault schemas. Wrap formats: docs/vault/zk-v1/zk_v1_reference.py §3 / §5."""
from __future__ import annotations

import datetime as dt
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from apps.common.schemas import StrictModel

ZkWrapKind = Literal["device", "member", "recovery"]


class ZkWrapIn(StrictModel):
    """One wrap of the vault key. `target` is a device key id (`device`), a user
    id (`member`), or null (`recovery`). `wrap` is the zk-v1 wrap JSON object
    (§3 / §5 of the zk-v1 reference) — shape-checked, never opened."""

    kind: ZkWrapKind
    target: str | None = None
    wrap: dict[str, Any]
    #: A `member` wrap: the thumbprint of the vault key it was made for. 409 `zk_recipient_changed`
    #: when that is no longer their key (a copy to the old one would open for nobody).
    recipient_jkt: str | None = None


class ZkValueIn(StrictModel):
    name: str = Field(max_length=120)
    #: `zk1:` + b64u(nonce12 || AES-GCM ciphertext+tag) — or, on PUT /values before the
    #: vault has a key (kv 0) only, `zks1:` sealed to recipients (§6).
    value_zk: str
    #: Compare-and-swap (PUT /values only): lowercase hex SHA-256 of the
    #: `value_zk` the caller read and is replacing — converting a locked value sends
    #: it so a value written meanwhile is never overwritten. "" = expect no
    #: value stored. Any mismatch refuses the whole request (409
    #: `zk_value_changed`); omitted/null = unconditional.
    expect: str | None = None


class ZkEnableIn(StrictModel):
    kv: int = 1
    wraps: list[ZkWrapIn]
    values: list[ZkValueIn] = Field(default_factory=list)


class ZkValuesIn(StrictModel):
    kv: int
    values: list[ZkValueIn]
    #: Workspace vaults only: these values are copies of the same names in that vault
    #: (an account list's other tree), re-sealed in the caller's browser. They keep the
    #: source's "set at" time, so the copy reads as the same value, not a newer one.
    #: The caller must manage it too, and it must hold every name.
    copied_from: uuid.UUID | None = None


class ZkWrapsIn(StrictModel):
    kv: int
    wraps: list[ZkWrapIn]
    #: The granter's vouches for those it wrapped to (as `POST …/vault/zk/endorsements`),
    #: stored once the copies are: one request for the whole grant. Best effort: one that
    #: does not verify is left out and the grant stands.
    endorsements: list["ZkEndorsementIn"] = []


class ZkMyWrapsOut(StrictModel):
    #: How many of your machines were given the vault key.
    granted: int


class ZkRotateIn(StrictModel):
    new_kv: int
    wraps: list[ZkWrapIn]
    values: list[ZkValueIn] = Field(default_factory=list)


class ZkWrapOut(StrictModel):
    kind: ZkWrapKind
    kv: int
    #: Device key id, user id, or null for the recovery wrap.
    target: str | None = None
    #: Who holds it, for a person to read ("box · label", an email).
    label: str = ""
    #: Device wraps: the ECDH thumbprint bound into the wrap.
    ecdh_jkt: str = ""
    #: False once the holder no longer qualifies (key revoked, admin removed):
    #: the wrap still opens this kv, so rotate.
    current: bool = True
    #: The holder's CURRENT public key (device ECDH key / person's keyset) —
    #: what rotate re-wraps to. Null for recovery or a holder that is gone.
    public_jwk: dict[str, Any] | None = None
    #: Device wraps: the same key under the name the device-key rows use.
    ecdh_public_jwk: dict[str, Any] | None = None
    #: The holder's RSA-4096 key, when it has one (a machine's once approved); a person's
    #: with their P-256 key's binding of it (docs/architecture/vault-crypto.md § A person's keys).
    rsa_public_jwk: dict[str, Any] | None = None
    rsa_kid: str | None = None
    rsa_binding: dict[str, Any] | None = None
    #: What a rotation may wrap to it, preferred first (`CRYPTO_POLICY`), and for a machine
    #: whether its canopy CLI reads zk-v3.
    kem_algs: list[str] | None = None
    reads_v3: bool | None = None
    #: Why no new copy can be made to this holder now ("" when one can): `kem_algs` leaves out
    #: every key it has (a rotation campaign, or the vault's floor after one). A rotation
    #: leaves it out; a client never falls back to another alg for it.
    blocked: str = ""
    wrap: dict[str, Any]
    created_by_email: str = ""
    created_at: dt.datetime


class ZkTargetOut(StrictModel):
    """A principal with no wrap at the current kv. `public_jwk` is what to wrap
    to: the device's ECDH key, or the person's keyset key."""

    kind: Literal["device", "member"]
    target: str
    public_jwk: dict[str, Any]
    #: Devices: the same key as `public_jwk`, under the device-key rows' name.
    ecdh_public_jwk: dict[str, Any] | None = None
    ecdh_jkt: str = ""
    runner: str = ""
    runner_name: str = ""
    label: str = ""
    device_kind: str = ""
    email: str = ""
    #: Members: their role in the vault (owner, admin, member), recorded in its signed record.
    role: str = ""
    #: Its RSA-4096 key, when it has one (a machine's once approved), and for a person their
    #: P-256 key's binding of it.
    rsa_public_jwk: dict[str, Any] | None = None
    rsa_kid: str | None = None
    rsa_binding: dict[str, Any] | None = None
    #: What a writer may wrap to it, preferred first (`CRYPTO_POLICY`), and for a machine
    #: whether its canopy CLI reads zk-v3.
    kem_algs: list[str] | None = None
    reads_v3: bool | None = None
    #: As `ZkWrapOut.blocked`: why it cannot be granted now ("" when it can).
    blocked: str = ""
    #: Devices of a runner fleet: the fleet, whose page lets every machine in at once.
    fleet_id: str = ""
    fleet_name: str = ""
    fleet_workspace: str = ""


class VaultMemberOut(StrictModel):
    user_id: int
    email: str
    #: "owner" | "admin" | "member" — the highest any source gives them (the agent's roles;
    #: owner only from owning the linked agent or workspace).
    role: str
    #: Why they are a member: "direct", "agent:<slug>", "workspace_owners:<slug>", …
    sources: list[str]
    #: They have a vault key of their own, so a copy of this vault's key can reach them.
    has_vault_key: bool
    #: They hold a copy of the vault's current key. A member with a vault key and no
    #: copy is WAITING: a keeper or a person who holds it passes it on.
    has_copy: bool = False
    #: Why a WAITING member waits for a person, not a keeper: "key_changed" (they made a
    #: new vault key, which keepers never pass the key to until an admin confirms it),
    #: "pin_conflict" (a keeper's record of their key disagrees) or "not_pinned" (no
    #: keeper has a record of their key yet: an admin gives them access once). Null
    #: otherwise. For display only (`credentials/keeper_refusals.py`).
    waiting_reason: Literal["key_changed", "pin_conflict", "not_pinned"] | None = None
    #: When their current vault key was made, with a `waiting_reason`.
    key_changed_at: datetime | None = None
    #: Their current vault key's thumbprint, with a `waiting_reason`: what an admin
    #: checks with them before granting.
    key_jkt: str = ""


class VaultHoldersOut(StrictModel):
    """Who can pass the vault's key on to someone waiting."""

    #: The vault has a key yet (a zero-knowledge vault at kv ≥ 1).
    has_key: bool = False
    #: Members who hold a copy: each can grant with one passkey touch, and is emailed
    #: when someone has waited 15 minutes.
    people: list[str] = []
    #: Runners holding a copy that pass it on by themselves, every two minutes while online.
    keepers: list[str] = []


class VaultAttachmentOut(StrictModel):
    id: int
    #: Exactly one: the agent it serves, the workspace whose agents (and those below) it
    #: serves, the project whose member agents it serves, or the cloud runner whose own
    #: Claude credentials it holds (its id).
    agent: str | None = None
    workspace: str | None = None
    runner: str | None = None
    runner_name: str | None = None
    #: A project's address, `<workspace>/<handle>`: the vault serves its CURRENT member
    #: agents that lie in the vault's tree.
    project: str | None = None
    #: A project's member agents (slugs) the vault serves now ...
    served: list[str] = []
    #: ... and the ones it does not, because they lie outside the vault's tree (an agent of
    #: a sibling workspace that joined through a share).
    not_served: list[str] = []
    #: The project itself lies outside the vault's tree now, so it serves nobody.
    project_outside_tree: bool = False
    #: A runner's standing: "has" a copy of the vault's key, is "waiting" for one (a
    #: holder's passkey gives it), or "none" (no approved key it could hold one with).
    #: "" when it is not a runner, or the vault has no key yet.
    access: str = ""
    #: Where that runner's key lives: its ECDH key's store ("aws-kms", "kms-broker",
    #: "secure-enclave", "tpm", "software"), "" when it has none.
    key_place: str = ""


class VaultLogEntryOut(StrictModel):
    """One line of a workspace vault's log (`credentials/vault_log.py`). Never a value."""

    at: datetime
    #: "change" (someone changed the vault) or "read" (an agent or machine read a secret).
    kind: str
    #: The person's email, the agent's slug or the machine's name.
    who: str
    #: In words: the change's summary, or "read <secret>".
    what: str
    #: How or from where: "browser", "MCP tool", "canopy CLI"; the machine an agent read on.
    where: str = ""
    #: The turn an agent's read was for, when it said.
    turn_id: str = ""


class VaultSecretUseOut(StrictModel):
    """A runner credential list entry whose value a vault secret is (`claude-token:<key>`):
    the entry's name lives on the entry, so the vault shows it from there."""

    #: The name a person gave the token or key, e.g. `ace`; "" when unnamed.
    name: str
    #: `token` | `api_key`.
    kind: str
    #: The agent CLI it signs in (`claude-code`, `codex`, …).
    cli: str
    #: Its place in the list, from 1: the runner tries them in this order.
    position: int
    #: The account list's name, or the runner's when the list is its own.
    list_name: str
    account_list: bool
    #: A runner reading that list (and its workspace): its Credentials tab is where the entry is changed.
    runner: str
    runner_workspace: str


class VaultSecretRowOut(StrictModel):
    """One secret of a workspace vault as the Secrets table shows it. Never a value."""

    name: str
    updated_at: datetime | None = None
    #: The email of who last stored it, "" when unknown.
    updated_by: str = ""
    #: The newest read by an agent's turn or a runner (the same records as the vault's Log).
    last_read_at: datetime | None = None
    read_count: int = 0
    #: The runner credential entries it is the value of; empty for a secret put in by hand.
    used_by: list[VaultSecretUseOut] = []


class WorkspaceVaultOut(StrictModel):
    vault_id: str
    workspace: str
    name: str
    #: Its key version; 0 = no key yet.
    kv: int
    #: Locked: no agent's turn reads it; it opens only for an app's job while an approval is live.
    approved_jobs_only: bool = False
    #: Names only — never a value.
    secrets: list[str]
    #: The same secrets with when each changed and was last read.
    secret_rows: list[VaultSecretRowOut] = []
    attachments: list[VaultAttachmentOut]
    members: list[VaultMemberOut]
    you: str | None
    holders: VaultHoldersOut = VaultHoldersOut()
    #: Answering an attach: the emails of the people it adds as members (a dry run: would add).
    adds: list[str] = []


class VaultCreateIn(StrictModel):
    name: str
    #: Locked: no agent's turn reads it; it opens only for an app's job while an approval is live.
    approved_jobs_only: bool = False


class VaultRenameIn(StrictModel):
    name: str = Field(min_length=1, max_length=120)


class VaultAttachIn(StrictModel):
    agent: str | None = None
    workspace: str | None = None
    #: A project's address, `<workspace>/<handle>`.
    project: str | None = None
    #: A cloud runner's id: the vault then holds that box's Claude credentials.
    runner: str | None = None
    #: Attach nothing; answer who it would add as members (`adds`).
    dry_run: bool = False
    #: How many people this adds, as the dry run counted them. Required when it adds anyone.
    adds_people: int = 0


class VaultAgentLinkOut(StrictModel):
    linked: bool
    #: The role the link gives everyone with full access who is not an owner or admin.
    role: str


class VaultMembersOut(StrictModel):
    vault_id: str
    kind: str
    name: str
    agent_link: VaultAgentLinkOut
    members: list[VaultMemberOut]
    #: The caller's own role, or null when they are not a member.
    you: str | None
    holders: VaultHoldersOut = VaultHoldersOut()


class VaultMemberIn(StrictModel):
    email: str
    #: "admin" or "member" ("manage" / "use", the earlier words, still accepted).
    role: str = "member"


class VaultAgentLinkIn(StrictModel):
    linked: bool
    #: What the link gives everyone with full access who is not the agent's owner or an admin.
    role: str = "member"


class VaultKeeperPinsOut(StrictModel):
    """The keepers' shared record of whose key they trusted: a `zk1` value under the
    vault key at `kv`, bound to the name `~keeper-pins`. Empty `value` until a keeper
    first writes one. Write back over `version`."""

    value: str = ""
    kv: int = 0
    version: int = 0


class VaultKeeperPinsIn(StrictModel):
    kv: int
    #: The `version` the keeper read; 409 `keeper_pins_stale` if it moved since.
    expected_version: int
    value: str


class VaultKeeperRefusalIn(StrictModel):
    """One person a keeper would not pass the key on to (`credentials/keeper_refusals.py`)."""

    # Lenient on purpose: a box newer than canopy-web may say more, and a refusal that
    # does not parse is dropped, never the whole report.
    model_config = {**StrictModel.model_config, "extra": "ignore"}

    #: How the keeper's work names the vault: an agent's slug, or a workspace vault's
    #: binding id `vault:<uuid>` (its `agent_id`).
    vault: str
    user_id: int | str
    #: "key_changed" (their vault key is not the one the keepers' record pinned),
    #: "pin_conflict" (the record itself disagrees) or "not_pinned" (no record of their
    #: key). Anything else is dropped.
    reason: str
    #: Thumbprints: the key pinned for them (may be empty), and the key they have now.
    pinned_jkt: str = ""
    current_jkt: str


class VaultKeeperRefusalsIn(StrictModel):
    #: The runner's WHOLE current set: it replaces what this runner reported before
    #: (an empty list clears it).
    refusals: list[VaultKeeperRefusalIn] = Field(default_factory=list, max_length=5000)


class VaultKeeperRefusalsOut(StrictModel):
    #: How many were kept (unknown vaults, people and reasons are dropped).
    stored: int


class VaultKeeperRotateOut(StrictModel):
    """A vault waiting for a keeper to give it a fresh key (`Vault.keeper_rotate`)."""

    #: ECDH thumbprints of the machines the new key must not reach on a charter alone.
    leave_out: list[str]
    #: Every copy of the current key, with its holder's current public key.
    wraps: list[ZkWrapOut]
    #: Every value's ciphertext, by name, to re-encrypt under the new key.
    values: dict[str, str]
    #: Where the keeper posts the new key (`VaultKeeperRotateIn`).
    path: str
    #: Set when a rotation campaign asked for it (`credentials/rotation_campaigns.py`): its
    #: id, its entry for this vault, why, and whether holders with no allowed key are left out
    #: (`required`). Each row's `kem_algs` is already the campaign's. `report_path`: where the
    #: keeper says it could not rotate (`VaultKeeperRotationReportIn`).
    campaign: str = ""
    entry: str = ""
    reason: str = ""
    required: bool = False
    report_path: str = ""


class VaultKeeperRotationReportIn(StrictModel):
    ok: bool = False
    detail: str = Field(default="", max_length=400)


class VaultKeeperRotateIn(StrictModel):
    new_kv: int
    wraps: list[ZkWrapIn]
    values: list[ZkValueIn] = Field(default_factory=list)
    #: The vault's record, carried to the new key (`zk1` under it, name `~keeper-pins`).
    pins: str = ""


class VaultKeeperAgentOut(StrictModel):
    #: The agent's slug, or a workspace vault's name.
    agent: str
    #: What the key is bound to: the agent's id, or the workspace vault's binding id.
    agent_id: str
    kv: int
    #: This box's device key holding the wrap, and the wrap itself.
    device_key: str
    wrap: dict[str, Any]
    pending: list[ZkTargetOut]
    endorsements: list[ZkEndorsementOut]
    #: Where the keeper posts its copies.
    grant_path: str = ""
    #: Set for a workspace vault.
    vault_id: str = ""
    #: The keepers' shared record, and where to write it back.
    pins: VaultKeeperPinsOut = VaultKeeperPinsOut()
    pins_path: str = ""
    #: Signatures of fleet charters that were withdrawn: a keeper counts none of them,
    #: even one still in the vault's own record.
    withdrawn: list[str] = Field(default_factory=list)
    #: {user id: key successions, oldest first}: each signed by the key it replaced, so a
    #: keeper may follow them from a person's pinned key to their current one.
    successions: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    #: Set when the vault waits for a keeper to give it a fresh key.
    rotate: VaultKeeperRotateOut | None = None


class VaultKeeperRecipientOut(StrictModel):
    kind: str
    target: str
    public_jwk: dict[str, Any]
    runner_name: str = ""
    #: As `ZkRecipientOut` carries them, for a keeper that seals RSA: the RSA-4096 key and kid
    #: (a machine's once approved; a person's with `rsa_binding`), the policy list, and
    #: whether the machine's CLI reads zk-v3.
    rsa_public_jwk: dict[str, Any] | None = None
    rsa_kid: str = ""
    rsa_binding: dict[str, Any] | None = None
    kem_algs: list[str] | None = None
    reads_v3: bool | None = None


class VaultKeeperDelegatedRecordOut(StrictModel):
    kv: int
    device_key: str
    wrap: dict[str, Any]
    pins: VaultKeeperPinsOut = VaultKeeperPinsOut()
    withdrawn: list[str] = Field(default_factory=list)
    successions: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class VaultKeeperDelegatedOut(StrictModel):
    """A credential a person delegated to an agent, sealed to this box, that a machine
    which runs the agent is still waiting for. The box opens it, checks each waiting
    machine's endorsement, and re-seals it to `recipients` (all of them that it keeps)."""

    agent: str
    agent_id: str
    name: str
    #: This box's key the value is sealed to.
    device_jkt: str
    value_zk: str
    #: The digest of `value_zk`, to send back as `expect`.
    expect: str
    #: Everyone it may be sealed to now (the machines that run the agent, and its person).
    recipients: list[VaultKeeperRecipientOut]
    #: The targets (ECDH thumbprints) of the machines still waiting, and of each machine whose
    #: entry names only its RSA kid (a keeper that writes P-256 keeps it by its ECDH key).
    waiting: list[str]
    endorsements: list[ZkEndorsementOut]
    reseal_path: str
    #: The agent vault's signed record, for a box that holds its current key: this box's own
    #: copy of the key, the record's ciphertext, withdrawn charters and key successions. The
    #: box opens and verifies it, so a fleet charter in it can let a waiting fleet machine in
    #: even when no vault work for the agent came with this pass. None when the box holds no
    #: copy of the key.
    record: VaultKeeperDelegatedRecordOut | None = None


class FleetVouchWantedOut(StrictModel):
    """A live approval of the fleet this machine is in, whose signer has not approved the fleet's
    RSA key yet: the signed fields, the signer's public key and the RSA key's name
    (`apps/harness/fleet_vouches.py`)."""

    id: uuid.UUID
    tree_root: str
    fleet_id: str
    ecdh_jkt: str
    aws_account: str
    role_arn: str
    owner: str
    issued_at: str
    by_jkt: str
    by_public_jwk: dict
    sig: str
    rsa_kid: str


class FleetVouchIn(StrictModel):
    rsa_kid: str = Field(max_length=64)
    #: HMAC-SHA256, base64url: 43 characters.
    mac: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class FleetVouchOut(StrictModel):
    stored: bool


class VaultKeeperOut(StrictModel):
    agents: list[VaultKeeperAgentOut]
    delegated: list[VaultKeeperDelegatedOut] = Field(default_factory=list)
    fleet_vouches: list[FleetVouchWantedOut] = Field(default_factory=list)


class RunnerDelegatedCheckRowIn(StrictModel):
    repo: str = ""
    ok: bool
    detail: str = ""


class RunnerDelegatedCheckIn(StrictModel):
    """What a machine found probing a credential delegated to `agent` (vault entry `name`)."""

    agent: str
    name: str
    checks: list[RunnerDelegatedCheckRowIn] = Field(default_factory=list)
    #: What the provider said about the token's expiry (GitHub's header), if anything.
    provider_expires_at: dt.datetime | None = None
    #: The provider refused it outright (GitHub 401): it no longer works.
    error: str = ""


class RunnerDelegatedCheckOut(StrictModel):
    #: The entry's sentence after the report ("… no longer works — replace it").
    label: str


class DelegatedResealIn(StrictModel):
    #: The value re-sealed (`zks1:` or `zks3:`) to the machines that run the agent.
    value_zk: str
    #: `expect` from the keeper's work: the digest of the value this box opened.
    expect: str


class DelegatedResealOut(StrictModel):
    #: The machines that can open it now.
    machines: list[str]


class VaultKeeperGrantOut(StrictModel):
    granted: int


class ZkRotationLackOut(StrictModel):
    kind: Literal["device", "member"]
    target: str
    label: str = ""
    #: `no_rsa_key`, `rsa_key_not_approved`, `kms_without_rsa`, `downgrade`.
    reason: str
    detail: str = ""


class ZkRotationOut(StrictModel):
    """A rotation campaign's instruction to whoever holds the vault's key
    (`credentials/rotation_campaigns.py`). `due`: rotate now — every copy at the new key is
    one of each holder's `kem_algs`; `required` (immediate, or past the deadline): nothing
    new is written at the old key until it is rotated, and holders in `lacking` are left out."""

    campaign: str
    #: The campaign's entry for this vault: what a client reports on (`POST /api/crypto/rotation-entries/{id}/report`).
    entry: str
    reason: str
    mode: Literal["when_ready", "immediate"]
    required: bool
    due: bool
    state: str
    lacking: list[ZkRotationLackOut] = Field(default_factory=list)
    deadline: dt.datetime | None = None


class ZkStateOut(StrictModel):
    agent: str
    #: The Agent primary key as a string — bound into every AAD and HKDF info.
    agent_id: str
    enabled: bool
    kv: int
    wraps: list[ZkWrapOut]
    pending: list[ZkTargetOut]
    rotation_recommended: bool = False
    #: Set while a rotation campaign covers the vault and has not rotated it yet.
    rotation: ZkRotationOut | None = None
    #: name → `zk1:` ciphertext (or `zks1:` sealed to recipients), only with
    #: `?values=true` (each read is logged).
    values: dict[str, str] | None = None
    #: Names of values sealed to the readers of the moment they were made (`zks1`/`zks3`)
    #: rather than under the vault key: at kv 0 (no key yet) every value, which making the key
    #: re-encrypts; after, ones left to convert (`GET /api/vault-grants/locked`).
    sealed: list[str] = []
    #: Names of credentials a person delegated to the agent: sealed to the machines that
    #: run it, never under the vault key, so no member reads, converts or rotates them.
    delegated: list[str] = []
    #: The keepers' record (`~keeper-pins` under the vault key): a browser that grants
    #: someone records the key it granted to, so keepers trust it from then on.
    pins: VaultKeeperPinsOut = VaultKeeperPinsOut()


class ZkValuesOut(StrictModel):
    kv: int
    names: list[str]


class ZkRecipientOut(StrictModel):
    """A principal a `zks1` value may be sealed to (zk-v1 §6). `target` is what
    the seal binds: a device's ECDH thumbprint, or a member's user id."""

    kind: Literal["device", "member"]
    target: str
    label: str = ""
    public_jwk: dict[str, Any]
    #: RFC 7638 thumbprint of `public_jwk` — what an endorsement signs.
    key_jkt: str
    #: Its RSA-4096 key, when it has one a writer may use (a machine's once approved): the
    #: JWK and its kid — a machine's target in a zks3 entry, and what an endorsement v3 names.
    rsa_public_jwk: dict[str, Any] | None = None
    rsa_kid: str = ""
    #: A person's: their P-256 key's es256 signature over the RSA key, {sig_alg, by_kid, sig}
    #: over `canopy-vault/v3/rsa-key|<user id>|<P-256 jkt>|rsa-oaep-4096|<RSA kid>`.
    rsa_binding: dict[str, Any] | None = None
    #: What a writer may seal to it, preferred first (`CRYPTO_POLICY` for its kind of principal).
    kem_algs: list[str] | None = None
    #: A machine's: its canopy CLI reads zk-v3 (`zks3`); a value is zks3 only if every machine does.
    reads_v3: bool | None = None


class ZkEndorsementOut(StrictModel):
    """A person's §7 signature that `key_jkt` may read this agent. With `v: 3` (zk-v3 §7)
    `key_jkt` is the endorsed key's kid and `by_jkt` the kid of the key that signed."""

    kind: Literal["device", "member"]
    target: str
    key_jkt: str
    by: str
    by_email: str = ""
    by_jkt: str
    by_public_jwk: dict[str, Any] | None = None
    sig: str
    #: 3 for an endorsement v3; absent for v1.
    v: int | None = None
    key_alg: str | None = None
    sig_alg: str | None = None
    #: An rsa-pss-4096 endorsement: the endorser's P-256 key and its binding of the RSA key
    #: that signed (`by_public_jwk`), to follow from a P-256 key the reader trusts.
    by_ec_public_jwk: dict[str, Any] | None = None
    by_rsa_binding: dict[str, Any] | None = None
    #: The agent the signature was made for, when it is not the one being read
    #: (a keeper's workspace-vault work verifies an attached agent's endorsement).
    agent_id: str = ""


class ZkRecipientsOut(StrictModel):
    """Everything a writer needs to seal a value without the vault key: who may
    read the agent, and who vouched for each. Public keys and signatures only."""

    agent: str
    agent_id: str
    kv: int
    recipients: list[ZkRecipientOut]
    endorsements: list[ZkEndorsementOut]
    #: Declared names (Agent.runtime_secrets), and which of them hold a value now.
    declared: list[str]
    stored: list[str]
    #: Your own copy of the vault key at `kv` (a member wrap), while you are a member of the
    #: agent's vault; null otherwise. Who holds it writes a value as `zk1` under the vault key.
    my_wrap: dict | None = None


class ZkEndorsementIn(StrictModel):
    kind: Literal["device", "member"]
    target: str = Field(max_length=64)
    #: The endorsed key's thumbprint (v3: its kid).
    key_jkt: str = Field(max_length=64)
    #: Thumbprint of the signer's vault key — must be the caller's own (v3: the kid of the
    #: key that signed, their P-256 key for es256 or their RSA key for rsa-pss-4096).
    by_jkt: str = Field(max_length=64)
    sig: str = Field(max_length=700)
    #: 3 for an endorsement v3 (zk-v3 §7): signed over `canopy-vault/v3/endorse|<agent>|
    #: <kind>|<target>|<key_alg>|<key_kid>|<sig_alg>`. Absent: v1.
    v: int | None = None
    key_alg: str | None = Field(default=None, max_length=24)
    sig_alg: str | None = Field(default=None, max_length=16)


class ZkEndorsementsIn(StrictModel):
    endorsements: list[ZkEndorsementIn]


class ZkEndorsementsOut(StrictModel):
    stored: int


class SecretRequestIn(StrictModel):
    #: A secret name the agent declares in its vault.
    name: str = Field(max_length=200)
    #: One line for the person answering: why the agent needs it.
    reason: str = Field(default="", max_length=300)
    used_for: str = Field(max_length=500, description=(
        "What the value will be used for, exactly: which service, which calls, reading or changing what. "
        "Shown on the card."))
    also_opens: str = Field(max_length=500, description=(
        "What else this value opens beyond that use: every account, project or action its holder could reach, and "
        "why a narrower one will not do. Look it up where the value is made; write \"nothing else\" only when that "
        "is so. Shown on the card."))


class SecretRequestOut(StrictModel):
    """A request carries NO value — a name, a reason, what it is for, what else it opens, and a status."""

    id: str
    #: The same id, under the name the chat's seal card is found by.
    secret_request_id: str
    agent: str
    name: str
    reason: str = ""
    #: What the agent said the value is for, and what else it opens. Blank on a request made before both were asked.
    used_for: str = ""
    also_opens: str = ""
    #: open | fulfilled | cancelled | expired
    status: str
    #: Whether the agent holds any value for `name` now.
    has_value: bool
    session_id: str | None = None
    created_at: datetime
    expires_at: datetime
    fulfilled_at: datetime | None = None
    fulfilled_by_email: str = ""
    #: What to tell the person, for the agent to relay.
    message: str = ""


class SecretRequestValueIn(StrictModel):
    #: The agent's current vault-key version (409 `zk_kv_mismatch` otherwise).
    kv: int
    #: `zks1:` sealed in the answerer's browser (zk-v1 §6). Nothing else.
    value_zk: str


class BootstrapReportIn(StrictModel):
    """Posted BY a box at the end of its bootstrap pass, per agent.

    Booleans the box OBSERVED, not configuration it read back. `mailbox_ok`
    specifically means a gmail call was attempted and succeeded — the one thing
    a credentials screen can never tell you."""

    runner_name: str
    client_creds_ok: bool = False
    mailbox_ok: bool = False
    gog_client: str = ""
    #: The client the agent's turns present, and whether the mailbox works under
    #: it. `turn_ready` is None from a box that did not check — never False,
    #: which would report a healthy agent as broken.
    turn_client: str = ""
    turn_ready: bool | None = None
    #: Did the agent's secrets materialize (`canopy cred sync` writing its .env)? None
    #: from a box that did not say — never False.
    env_ok: bool | None = None
    detail: str = ""


class BootstrapReportOut(StrictModel):
    runner_name: str = ""
    client_creds_ok: bool = False
    mailbox_ok: bool = False
    gog_client: str = ""
    turn_client: str = ""
    turn_ready: bool | None = None
    env_ok: bool | None = None
    detail: str = ""
    reported_at: datetime | None = None
    #: What stands against "ready", in plain words with the step that fixes each: the
    #: agent's code could not be brought up to date there, the report is older than the
    #: agent's newest credential change, or the agent has no canopy login. Empty: none known.
    problems: list[str] = []


class VaultWaitOut(StrictModel):
    """One vault a person waits in until someone who manages it confirms their key."""

    #: "agent" or "workspace".
    kind: str
    vault_id: str
    #: The vault's workspace.
    workspace: str
    #: An agent's vault: the agent's slug.
    agent: str | None = None
    #: The agent's slug, or the workspace vault's name.
    name: str
    #: "key_changed" or "pin_conflict".
    reason: str
    #: A keeper reported it (else it is inferred from their key having been replaced).
    reported: bool = False
    #: Thumbprints of the key(s) keepers had pinned for them here.
    pinned_jkts: list[str] = []
    #: You are an owner or admin of this vault.
    manages: bool = False
    #: You can grant it now: you manage it and hold a copy of its current key.
    can_grant: bool = False
    #: Who can: its owners and admins holding a copy of its current key.
    granters: list[str] = []


class MyVaultGrantOut(StrictModel):
    """One vault you manage with someone or some machine waiting for a copy of its key."""

    #: "agent" or "workspace".
    kind: str
    vault_id: str
    #: The vault's workspace.
    workspace: str
    #: An agent's vault: the agent's slug.
    agent: str | None = None
    #: The agent's slug, or the workspace vault's name.
    name: str
    kv: int
    #: You can grant them now: you manage the vault (and, for an agent's vault, the agent)
    #: and hold a copy of its current key.
    can_grant: bool
    #: Why you cannot, when you cannot: "no_copy" (you hold no copy of its current key)
    #: or "not_agent_admin" (you manage the vault but not the agent). "" when you can.
    reason: str = ""
    #: Who can grant it now: its owners and admins holding a copy of its current key.
    granters: list[str] = []
    #: Exactly what Grant pending on the vault's page would wrap to.
    pending: list[ZkTargetOut] = []


class MyVaultGrantsOut(StrictModel):
    """Every vault you manage where someone or some machine waits for its key."""

    vaults: list[MyVaultGrantOut] = []


class MyLockedValuesOut(StrictModel):
    """One agent vault you manage that still holds values locked to the readers of the moment
    they were made (`zks1`/`zks3`) rather than under its key (names only, never a value)."""

    vault_id: str
    workspace: str
    agent: str
    kv: int
    #: Sealed to you: your browser re-encrypts them under the vault key (when `can_convert`).
    yours: list[str] = []
    #: Sealed to other people, not to you: one of `others_can` converts them.
    others: list[str] = []
    others_can: list[str] = []
    #: Sealed to no person, only to machines: no browser opens them. Set each again (or, for the
    #: agent's canopy login, rotate it): the new value enters under the vault key.
    machines_only: list[str] = []
    #: You can convert `yours` now: you manage the vault and the agent and hold a copy of its key.
    can_convert: bool = False
    #: Why you cannot: "no_copy" or "not_agent_admin" ("" when you can, or nothing is yours).
    reason: str = ""


class MyLockedValuesListOut(StrictModel):
    """Every agent vault you manage that still holds locked values."""

    vaults: list[MyLockedValuesOut] = []


class PersonVaultWaitsOut(StrictModel):
    """A person whose vault key changed, and every vault you can see them wait in."""

    user_id: int
    email: str
    name: str = ""
    #: Their current vault key's thumbprint ("" when they have none).
    key_jkt: str = ""
    #: When their current vault key was made.
    key_changed_at: datetime | None = None
    #: They started over with a new vault key (rather than set up their first).
    replaced: bool = False
    #: How their current key was set up, from canopy-web's records: fresh start or
    #: first key, passkey or passphrase, browser, date. "" for a key made before this.
    key_setup: str = ""
    #: The confirm page, under the workspace asked about.
    confirm_url: str = ""
    vaults: list[VaultWaitOut] = []


class AgentVaultMintOut(StrictModel):
    """A value canopy-web made at the agent's request, locked to the asking machine alone
    (`apps/agents/credentials/agent_mints.py`). That machine opens `value_sealed` (zks1/zks3, its
    own entry) with its device key, unwraps the vault key from `wrap` (its own copy at `kv`),
    encrypts the value `zk1` under it, bound to `agent_id`, `name` and `kv`, and stores it with
    `PUT /api/agents/{agent}/vault/mints/{id}` before `expires_at`. Never a plaintext."""

    id: uuid.UUID
    agent: str
    agent_id: str
    name: str
    kv: int
    value_sealed: str
    wrap: dict[str, Any]
    #: It replaces the value stored under `name` (the agent's own login); else it only adds.
    replaces: bool = False
    expires_at: dt.datetime


class AgentVaultMintStoreIn(StrictModel):
    """The value, `zk1` under the agent's vault key at `kv` (the current one)."""

    kv: int
    value_zk: str


class AgentVaultMintStoreOut(StrictModel):
    name: str
    kv: int
    stored_at: dt.datetime
    #: What storing it did beyond the vault: for the agent's own login, the rotation (whether the
    #: old token was found and when it stops working).
    detail: str = ""
