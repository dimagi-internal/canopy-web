"""Past facts of a person's own session that lapsed say `ended`, not `lost`, as new ones do
(`events.activity.outcome_of`), so a finished week's failures count only what canopy's machines lost."""
from django.db import migrations


def restate(apps, schema_editor):
    Activity = apps.get_model("events", "Activity")
    rows = []
    for fact in Activity.objects.filter(kind="turn.finished", meta__origin="local", meta__status="lost"):
        fact.meta = {**fact.meta, "status": "ended"}
        rows.append(fact)
    Activity.objects.bulk_update(rows, ["meta"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("pulse", "0004_seed_fix_signals_and_reopened"),
        ("events", "0011_remove_event_events_even_workspa_e6c604_idx"),
    ]

    operations = [migrations.RunPython(restate, migrations.RunPython.noop, elidable=True)]
