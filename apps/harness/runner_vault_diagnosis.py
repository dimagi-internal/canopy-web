"""Why a cloud runner can or cannot open the vaults that hold its Claude credentials.

A box reads its credentials with `GET …/credential/resolve` (`runner_vault_resolve`): each
vault serving it, with the copy of the vault key held by the ONE device key its request
proves (`wrap: null` when that key holds none). When that comes back empty the box can only
say "no copy", which reads as "nobody gave it one" whatever the cause, and the causes differ:
the vault no longer serves the runner (`workspace_vaults.serving_runners`), its owner is not a
member, no key of it holds a copy at the vault's key version, the copy is on a different key
of it than the one the box proves, or the copy is wrapped to an RSA key it does not carry.

`diagnose` answers which, from the same functions the resolve uses, for the runner's owner or
administrators (`GET /api/harness/runners/{id}/vault-diagnosis`): no value and no key leaves
here, only which key holds what, and when each was last used to sign in.
"""
from __future__ import annotations

from apps.common.crypto_registry import RSA_OAEP_4096

from .models import RunnerDeviceKey


def proving_key(keys: list) -> RunnerDeviceKey | None:
    """The key the box signs in with now: the active one used last (`_box_key` stamps it)."""
    used = [k for k in keys if k.status == RunnerDeviceKey.ACTIVE and k.last_used_at]
    return max(used, key=lambda k: k.last_used_at, default=None)


def diagnose(runner) -> list[dict]:
    from apps.agents.credentials import vault_members, workspace_vaults  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import Vault, VaultAttachment, VaultKeyWrap  # noqa: PLC0415 — agents imports harness

    keys = list(RunnerDeviceKey.objects.filter(runner=runner).order_by("created_at"))
    proving = proving_key(keys)
    out = []
    for a in (VaultAttachment.objects.filter(runner=runner, vault__kind=Vault.WORKSPACE)
              .select_related("vault").order_by("created_at", "pk")):
        v = a.vault
        attached = workspace_vaults.attached_runners(v)
        serving = workspace_vaults.serving_runners(v)
        serves = any(r.pk == runner.pk for r in serving)
        members = vault_members.member_ids(v)
        copies = {w.device_key_id: w for w in VaultKeyWrap.objects.filter(
            vault=v, kind=VaultKeyWrap.DEVICE, device_key__runner=runner)}
        rows = []
        for k in keys:
            w = copies.get(k.pk)
            wrap = (w.wrap or {}) if w else {}
            rows.append({
                "id": str(k.pk), "kind": k.kind, "label": k.label, "status": k.status,
                "proves_now": proving is not None and k.pk == proving.pk,
                "aws_role": bool(k.role_arn), "ecdh": (k.ecdh_jkt or "")[:12], "rsa_kid": k.rsa_kid or "",
                "works_for_a_member": vault_members.person_of_device(k) in members,
                "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                "copy": None if w is None else {
                    "kv": w.kv, "current": w.kv == v.kv, "alg": wrap.get("alg") or "",
                    "kid": wrap.get("kid") or "",
                    "opens_with_its_rsa": wrap.get("alg") != RSA_OAEP_4096 or wrap.get("kid") == k.rsa_kid},
            })
        out.append({"vault_id": str(v.pk), "name": v.name, "kv": v.kv, "serves_this_runner": serves,
                    "first_runner": attached[0].name if attached else "", "keys": rows,
                    "verdict": _verdict(v, serves, attached, proving, rows)})
    return out


def _verdict(vault, serves: bool, attached: list, proving, rows: list[dict]) -> str:
    if not vault.kv:
        return "the vault has no key yet: whoever manages it makes one"
    if not serves:
        first = attached[0].name if attached else "nobody"
        return (f"the vault does not serve this runner: it is outside the boundary of the vault's first "
                f"runner ({first}), so its copy is handed to nobody")
    if proving is None:
        return "no active key of this runner has signed in yet"
    mine = next(r for r in rows if r["id"] == str(proving.pk))
    current = [r for r in rows if r["copy"] and r["copy"]["current"]]
    if not mine["works_for_a_member"]:
        return "the person this runner works for is not a member of the vault"
    if mine["copy"] is None or not mine["copy"]["current"]:
        if current:
            elsewhere = ", ".join(f"{r['kind']} key {r['id'][:8]}" for r in current)
            return (f"the box signs in with key {mine['id'][:8]}, which holds no copy at key version "
                    f"{vault.kv}; the copy is on {elsewhere} of this runner")
        return f"no key of this runner holds a copy at key version {vault.kv}"
    if not mine["copy"]["opens_with_its_rsa"]:
        return (f"its copy is wrapped to RSA key {mine['copy']['kid'] or '?'}, not the key it carries "
                f"({mine['rsa_kid'] or 'none'})")
    return "ok: the key the box signs in with holds a current copy it can open"
