from django.db import migrations


def backfill(apps, schema_editor):
    """The agents deleted before `DeletedAgent` was kept, from the settings log: a runner may still
    have their plugins. The log's own workspace is empty for these, so it is the deleted row's."""
    Agent = apps.get_model("agents", "Agent")
    DeletedAgent = apps.get_model("agents", "DeletedAgent")
    Workspace = apps.get_model("workspaces", "Workspace")
    SettingChange = apps.get_model("events", "SettingChange")
    last: dict[str, str] = {}
    for changes in (SettingChange.objects.filter(operation="delete_agent").order_by("created_at", "pk")
                    .values_list("changes", flat=True)):
        for c in changes or []:
            row = c.get("before")
            if str(c.get("scope")).startswith("agents.agent:") and c.get("after") is None and isinstance(row, dict):
                last[str(row.get("slug") or "")] = str(row.get("workspace_id") or "")
    here = set(Workspace.objects.filter(slug__in=last.values()).values_list("slug", flat=True))
    back = {"", *Agent.objects.filter(slug__in=last).values_list("slug", flat=True)}
    DeletedAgent.objects.bulk_create(
        [DeletedAgent(slug=slug, workspace_id=ws) for slug, ws in last.items() if ws in here and slug not in back],
        ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0181_deleted_agent"),
        ("events", "0012_facts_of_actors_who_are_not_people"),
        ("workspaces", "0023_team_purpose"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
