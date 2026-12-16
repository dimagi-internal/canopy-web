"""Tell the people who can approve a runner's device key that one is waiting
(Canopy Vault).

A box registering a key prints `approve_url` — to a terminal nobody may be
watching. A runner coming back from a pause, or a laptop re-enrolling, sat
with a pending key and every bound agent's turn failing until someone happened
to open Settings. So a NEW pending key, an active key sent back to waiting by a
new encryption key (`set_ecdh`, `set_rsa`), and a key a box replaced by
re-pairing (`notify_rekeyed`) each reach everyone who can act on it — the
runner's owner and its explicit admins (`can_administer_runner`).

They reach them through ONE unified alert, `device_key_pending`
(`alerts/device_key.py`: its shapes, actions and how each resolves), whose
blocking notice is the email and Web Push. This module sends no mail for any of
them; it raises the alert at the event (`alerts.raise_now`). Only a new runner's
invitation (`notify_invitation`) is still a mail of its own here: it goes to the
one person who created the invitation, before the runner exists.

Once per event: registration is idempotent (a re-POST of a known key returns
200 and raises nothing), so the call sites fire only on a real transition.
BEST-EFFORT: a failed notice never fails the registration.
"""
from __future__ import annotations

import logging
import re
from html import escape

from .models import RunnerAdmin

logger = logging.getLogger(__name__)


def approvers(runner) -> list:
    """The owner and every explicit runner admin, active, de-duplicated — the
    owner alone on a private runner, the only person who may approve there
    (`runners.may_trust_device_keys`)."""
    people = []
    if runner.owner_id and runner.owner.is_active:
        people.append(runner.owner)
    if runner.private:
        return people
    for grant in RunnerAdmin.objects.filter(runner=runner).select_related("user"):
        if grant.user.is_active and all(p.pk != grant.user_id for p in people):
            people.append(grant.user)
    return people


#: `platform.system()` names, as the canopy CLI's default key label carries them
#: ("DIM-SA-A126 (Darwin)"). "Darwin" read to a Mac owner as a machine they had
#: never heard of, so a notice names the kind of computer instead.
_SYSTEMS = {"Darwin": "Mac", "macOS": "Mac", "Windows": "Windows PC", "Linux": "Linux machine"}


def machine(key) -> str:
    """The computer a key belongs to, in words its owner recognises:
    "the Mac named DIM-SA-A126" for a default `host (System)` label, else the
    label as given, else the key's kind."""
    label = (key.label or "").strip()
    found = re.fullmatch(r"(.+?) \((\w+)\)", label)
    if found and found.group(2) in _SYSTEMS:
        return f"the {_SYSTEMS[found.group(2)]} named {found.group(1)}"
    return label or f"a {key.kind} key"


def notify_pending(key, *, reapproval: bool = False, adding_rsa: bool = False) -> dict:
    """Tell the people who can approve `key` that it waits: through the unified alert
    `device_key_pending` (`alerts.device_key`), never a mail of this module's own. Never
    raises.

    A NEW pending key on a runner in a workspace is reconciled from the key itself, so
    there is nothing to do here; on a runner with no workspace it is raised now (the
    alert lives in its owner's workspace, `alerts.home`). A re-approval — an active key
    with a new ECDH key, or adding an RSA key — is raised now: reconcile only
    re-confirms it while that key still waits."""
    result: dict = {"unified": "", "raised": False}
    try:
        from .alerts import device_key as source  # noqa: PLC0415 — the source imports this module (`machine`)

        if reapproval:
            raised = source.reapproval_raise(key, source.RSA if adding_rsa else source.ECDH)
        elif key.runner.workspace_id is None:
            raised = source.pending_raise(key)
        else:
            return {**result, "unified": source.KIND}  # the tick's reconcile raises it
        result["unified"] = source.KIND
        result["raised"] = _raise(source.KIND, raised)
    except Exception:  # noqa: BLE001
        logger.exception("device key notice failed for %s", getattr(key, "pk", "?"))
        result["error"] = True
    return result


def _raise(kind: str, raised) -> bool:
    """`alerts.raise_now` the alert, if the source had one to raise."""
    if raised is None:
        return False
    from apps.attention.alerts import raise_now  # noqa: PLC0415 — api_device_keys imports this module at load

    return raise_now(kind, raised) is not None


