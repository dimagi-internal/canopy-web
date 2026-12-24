"""Alert source `vault_rotation_dropped`: a rotation campaign gave a vault a new key and
left holders out of it — people or machines with no key of an algorithm the campaign
allows (`rotation_campaigns.finish_vault`, never a downgrade). They can no longer read
anything written to the vault from now on, until they are given access again.

ONE alert per rotated vault: a `RotationItem` whose `dropped` is not empty. The
post-rotation step (`rotation_campaigns.settle` → `announce_drops`) raises it at once
(`alerts.raise_now`); it sends no email of its own. Reconcile re-reads only items that
already have one of these alerts, so a vault whose drops were emailed before this source
existed is never told a second time.

It closes itself (reconcile) once no dropped holder is still out: each one either holds
a copy of the vault's current key again, or is no longer entitled to one (left the
vault, the machine stopped working for it). The body names only those still out.

Who is told, and who can close it:

* the vault's owners and admins (`vault_members`): a blocking alert, told to those in
  the workspace's tree. Action `give_access` — a link to the vault, where an owner or
  admin gives a returning holder a copy once they have an allowed key — plus dismiss
  (they are not coming back). The fingerprint is who is still out, so a dismiss sticks
  while that set only shrinks.
* each dropped PERSON who is not an admin: told once when it is raised
  (`announce_drops`), and offered a link to the vault with how to get back in, which
  does not close it (an admin's copy does).
"""
from __future__ import annotations

import uuid

from apps.attention.alerts import DISMISS, Action, Raise
from apps.attention.models import Alert
from apps.workspaces import links as wslinks

from .credentials import rotation_campaigns, vault_members
from .models import RotationItem, Vault

KIND = "vault_rotation_dropped"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("give_access", "dismiss")


def subject_key(item) -> str:
    return f"vault_rotation:{item.pk}"


def _name(vault: Vault) -> str:
    if vault.kind == Vault.AGENT:
        return f"{vault.agent.display_name or vault.agent.slug}'s saved logins"
    return f"The {vault.name} vault"


def _path(vault: Vault) -> str:
    if vault.kind == Vault.AGENT:
        return wslinks.scoped_path(vault.workspace_id, f"/agents/{vault.agent.slug}/settings/security#cred-zk")
    return wslinks.scoped_path(vault.workspace_id, f"/vaults/{vault.pk}")


def still_out(item, vault: Vault) -> list[dict]:
    """The dropped holders (`item.dropped`) who are still entitled to the vault's key and
    hold no copy of its current one."""
    store = rotation_campaigns.store_of(vault)
    held = {(kind, str(key)) for kind, key, *_ in rotation_campaigns.holders(store)}
    entitled = ({("device", str(k.pk)) for k in store.eligible_devices()}
                | {("member", str(ks.user_id)) for ks in store.eligible_members()})
    return [d for d in item.dropped
            if (d["kind"], str(d["target"])) in entitled and (d["kind"], str(d["target"])) not in held]


def raise_for(item, vault: Vault) -> Raise | None:
    out = still_out(item, vault)
    if not out:
        return None
    lines = [f"- {d['label']} ({'machine' if d['kind'] == 'device' else 'person'}): {d['detail']}. "
             f"To restore: {d['restore']}." for d in out]
    who = "\n".join(f"- {d['label']}" for d in out)
    body = (f"The lock on {_name(vault)} was changed, and these could not be given the new key:\n{who}\n"
            "They cannot open anything saved there from now on. If they still should, give them access again.")
    details = f"Rotation campaign: {item.campaign.reason}\n" + "\n".join(lines)
    scopes = [f"workspace:{vault.workspace_id}", f"vault:{vault.pk}"]
    if vault.kind == Vault.AGENT:
        scopes.insert(1, f"agent:{vault.agent.slug}")
    return Raise(
        subject_key=subject_key(item),
        workspace=vault.workspace_id,
        title=f"{len(out)} lost access to {_name(vault)}",
        url=_path(vault),
        scopes=tuple(scopes),
        body=body,
        details=details,
        # Who is still out: one coming back is a change, never a reopen of a dismiss.
        fingerprint="out:" + ",".join(sorted(f"{d['kind']}:{d['target']}" for d in out)),
    )


def _item_pk(subject: str) -> uuid.UUID | None:
    head, _, pk = subject.partition(":")
    if head != "vault_rotation":
        return None
    try:
        return uuid.UUID(pk)
    except ValueError:
        return None


def _items(item_ids):
    return (RotationItem.objects.filter(pk__in=list(item_ids), kind=RotationItem.VAULT)
            .exclude(dropped=[]).select_related("campaign", "vault__agent", "vault__workspace"))


def reconcile(now) -> list[Raise]:
    keys = Alert.objects.filter(kind=KIND, status__in=[Alert.OPEN, Alert.DISMISSED]).values_list(
        "subject_key", flat=True)
    ids = [pk for pk in map(_item_pk, keys) if pk is not None]
    out = []
    for item in _items(ids):
        r = raise_for(item, item.vault)
        if r is not None:
            out.append(r)
    return out


def _item_of(alert):
    pk = _item_pk(alert.subject_key)
    return None if pk is None else _items([pk]).first()


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    item = _item_of(alert)
    if item is None:
        return []
    member = vault_members.members(item.vault).get(user.pk)
    if member is not None and vault_members.is_admin(member.role):
        return [Action("give_access", "Give them access again", True, href=alert.url), DISMISS]
    if any(d["kind"] == "member" and str(d["target"]) == str(user.pk) for d in still_out(item, item.vault)):
        return [Action("get_back_in", "How to get back in", False, href=alert.url)]
    return []


def perform(alert, user, action_id) -> None:
    """Both actions are links (giving a copy is a passkey step in the browser); dismiss is
    the framework's. Nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
