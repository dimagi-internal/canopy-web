"""Seed Brain's record that Pulse's Learning lens counts (`brain.facts`: findings done, merged and decided, predictions
checked, learning runs with what they read) from the history that exists, through the deploy's migration task, as
0001 did for tasks and findings. `backfill_activity --only findings` is idempotent; on a database with no findings
and no runs it does nothing, so it never asks the live models for a column a later migration adds."""
from django.core.management import call_command
from django.db import migrations


def seed(apps, schema_editor):
    outputs = apps.get_model("brain", "BrainOutput").objects.exists()
    runs = apps.get_model("brain", "BrainRun").objects.exists()
    if outputs or runs:
        call_command("backfill_activity", only="findings", days=365)


class Migration(migrations.Migration):

    dependencies = [
        ("pulse", "0001_seed_task_and_finding_facts"),
        ("brain", "0036_output_shadow"),
    ]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop, elidable=True)]
