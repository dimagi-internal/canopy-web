"""Coaching is an agent's role: every coaching role held by a person goes (live or revoked), before the
column that names a person is dropped (0078). Who coached and when stays in the event log."""
from django.db import migrations


def delete_person_coaches(apps, schema_editor):
    roles = apps.get_model("canopy_sessions", "CoachingRole")
    roles.objects.filter(user__isnull=False).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("canopy_sessions", "0076_session_housekeeping"),
    ]

    operations = [
        migrations.RunPython(delete_person_coaches, migrations.RunPython.noop),
    ]
