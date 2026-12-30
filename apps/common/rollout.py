"""When work that a migration queues may start.

The deploy migrates before the service rolls, so the version before the migration still runs every clock for some minutes.
Work that is due at once is done by that version, by its rule, and is gone when the new one starts. So a migration
that has rows looked at again makes them due `after_rollout()`:

    BrainSource.objects.filter(...).update(associate_due_at=after_rollout())

`check_migration_rollout` fails a pull request whose new migration sets such a time any other way.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

#: Many times the few minutes from the migrations to the last old task's end.
ROLLOUT = dt.timedelta(hours=1)


def after_rollout() -> dt.datetime:
    return timezone.now() + ROLLOUT
