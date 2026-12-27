"""Practice mode: one person opens the LIVE version of an app on made-up records that are theirs alone.

A practice (`AppPractice`) is a space of its own beside "live" and the drafts' test copies: the live manifest over its
`fixtures` (or over nothing, to try with your own files). It belongs to the person who started it and to nobody else,
one at a time per app, and ends when they leave, start again, or after `HOURS`; ending deletes its records, history
and files, bytes included.

It reaches nothing real, because `services` already keeps every space but "live" from sending email, asking for a job
or counting against a limit, and because connections, AI and tasks answer from the manifest's `samples`
(`samples.py`). Unlike a draft it is open to everyone who may open the app, so each person practises with the roles they
hold (whoever maintains the app holds them all, as in a draft: `api._roles`).

An ENCRYPTED collection never comes here at all. Its records, made-up or typed or read from a real file somebody
dropped in, stay in the browser's memory (`frontend/src/workspaceApps/pageVault.ts`), and `refuse_encrypted` turns
away anything sent for one.
"""
from __future__ import annotations

import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import encrypted_records, services
from .models import AppInstallation, AppPractice

HOURS = 12
_SPACE = re.compile(r"practice-(\d+)")


def is_practice(space: str) -> bool:
    return _SPACE.fullmatch(space) is not None


def find(inst: AppInstallation, user, practice_id: int) -> AppPractice:
    """The caller's own practice, still open; anyone else's is the same 404 as none."""
    p = AppPractice.objects.filter(installation=inst, user=user, pk=practice_id,
                                   created_at__gt=timezone.now() - timedelta(hours=HOURS)).first()
    if p is None:
        raise services.Refused("that practice has ended: start it again", status=404)
    return p


@transaction.atomic
def start(inst: AppInstallation, user, *, empty: bool) -> AppPractice:
    """A fresh practice for `user`, ending the one they had open in this app."""
    AppInstallation.objects.select_for_update().get(pk=inst.pk)
    for old in AppPractice.objects.filter(installation=inst, user=user):
        end(old)
    p = AppPractice.objects.create(installation=inst, user=user, empty=empty)
    if not empty:
        sealed = encrypted_records.collections(inst.manifest)
        fixtures = {c: rows for c, rows in (inst.manifest.get("fixtures") or {}).items() if c not in sealed}
        services.seed(inst, p.space, {**inst.manifest, "fixtures": fixtures})
    return p


@transaction.atomic
def end(p: AppPractice) -> None:
    p.delete()


def clear(sender, instance: AppPractice, **_) -> None:
    """What was in a practice goes with its row however that goes: its person's account deleted included."""
    services._clear_space(instance.installation, instance.space)


def sweep(now=None) -> int:
    """End every practice older than `HOURS` (the clock, `apps.py`)."""
    old = list(AppPractice.objects.filter(created_at__lte=(now or timezone.now()) - timedelta(hours=HOURS))
               .select_related("installation"))
    for p in old:
        end(p)
    return len(old)


def refuse_encrypted(space: str, m: dict, collection: str) -> None:
    if is_practice(space) and collection in encrypted_records.collections(m):
        raise services.Refused(f"'{collection}' is encrypted: in practice its records stay in the browser and are never "
                               "sent here", status=409)
