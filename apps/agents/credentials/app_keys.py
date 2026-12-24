"""A person's copies of apps' keys, kept when they replace their own vault key.

An app vault (`Vault.APP`, docs/architecture/app-encryption.md) opens only for people: no keeper passes its key on
to a new vault key, as one does for an agent's or a workspace's. So the browser replacing the key opens each copy
with the old one, wraps it to the new one, and sends them WITH the new key (`zk.put_keyset`): one transaction, so
there is no moment in which the only copy of an app's key is gone. A replacement that would leave an app's data with
nobody able to open it is refused unless the person says they accept that.

A copy is theirs whether or not the app's roles admit them today: a role taken away by mistake and given back must
find it still there. Holding it gives nothing without the role, which the server asks for on every read."""
from __future__ import annotations

from apps.agents.models import Vault, VaultKeyWrap
from apps.common import crypto_policy
from apps.passkeys.models import UserVaultKeyset

from . import rotation_campaigns, vault_engine, vault_members, workspace_vaults


def _held(user) -> list[VaultKeyWrap]:
    """The copies `user` holds at each app vault's current key."""
    rows = (VaultKeyWrap.objects.filter(kind="member", user=user, vault__kind=Vault.APP)
            .select_related("vault__workspace").order_by("vault__name", "vault_id"))
    return [w for w in rows if w.kv == w.vault.kv]


def _others(wrap: VaultKeyWrap) -> list[str]:
    """Everyone else who holds this app's key now and may still use it: who can let the person back in."""
    rows = (VaultKeyWrap.objects.filter(vault_id=wrap.vault_id, kv=wrap.kv, kind="member")
            .exclude(user_id=wrap.user_id).select_related("user"))
    return sorted(w.user.email for w in rows if vault_members.role_of(wrap.vault, w.user) is not None)


def mine(user) -> list[dict]:
    return [{"vault_id": str(w.vault_id), "binding_id": workspace_vaults.binding_id(w.vault), "name": w.vault.name,
             "workspace": w.vault.workspace_id, "kv": w.kv, "wrap": w.wrap, "others": _others(w)}
            for w in _held(user)]


def before_replace(user, copies: list[dict], *, leave: bool) -> None:
    """Called in the transaction that replaces `user`'s vault key, before their old copies go: 409
    `app_data_at_stake` when an app's data would open for nobody. Locks the vaults, so two holders replacing
    their keys at once cannot each count on the other."""
    from .zk import ZkError  # cycle: zk -> app_keys  # noqa: PLC0415

    list(Vault.objects.select_for_update()
         .filter(pk__in=VaultKeyWrap.objects.filter(kind="member", user=user, vault__kind=Vault.APP).values("vault_id"))
         .order_by("pk"))
    held = {str(w.vault_id): w for w in _held(user)}
    sent = {str(c["vault_id"]): c for c in copies}
    if set(sent) - set(held) or len(sent) != len(copies):
        raise ZkError(422, "app_key_copies", "send one copy for each app whose key you hold, and no other")
    if any(c["kv"] != held[vid].kv for vid, c in sent.items()):
        raise ZkError(409, "zk_kv_mismatch", "an app's key was changed meanwhile: try again. Nothing was changed.")
    lost = [w.vault.name for vid, w in held.items() if vid not in sent and not _others(w)]
    if lost and not leave:
        raise ZkError(409, "app_data_at_stake",
                      f"only you can open the encrypted data of {', '.join(lost)}, and the new key would not: unlock "
                      "your current key to carry it over. Nothing was changed.")


def after_replace(user, copies: list[dict]) -> None:
    """Store the carried copies, each checked against the new key, in the transaction `before_replace` opened."""
    if not copies:
        return
    ks = UserVaultKeyset.objects.get(user=user)
    for c in copies:
        vault = Vault.objects.get(pk=c["vault_id"])
        what = f"app_copies[{vault.name}]"
        wrap = vault_engine.check_wrap_for(c["wrap"], ks.public_jwk, crypto_policy.PERSON, what,
                                           rsa_jwk=vault_engine.member_rsa(ks))
        store = workspace_vaults.store_of(vault)
        rotation_campaigns.check_floor(store, wrap["alg"], crypto_policy.PERSON, what)
        vault_engine.save_wraps([VaultKeyWrap(vault=vault, kv=c["kv"], kind="member", user=user, wrap=wrap)], user, store)
