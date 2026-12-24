"""Alert source `device_key_pending`: a runner's device key waits for a person, or
changed in a way a person should see.

Three shapes, one subject each (`subject_key`):

* `device_key:<pk>` — a NEW key is `pending`. Until someone who may trust keys on
  that runner approves it (one passkey touch, under Settings -> Your machines), the
  box cannot read the secrets of agents that need an approved machine and their turns
  there fail. Resolves when the key stops being pending (approved or revoked).
  Actions: `approve` (a link to the approve deep link, `api_device_keys.approve_path`;
  the approval closes it, not the click) and `reject` (revoke the pending key).
* `device_key_reapproval:<pk>:<ecdh|rsa>:<thumbprint>` — an ACTIVE key brought a new
  ECDH key (`api_device_keys.set_ecdh`), or is adding an RSA key (`set_rsa`). It stays
  online and keeps signing in, but cannot read zero-knowledge agents' secrets until
  that key is approved. Resolves when it is (`ecdh_waiting` / `rsa_waiting` false) or
  replaced by another (its thumbprint is the subject's). Actions: `approve` (link),
  `revoke` (if nobody expected it).
* `device_key_rekeyed:<pk>:<jkt>` — the box re-paired on its own machine and its
  signing key was replaced in place (`machine_pairing._rekey`). Approval-free, so it
  must never be silent: if nobody replaced or rebuilt the box, revoking the key is one
  click. Actions: `revoke`, or `dismiss` (it was expected). Resolves on its own after
  `REKEY_RECENT`, or when the key changes again or is revoked.

A new pending key on a runner in a workspace is reconciled from the keys themselves.
Every other shape is raised AT THE EVENT (`device_key_notify`, `alerts.raise_now`) and
afterwards only re-confirmed while it is still true: reconcile never invents one from
state. So a key that was waiting, or a re-key that happened, before this source told
them (their people were mailed then) is not told a second time on deploy.

A runner with no workspace (`workspace_id` NULL) has its alerts in a workspace its
owner belongs to (`home.workspace_of`); who sees them is still who may act.

`device_key_notify` sends no mail for any of these: this alert's blocking notice
reaches the people who hold its closing actions (the runner's owner and admins — on a
PRIVATE runner, approving is its owner's alone, `runners.may_trust_device_keys`).
A new runner's invitation (`notify_invitation`) stays a mail.
"""
from __future__ import annotations

import datetime as dt
import uuid

from apps.attention.alerts import DISMISS, Action, Raise
from apps.attention.models import Alert

from .. import device_keys
from ..api_device_keys import approve_path
from ..device_key_notify import machine
from ..models import Runner, RunnerDeviceKey
from ..routing import agents_routed_to
from ..runners import can_administer_runner, may_trust_device_keys
from .home import workspace_of

KIND = "device_key_pending"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("approve", "reject", "revoke", "dismiss")

PENDING, REAPPROVAL, REKEYED = "device_key", "device_key_reapproval", "device_key_rekeyed"
ECDH, RSA = "ecdh", "rsa"
#: How long a re-key stays on the list for someone to say it was them.
REKEY_RECENT = dt.timedelta(days=7)
#: How much of a thumbprint a subject keeps: enough to tell two keys apart.
_THUMB = 16


def _scopes(runner, workspace: str) -> tuple[str, ...]:
    slugs = agents_routed_to(runner).values_list("slug", flat=True)
    return (f"runner:{runner.pk}", f"workspace:{workspace}", *[f"agent:{s}" for s in slugs])


def pending_raise(key) -> Raise | None:
    runner = key.runner
    workspace = workspace_of(runner)
    if workspace is None:
        return None
    return Raise(
        subject_key=f"{PENDING}:{key.pk}",
        workspace=workspace,
        title=f"Is {runner.name} your computer? It is waiting for your approval",
        url=approve_path(key),
        scopes=_scopes(runner, workspace),
        body=("A new computer asked to work for Canopy. If you just set it up, approve it with one passkey "
              "touch. If you did not, reject it."),
        details=(key.label or "").strip(),
        fingerprint=str(key.pk),
    )


def _waiting(key, which: str) -> str:
    """The thumbprint of the key that waits, or "" when nothing of `which` waits."""
    if which == RSA:
        return key.rsa_kid if key.rsa_waiting else ""
    return key.ecdh_jkt if key.ecdh_waiting else ""


def reapproval_raise(key, which: str) -> Raise | None:
    """`which` is `ECDH` (a new ECDH key) or `RSA` (an RSA key being added or changed)."""
    runner = key.runner
    thumb = _waiting(key, which)
    workspace = workspace_of(runner)
    if not thumb or workspace is None:
        return None
    where = f"{runner.name} ({machine(key)})"
    details = f"A new {'RSA-4096' if which == RSA else 'P-256'} key for reading agents' secrets waits for approval."
    if which == RSA:
        title = f"Approve a security upgrade for {runner.name}"
        body = (f"{where} is the computer you approved before, moving to stronger encryption. It stays "
                f"online and nothing is broken. Approve it with one passkey touch.")
    else:
        title = f"Approve {runner.name} again"
        body = (f"{where} changed the key it uses to open agents' saved logins. It stays online, but some "
                f"agents cannot work on it until you approve it with one passkey touch.")
    return Raise(
        subject_key=f"{REAPPROVAL}:{key.pk}:{which}:{thumb[:_THUMB]}",
        workspace=workspace,
        title=title,
        url=approve_path(key),
        scopes=_scopes(runner, workspace),
        body=body,
        details=details,
        fingerprint=f"{which}:{thumb[:_THUMB]}",
    )


