"""Seed the facts Pulse counts that are new (`task.done`, `brain.finding.raised`, `brain.finding.decided`) from the
history that exists, so past weeks show the tasks done and the findings raised and decided before the live writers
shipped.

A data migration rather than a post-deploy manual step, because running a management command in production needs a
one-off ECS task (a person with AWS access); the deploy's migration task runs this itself. It calls
`backfill_activity --only tasks,findings`, which is idempotent (a fact already naming its ref is skipped).

It runs the live code, so it runs only where there is history to read: on a database with no task history and no
finding (a fresh one, CI's) it does nothing, and so never asks the live models for a column a later migration adds.
"""
from django.core.management import call_command
from django.db import migrations


def seed(apps, schema_editor):
    history = apps.get_model("agents", "TaskEvent").objects.exists()
    outputs = apps.get_model("brain", "BrainOutput").objects.exists()
    if history or outputs:
        call_command("backfill_activity", only="tasks,findings", days=365)


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0161_retire_team_credential"),
        ("brain", "0035_output_judgment"),
        ("events", "0011_remove_event_events_even_workspa_e6c604_idx"),
        ("mcp", "0004_remove_mcpauditlog_mcp_audit_l_tool_ecac65_idx"),
    ]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop, elidable=True)]
