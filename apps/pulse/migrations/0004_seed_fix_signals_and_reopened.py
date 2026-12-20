"""Put on Brain's past done finding facts the outcome signal each fix is checked by (`signal`: the one its finding
states, else its `fix_belongs.agent`'s failed runs where that agent exists), and write a reopened fact for each logged
change of a finding from done back to open or accepted, through the deploy's migration task as 0003 did for
`initiative`. `backfill_activity --only signals,reopened` is idempotent; on a database with no done finding facts it
does nothing."""
from django.core.management import call_command
from django.db import migrations


def seed(apps, schema_editor):
    if apps.get_model("events", "Activity").objects.filter(kind="brain.finding.done").exists():
        call_command("backfill_activity", only="signals,reopened", days=365)


class Migration(migrations.Migration):

    dependencies = [
        ("pulse", "0003_seed_finding_initiative"),
    ]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop, elidable=True)]
