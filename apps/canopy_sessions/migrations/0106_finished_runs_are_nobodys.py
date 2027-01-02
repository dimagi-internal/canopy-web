"""The turn-end settle used to hand a finished run whose last words asked something to a person. Nobody was told, and the
run was over. Those still open go back to being their agent's own work, which the long-quiet close then archives. A session
that an agent or a person handed over on purpose stays as it is, and so does one a person has written in since. It sets columns nothing references, and adds log rows."""
from django.db import migrations
from django.db.models import Exists, OuterRef, Q, Subquery


def take_back(apps, schema_editor):
    Session = apps.get_model("canopy_sessions", "Session")
    Event = apps.get_model("canopy_sessions", "SessionOwnershipEvent")
    last = (Event.objects.filter(session=OuterRef("pk"), kind__in=("hand_off", "take_over"), to_ownership="handoff")
            .order_by("-at", "-pk"))
    theirs = (apps.get_model("harness", "Turn").objects
              .filter(Q(chat_session=OuterRef("pk")) | Q(canopy_session=OuterRef("pk")), initiator_kind="user",
                      created_at__gt=OuterRef("_at")))
    rows = list(Session.objects.filter(ownership="handoff").exclude(status="archived")
                .annotate(_by=Subquery(last.values("system")[:1]), _at=Subquery(last.values("at")[:1]))
                .filter(~Exists(theirs), _by="settle")
                .values_list("pk", "workspace_id", "owner_agent__slug"))
    Event.objects.bulk_create([
        Event(session_id=pk, workspace_id=ws, kind="hand_back", agent_slug=slug or "", from_ownership="handoff",
              to_ownership="own", system="settle", reason="a finished run is handed to nobody") for pk, ws, slug in rows])
    Session.objects.filter(pk__in=[r[0] for r in rows]).update(ownership="own", handoff_to=None, handoff_reason="")


class Migration(migrations.Migration):
    dependencies = [("canopy_sessions", "0105_scheduled_commands_of_closed_sessions"),
                    ("harness", "0208_agentschedule_close_previous")]
    operations = [migrations.RunPython(take_back, migrations.RunPython.noop)]
