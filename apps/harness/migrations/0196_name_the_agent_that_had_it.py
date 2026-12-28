import os

from django.db import migrations


def keep(apps, schema_editor):
    """The one organisation that had an agent for its failures (the setting this replaces) keeps it. No other is
    given one: its admins name theirs."""
    slug = os.environ.get("CANOPY_AUTO_DEBUG_AGENT", "ada")
    agent = apps.get_model("agents", "Agent").objects.filter(slug=slug, workspace__parent=None).first()
    if agent is not None and agent.workspace_id:
        apps.get_model("harness", "RepairAgent").objects.get_or_create(
            workspace_id=agent.workspace_id, defaults={"agent_id": agent.pk})


class Migration(migrations.Migration):

    dependencies = [("harness", "0195_repair_agent_per_organisation")]

    operations = [migrations.RunPython(keep, migrations.RunPython.noop, elidable=True)]
