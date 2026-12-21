from django.db import migrations
from django.db.models import OuterRef, Q, Subquery

#: The history rows that say where a card stands. Notes, `assigned` and `review` leave no
#: history, so a card last updated only through those keeps an earlier date (or none).
REPORTS = (Q(kind="field", field__in=["status", "next_action", "waiting_on"])
           | Q(kind="action") & ~Q(field__in=["snooze", "nudge"]))


def backfill(apps, schema_editor):
    # Without it every card written before `reported_at` existed reads as never reported on,
    # so any turn that ever ran for it marks it stale.
    events = apps.get_model("agents", "TaskEvent").objects
    last = events.filter(REPORTS, task_id=OuterRef("pk")).order_by("-created_at").values("created_at")[:1]
    apps.get_model("agents", "AgentTask").objects.filter(reported_at__isnull=True).update(reported_at=Subquery(last))


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0168_task_done_when_verified_reported"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
