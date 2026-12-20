"""Alert source `vault_grant_waiting`: people (or their machines) wait for vault keys that
only a PERSON who holds them can pass on — the person-side twin of `vault_key_missing`.

Under zero-knowledge canopy-web cannot hand a vault key to a newly approved machine, a
new admin, or a person whose key changed: a holder grants it in their browser, one
passkey touch. `credentials/zk_notify.py` decides WHEN a wait is worth a person (its
sweep: after `GRACE`, when no keeper passed the key on; at once for a changed key) and
what each wait says (`_message`). It records that on the wait's `ZkGrantNotice` row
(`notified`, with `unified` naming this kind). This source turns those rows into alerts.

ONE alert per PERSON WHO CAN ACT, summarising every wait on them across every vault
("10 vaults are waiting on you: …"), never one alert per wait: one vault getting its first
key can leave dozens of members and machines waiting, and each holder is asked once.

* Who is asked about a wait: the people it was handed to (`to`: a machine its own person
  can grant, who alone is asked), else the vault's admins who hold its key NOW
  (`zk_notify.holders` / `workspace_holders`). A member who holds no key, or holds a copy
  but cannot grant, is never asked. The person waiting is not told: there is nothing
  they can do.
* The alert is handed to that person (`handler_user`), so the framework emails them once
  when it is raised or reopened (`alerts._assign`), and the blocking fan-out to the
  workspace tree (`alerts.notify_new_blocking`) never sends it a second time.
* When a sweep adds waits to a summary that is already open, the sweep emails its person
  once for all of them (`notify_grown`): at most one email per person per sweep.
* Its link is `grant_all_url`: one page that grants everything listed.

It resolves when every wait it lists is closed (`cleared_at`: the key reached the target,
or it stopped qualifying). Action `grant` (a link) plus dismiss, offered to its person.
"""
from __future__ import annotations

from collections import defaultdict

from django.contrib.auth import get_user_model

from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces import links as wslinks

from .credentials import zk_notify
from .models import ZkGrantNotice

KIND = "vault_grant_waiting"
SEVERITY = "blocking"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("grant", "dismiss")

SUBJECT_PREFIX = "vault_grant:user:"

#: The one page where a person grants every wait on them, across all their vaults, with one
#: passkey touch: a workspace-relative path (`/w/<ws>` is added). None: no such page, and
#: `grant_all_url` links the per-vault place instead.
GRANT_ALL_PATH: str | None = None


def subject_key(user_id: int) -> str:
    return f"{SUBJECT_PREFIX}{int(user_id)}"


def grant_all_url(items: list[dict], workspace=None) -> str:
    """The ONE link a person's summary carries: the grant-everything page when there is one
    (`GRANT_ALL_PATH`, under `workspace`), else the per-vault place of the first wait listed
    (a single wait's own link, which for a person with a new key is their confirm page)."""
    if GRANT_ALL_PATH:
        scoped = wslinks.scoped_path_or_none(workspace, GRANT_ALL_PATH)
        if scoped:
            return scoped
    return next((i["url"] for i in items if i.get("url")), "") or "/"


def _phrase(told: dict) -> str:
    """One wait, as a line of a summary."""
    why, person, machine = told.get("why", ""), told.get("person", ""), told.get("machine", "")
    if why == zk_notify._NEW_KEY:
        return f"{person} has a new vault key (confirm it is theirs)"
    if why == zk_notify._FIRST_TIME:
        return f"{person} is joining for the first time"
    if why == zk_notify._ROTATED:
        return f"{person} is waiting for the new key"
    if why == zk_notify._OWN_MACHINE:
        return f"your machine {machine}"
    if why == zk_notify._MACHINE:
        return f"{person}'s machine {machine}" if person else f"machine {machine}"
    return (told.get("title") or "someone is waiting").removeprefix("Canopy vault · ")


def summary(items: list[dict]) -> tuple[str, str]:
    """(title, body) of one person's summary. One wait keeps its own words (they say what
    to check before granting); several are listed by vault."""
    if len(items) == 1:
        return items[0].get("title") or "Someone is waiting for a vault's key", items[0].get("body") or ""
    by_vault: dict[str, list[dict]] = defaultdict(list)
    for i in items:
        by_vault[i.get("what") or i.get("agent") or "a vault"].append(i)
    n = len(by_vault)
    title = (f"{n} vaults are waiting on you" if n > 1
             else f"{len(items)} people and machines are waiting for {next(iter(by_vault))}'s key")
    lines = [f"• {what}: " + "; ".join(_phrase(i) for i in waits) for what, waits in by_vault.items()]
    whys = {i.get("why") for i in items}
    advice = ["Open the link to review them and grant each with a passkey touch."]
    if zk_notify._FIRST_TIME in whys:
        advice.append("If you didn't expect someone to join, find out who added them before you grant anything.")
    if zk_notify._NEW_KEY in whys:
        advice.append("For a new vault key, check its fingerprint with the person directly (Slack or a call) "
                      "before you confirm it.")
    lead = (f"{len(items)} waits across {n} vaults need someone who holds the key, and you do."
            if n > 1 else f"{len(items)} waits on {next(iter(by_vault))} need someone who holds its key, and you do.")
    return title, f"{lead}\n\n" + "\n".join(lines) + "\n\n" + " ".join(advice)


