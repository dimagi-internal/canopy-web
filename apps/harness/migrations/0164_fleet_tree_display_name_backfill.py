"""Name every fleet tree that has none `<workspace>-fleet-<n>` (`fleets.default_tree_name`)."""
from django.db import migrations


def backfill(apps, schema_editor):
    RunnerFleet = apps.get_model("harness", "RunnerFleet")
    RunnerFleetTree = apps.get_model("harness", "RunnerFleetTree")
    taken = set(RunnerFleet.objects.values_list("name", flat=True))
    taken |= set(RunnerFleetTree.objects.exclude(display_name="").values_list("display_name", flat=True))
    for tree in RunnerFleetTree.objects.filter(display_name="").order_by("created_at"):
        n = 1
        while f"{tree.workspace_id}-fleet-{n}" in taken:
            n += 1
        name = f"{tree.workspace_id}-fleet-{n}"
        taken.add(name)
        RunnerFleetTree.objects.filter(pk=tree.pk).update(display_name=name)


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0163_fleet_tree_display_name"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
