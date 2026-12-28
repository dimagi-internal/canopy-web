"""Facts recorded as a person's whose actor is an agent's own address or a connected system.

The rule is `activity._actor_kind`; this applies it once to the facts written before it
knew these two cases.
"""
from django.conf import settings
from django.db import migrations


def put_right(apps, schema_editor):
    Activity = apps.get_model("events", "Activity")
    Agent = apps.get_model("agents", "Agent")
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    services = {a.lower() for a in getattr(settings, "ANALYTICS_SERVICE_ACCOUNTS", ())}
    owners: dict[str, list] = {}
    for email, owner_id in Agent.objects.exclude(email="").values_list("email", "owner_id"):
        owners.setdefault(email.lower(), []).append(owner_id)
    people = Activity.objects.filter(actor_kind="user")
    for pk, email in User.objects.filter(pk__in=people.values("actor")).values_list("pk", "email"):
        email = (email or "").lower()
        if email in services:
            people.filter(actor_id=pk).update(actor_kind="system")
        elif any(owner != pk for owner in owners.get(email, ())):
            people.filter(actor_id=pk).update(actor_kind="agent")


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0011_remove_event_events_even_workspa_e6c604_idx"),
        ("agents", "0180_project_update_superseded"),
    ]

    operations = [migrations.RunPython(put_right, migrations.RunPython.noop)]