def _recipients(notice, holders_cache: dict) -> list[int]:
    to = (notice.notified or {}).get("to")
    if isinstance(to, list):
        return [int(u) for u in to]
    key = ("agent", notice.agent_id) if notice.agent_id is not None else ("vault", notice.vault_id)
    if key not in holders_cache:
        people = (zk_notify.holders(notice.agent) if notice.agent_id is not None
                  else zk_notify.workspace_holders(notice.vault))
        holders_cache[key] = [u.pk for u in people]
    return holders_cache[key]


def _open_notices():
    return (ZkGrantNotice.objects.filter(cleared_at__isnull=True, notified__unified=KIND)
            .select_related("agent", "vault").order_by("first_seen_at", "pk"))


def waits_by_person() -> dict[int, list]:
    """{user id: [their open waits' notices]}, every notice in first-seen order."""
    holders_cache: dict = {}
    out: dict[int, list] = defaultdict(list)
    for notice in _open_notices():
        if not (notice.notified or {}).get("workspace"):
            continue
        for uid in _recipients(notice, holders_cache):
            out[uid].append(notice)
    return dict(out)


def raise_for_person(user_id: int, notices: list) -> Raise | None:
    """The summary alert for one person, from what the sweep wrote on each wait's row."""
    if not notices:
        return None
    items = [n.notified or {} for n in notices]
    first = items[0]
    workspace = first["workspace"]
    title, body = summary(items)
    scopes = [f"workspace:{ws}" for ws in dict.fromkeys(i["workspace"] for i in items if i.get("workspace"))]
    scopes += [f"agent:{a}" for a in dict.fromkeys(i.get("agent") for i in items) if a]
    scopes += [f"vault:{v}" for v in dict.fromkeys(n.vault_id for n in notices) if v]
    return Raise(
        subject_key=subject_key(user_id),
        workspace=workspace,
        title=title,
        url=grant_all_url(items, workspace),
        scopes=tuple(scopes),
        body=body,
        # The set of waits: a summary that gains one is a change (and reopens a dismissed one).
        fingerprint="waits:" + ",".join(f"{n.pk}.{(n.notified or {}).get('why', '')}" for n in notices),
        handler_user=int(user_id),
    )


def reconcile(now) -> list[Raise]:
    out = []
    for uid, notices in waits_by_person().items():
        r = raise_for_person(uid, notices)
        if r is not None:
            out.append(r)
    return out


def notify_grown(user_ids) -> int:
    """Raise the summaries of `user_ids` now (a sweep just told waits on them), and email
    each person whose summary was already open and gained waits — once, for all of them.
    A summary that is new or reopens is emailed by the framework's hand-off instead
    (`alerts._assign`). Returns how many summaries were raised."""
    from apps.attention.alerts import notify_users, raise_now  # noqa: PLC0415 — the framework loads after this app
    from apps.attention.models import Alert  # noqa: PLC0415 — as above

    by_person = waits_by_person()
    raised = 0
    for uid in sorted(set(user_ids)):
        r = raise_for_person(uid, by_person.get(uid, []))
        if r is None:
            continue
        before = Alert.objects.filter(kind=KIND, subject_key=r.subject_key).first()
        alert = raise_now(KIND, r)
        raised += 1
        if (alert is not None and before is not None and before.status == Alert.OPEN
                and before.fingerprint != alert.fingerprint and alert.status == Alert.OPEN):
            user = get_user_model().objects.filter(pk=uid, is_active=True).first()
            if user is not None:
                notify_users(alert, [user])
    return raised


def _person_of(alert) -> int | None:
    if not alert.subject_key.startswith(SUBJECT_PREFIX):
        return None
    tail = alert.subject_key.removeprefix(SUBJECT_PREFIX)
    return int(tail) if tail.isdecimal() else None


def actions(alert, user) -> list[Action]:
    """Its person only: a summary is about the waits on them."""
    if not getattr(user, "is_authenticated", False) or _person_of(alert) != user.pk:
        return []
    label = "Confirm their new key" if "/confirm-vault-key" in (alert.url or "") else "Review and grant"
    return [Action("grant", label, True, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    """`grant` is a link (granting is a passkey step in the browser); dismiss is the
    framework's. Nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