def rekeyed_raise(key, *, adopted: bool = False) -> Raise | None:
    runner = key.runner
    workspace = workspace_of(runner)
    if key.status != RunnerDeviceKey.ACTIVE or workspace is None:
        return None
    how = ("It moved to its own Unix user on its machine" if adopted
           else "It re-paired on its machine (a replaced or rebuilt instance)")
    return Raise(
        subject_key=f"{REKEYED}:{key.pk}:{key.jkt[:_THUMB]}",
        workspace=workspace,
        title=f"Did you set up {runner.name} again?",
        url=approve_path(key),
        scopes=_scopes(runner, workspace),
        body=(f"{runner.name} signed in to Canopy as if it had been set up again. If that was you, close this. "
              f"If it was not, remove its access now."),
        details=f"{how}: its sign-in key was replaced. It keeps its routing and its access.",
        fingerprint=key.jkt[:_THUMB],
    )


def _parse(subject_key: str) -> tuple[str, uuid.UUID, list[str]] | None:
    shape, *rest = subject_key.split(":")
    if shape not in (PENDING, REAPPROVAL, REKEYED) or not rest:
        return None
    try:
        return shape, uuid.UUID(rest[0]), rest[1:]
    except ValueError:
        return None


def _still_true(alert, key, shape: str, extra: list[str], now) -> bool:
    """Is the condition an event raised still so?"""
    if key is None or key.runner.status == Runner.RETIRED:
        return False
    if shape == PENDING:
        return key.status == RunnerDeviceKey.PENDING
    if shape == REAPPROVAL:
        which, thumb = (extra + ["", ""])[:2]
        return which in (ECDH, RSA) and bool(thumb) and _waiting(key, which)[:_THUMB] == thumb
    # REKEYED: the same signing key, still active, and recent.
    return (key.status == RunnerDeviceKey.ACTIVE and bool(extra) and key.jkt[:_THUMB] == extra[0]
            and now - alert.first_seen_at < REKEY_RECENT)


def _again(alert) -> Raise:
    """The raise an event made, as it was made: reconcile only says it still holds."""
    return Raise(subject_key=alert.subject_key, workspace=alert.workspace_id, title=alert.title,
                 url=alert.url, scopes=tuple(alert.scopes or ()), body=alert.body, details=alert.details,
                 fingerprint=alert.fingerprint)


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    keys = (RunnerDeviceKey.objects.filter(status=RunnerDeviceKey.PENDING, runner__workspace_id__isnull=False)
            .exclude(runner__status=Runner.RETIRED).select_related("runner").order_by("created_at"))
    for key in keys:
        r = pending_raise(key)
        if r is not None:
            out.append(r)
    seen = {r.subject_key for r in out}
    # What an event raised: re-confirmed while it is still true, never raised from state.
    raised = (Alert.objects.filter(kind=KIND, status__in=[Alert.OPEN, Alert.DISMISSED])
              .exclude(subject_key__in=seen).order_by("first_seen_at"))
    parsed = [(a, _parse(a.subject_key)) for a in raised]
    parsed = [(a, p) for a, p in parsed if p is not None]
    by_pk = {k.pk: k for k in RunnerDeviceKey.objects.filter(pk__in={p[1] for _, p in parsed})
             .select_related("runner")}
    for alert, (shape, pk, extra) in parsed:
        if _still_true(alert, by_pk.get(pk), shape, extra, now):
            out.append(_again(alert))
    return out


def _key_of(alert):
    parsed = _parse(alert.subject_key)
    if parsed is None:
        return None, None
    key = RunnerDeviceKey.objects.filter(pk=parsed[1]).select_related("runner", "runner__owner").first()
    return parsed[0], key


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    shape, key = _key_of(alert)
    if key is None:
        return []
    runner = key.runner
    if shape == PENDING:
        if not may_trust_device_keys(user, runner):
            return []
        out = [Action("approve", "Approve", True, href=approve_path(key))]
        if can_administer_runner(user, runner):  # the revoke route's own gate
            out.append(Action("reject", "Reject", True))
        return out
    out = []
    if shape == REAPPROVAL and may_trust_device_keys(user, runner):
        out.append(Action("approve", "Approve", True, href=approve_path(key)))
    if can_administer_runner(user, runner):
        out.append(Action("revoke", "Remove its access", True))
        if shape == REKEYED:
            out.append(DISMISS)
    return out


def perform(alert, user, action_id) -> None:
    """`reject` revokes a pending key and `revoke` an active one (`device_keys.revoke`,
    as the revoke route does). `approve` is a link (approving needs a passkey step-up)."""
    shape, key = _key_of(alert)
    if action_id == "reject" and shape == PENDING:
        if key is None or key.status != RunnerDeviceKey.PENDING:
            raise ValueError("That key is no longer waiting for approval; nothing was changed.")
    elif action_id == "revoke" and shape in (REAPPROVAL, REKEYED):
        if key is None or key.status == RunnerDeviceKey.REVOKED:
            raise ValueError("That key is already revoked; nothing was changed.")
    else:
        raise ValueError(f"device_key_pending has no handler for {action_id!r}")
    device_keys.revoke(key, by=user)
