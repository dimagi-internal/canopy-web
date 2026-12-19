"""Put on Brain's past decided and done finding facts how each change was started (`initiative`: unprompted, asked,
person, or unknown where the logged status change does not say), through the deploy's migration task, as 0002 seeded
the facts themselves. `backfill_activity --only initiative` is idempotent; on a database with no such facts it does
nothing."""
from django.core.management import call_command
from django.db import migrations

KINDS = ("brain.finding.decided", "brain.finding.done")


def seed(apps, schema_editor):
    if apps.get_model("events", "Activity").objects.filter(kind__in=KINDS).exists():
        call_command("backfill_activity", only="initiative", days=365)


class Migration(migrations.Migration):

    dependencies = [
        ("pulse", "0002_seed_brain_record"),
        ("brain", "0039_output_fix_refs"),
    ]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop, elidable=True)]
