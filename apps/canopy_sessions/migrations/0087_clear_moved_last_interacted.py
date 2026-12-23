"""Clear `last_interacted_at` left behind by a session's previous runner.

Only the wholesale session report writes it, so on a runner that has never sent one
(`sessions_reported_at` null: a cloud box) it is an earlier laptop's reading, and it
hid every newer message from the session's activity time.
"""
from django.db import migrations


def clear(apps, schema_editor):
    RunnerBinding = apps.get_model("canopy_sessions", "RunnerBinding")
    Runner = apps.get_model("harness", "Runner")
    RunnerBinding.objects.filter(
        last_interacted_at__isnull=False,
        runner_id__in=Runner.objects.filter(sessions_reported_at__isnull=True).values("pk"),
    ).update(last_interacted_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ("canopy_sessions", "0086_whose_move_handback_and_seen"),
        ("harness", "0176_runner_fleet_box_features"),
    ]

    operations = [migrations.RunPython(clear, migrations.RunPython.noop)]