def _send(people, *, subject: str, detail: str, link: str, foot: str, link_text: str, result: dict) -> None:
    """Mail and Web-Push `people` one notice deep-linking to `link`. Each failure
    is logged and counted in `result`; none raises."""
    from django.core.mail import EmailMultiAlternatives

    text = f"{detail}\n\n{link}\n\n{foot}\n"
    html = (f"<p>{escape(detail)}</p><p><a href=\"{escape(link)}\">{escape(link_text)}</a></p>"
            f"<p style=\"color:#78716c;font-size:13px\">{escape(foot)}</p>")
    rel = link.split("://", 1)[-1]
    rel = rel[rel.find("/"):] if "/" in rel else "/"
    for person in people:
        if person.email:
            message = EmailMultiAlternatives(subject=subject, body=text, to=[person.email])
            message.attach_alternative(html, "text/html")
            try:
                if message.send():
                    result["emailed"].append(person.email)
                else:
                    result["not_configured"] = True
            except Exception:  # noqa: BLE001
                logger.exception("runner notice email failed: user=%s", person.pk)
                result["failed"].append(person.email)
        try:
            from apps.push.services import send_to_user

            result["pushed"] += send_to_user(person, subject.removeprefix("Canopy · ").capitalize(),
                                             detail[:180], rel)
        except Exception:  # noqa: BLE001
            logger.exception("runner notice push failed: user=%s", person.pk)


def notify_invitation(invitation, link: str) -> dict:
    """Mail + push the person who invited a new box its approve link. Only they can approve it, so only they are told. Never raises."""
    result: dict = {"emailed": [], "failed": [], "not_configured": False, "pushed": 0}
    try:
        person = invitation.created_by
        if not person.is_active:
            return result
        subject = f"Canopy · approve the new runner {invitation.name}"
        detail = (f"You invited a new cloud runner, {invitation.name}, into {invitation.workspace_id} "
                  f"(instance role {invitation.role_arn}). It cannot pair until you approve it — one "
                  f"passkey touch. The invitation runs out in an hour.")
        foot = "You are getting this because you created this invitation. If you did not, ignore it: it expires unused."
        _send([person], subject=subject, detail=detail, link=link, foot=foot,
              link_text="Review and approve it", result=result)
    except Exception:  # noqa: BLE001
        logger.exception("runner invitation notice failed for %s", getattr(invitation, "pk", "?"))
        result["error"] = True
    return result


def notify_invitation_on_commit(invitation, link: str) -> None:
    from django.db import transaction

    try:
        transaction.on_commit(lambda: notify_invitation(invitation, link))
    except Exception:  # noqa: BLE001
        logger.exception("runner invitation notice could not be scheduled")


def notify_pending_on_commit(key, *, reapproval: bool = False, adding_rsa: bool = False) -> None:
    """Send after the row is committed, so the link opens a key that exists."""
    from django.db import transaction

    try:
        transaction.on_commit(lambda: notify_pending(key, reapproval=reapproval, adding_rsa=adding_rsa))
    except Exception:  # noqa: BLE001
        logger.exception("device key notice could not be scheduled")


def notify_rekeyed(key, *, adopted: bool = False) -> dict:
    """Tell the runner's approvers its key was just replaced by its box re-pairing,
    through the unified alert `device_key_pending` (`alerts.device_key`, shape
    `device_key_rekeyed`). Approval-free for a runner re-attaching on its own machine, so
    it must never be silent: if nobody expected it, revoking the key is one click. Never
    raises."""
    result: dict = {"unified": "", "raised": False}
    try:
        from .alerts import device_key as source  # noqa: PLC0415 — the source imports this module (`machine`)

        result["unified"] = source.KIND
        result["raised"] = _raise(source.KIND, source.rekeyed_raise(key, adopted=adopted))
    except Exception:  # noqa: BLE001
        logger.exception("re-key notice failed for %s", getattr(key, "pk", "?"))
        result["error"] = True
    return result


def notify_rekeyed_on_commit(key, *, adopted: bool = False) -> None:
    from django.db import transaction

    transaction.on_commit(lambda: notify_rekeyed(key, adopted=adopted))
