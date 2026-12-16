"""Alert source `vault_grant_waiting`: someone (or their machine) waits for a vault's key
that only a PERSON who holds it can pass on — the person-side twin of `vault_key_missing`.

Under zero-knowledge canopy-web cannot hand a vault key to a newly approved machine, a
new admin, or a person whose key changed: a holder grants it in their browser, one
passkey touch. `credentials/zk_notify.py` decides WHEN a wait is worth a person (its
sweep: after `GRACE`, when no keeper passed the key on; at once for a changed key) and
WHO is asked (`_message`: the case, and what to check before granting). This source is
how they are told — it used to be an email of zk_notify's own.

ONE alert per wait: a `ZkGrantNotice` row, which is one per (vault, kind, target, kv).
The sweep raises it the moment it is due (`alerts.raise_now`) and writes what it said
onto the row (`notified`, with `unified` naming this kind). Reconcile reads only those
rows, so a wait that zk_notify had already emailed before this source existed is never
told a second time. It resolves when the sweep closes the row (`cleared_at`): the key
reached the target, or it stopped qualifying (left the vault, a rotation moved `kv` on —
a wait at the new kv is a new row and a new alert).

Who is asked, and who can close it:

* the vault's admins who hold its key (`zk_notify.holders` / `workspace_holders`): a
  blocking alert, told to each of them in the workspace's tree. Action `grant` — a link
  to the vault's Zero-knowledge section, or for a person with a NEW key, to the page
  where an admin confirms it is really theirs — plus dismiss (they don't expect the
  person; nothing is granted).
* a machine its own person can grant (they hold a copy of the key): handed to that
  person alone (`handler_user`), told once; nobody else is asked.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model

from apps.attention.alerts import DISMISS, Action, Raise

from .credentials import zk_notify
from .models import ZkGrantNotice

KIND = "vault_grant_waiting"
SEVERITY = "blocking"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("grant", "dismiss")


def subject_key(notice) -> str:
    return f"vault_grant:{notice.pk}"


def raise_for(notice) -> Raise | None:
    """The alert a notice the sweep told through this source stands for, from what it
    wrote on the row (`zk_notify._tell`)."""
    told = notice.notified or {}
    if told.get("unified") != KIND or not told.get("workspace"):
        return None
    scopes = [f"workspace:{told['workspace']}"]
    scopes += [f"agent:{told['agent']}"] if told.get("agent") else []
    scopes += [f"vault:{notice.vault_id}"] if notice.vault_id else []
    to = told.get("to")
    return Raise(
        subject_key=subject_key(notice),
        workspace=told["workspace"],
        title=told.get("title") or "Someone is waiting for a vault's key",
        url=told.get("url") or "",
        scopes=tuple(scopes),
        body=told.get("body") or "",
        fingerprint=f"{notice.kind}:{notice.target}:kv{notice.kv}:{told.get('why', '')}",
        # Their own machine, which they can finish themselves: theirs alone.
        handler_user=to[0] if isinstance(to, list) and len(to) == 1 else None,
    )


def reconcile(now) -> list[Raise]:
    out = []
    for notice in (ZkGrantNotice.objects.filter(cleared_at__isnull=True, notified__unified=KIND)
                   .order_by("first_seen_at")):
        r = raise_for(notice)
        if r is not None:
            out.append(r)
    return out


def _notice_of(alert):
    head, _, pk = alert.subject_key.partition(":")
    if head != "vault_grant" or not pk.isdecimal():
        return None
    return ZkGrantNotice.objects.filter(pk=int(pk)).select_related("agent", "vault").first()


def _askable(notice) -> list:
    """Who may act on it: the people it was handed to, else the vault's admins who hold
    its key NOW (one who has lost their copy, or their admin, is no longer asked)."""
    to = (notice.notified or {}).get("to")
    if isinstance(to, list):
        return list(get_user_model().objects.filter(pk__in=to, is_active=True))
    if notice.agent_id is not None:
        return zk_notify.holders(notice.agent)
    return zk_notify.workspace_holders(notice.vault)


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    notice = _notice_of(alert)
    if notice is None or notice.cleared_at is not None:
        return []
    if all(p.pk != user.pk for p in _askable(notice)):
        return []
    told = notice.notified or {}
    label = "Confirm their new key" if told.get("why") == zk_notify._NEW_KEY else "Review and grant"
    return [Action("grant", label, True, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    """`grant` is a link (granting is a passkey step in the browser); dismiss is the
    framework's. Nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
