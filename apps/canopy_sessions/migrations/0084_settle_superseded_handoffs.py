"""Settle the transfers whose source task is not left-over work any more.

A session moved off a box with its task KEPT (or still to close), then came back
into that SAME task: the task is the live conversation, so neither "kept" (which
holds the box from being removed forever) nor "close it anyway" (which would close
the live session) is right. Also a row whose task a later move out of it already
carries. Same rules as `handoff.settle_superseded` and `handoff.begin`, run once.
"""
from django.db import migrations
from django.db.models import Exists, OuterRef, Q

OPEN = ("pending", "kept")
BACK = ("superseded: the session came back into this task, so it is the live one again "
        "— nothing was closed")


def settle(apps, schema_editor):
    SessionHandoff = apps.get_model("canopy_sessions", "SessionHandoff")
    RunnerBinding = apps.get_model("canopy_sessions", "RunnerBinding")
    b = RunnerBinding.objects.filter(runner_id=OuterRef("source_runner_id"),
                                     session_key=OuterRef("source_session_key"),
                                     session_id=OuterRef("session_id"))
    by_name = (~Q(source_session_key="")
               & (Exists(b.filter(Q(emdash_project=OuterRef("source_project")) | Q(emdash_project="")))
                  | (Q(source_project="") & Exists(b))))
    # A cloud box's task is the session itself (its worktree), whatever its key is now.
    by_session = Q(source_runner__kind="cloud") & Exists(RunnerBinding.objects.filter(
        runner_id=OuterRef("source_runner_id"), session_id=OuterRef("session_id")))
    live = Q(source_runner__isnull=False) & (by_name | by_session)
    SessionHandoff.objects.filter(close_status__in=OPEN).filter(live).update(
        close_status="superseded", close_forced=False, close_error=BACK)
    later = SessionHandoff.objects.filter(
        session_id=OuterRef("session_id"), source_runner_id=OuterRef("source_runner_id"),
        source_session_key=OuterRef("source_session_key"), created_at__gt=OuterRef("created_at"))
    SessionHandoff.objects.filter(close_status__in=OPEN).exclude(source_session_key="").filter(
        source_runner__isnull=False).filter(Exists(later)).update(
        close_status="superseded", close_forced=False,
        close_error="superseded: a later move out of this task carries its close")


class Migration(migrations.Migration):

    dependencies = [
        ("canopy_sessions", "0083_coaching_inclusion"),
    ]

    operations = [
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
