"""Look again at the sources a person's own email had shut: their address-book entry was stored as a contact in the
source. `associate.run_due` re-reads who is in each (`sources.refresh`), by the rule in `participants.own_mail_only`;
one that really has someone else in it stays shut."""
from django.db import migrations
from django.utils import timezone


def look_again(apps, schema_editor):
    BrainSource = apps.get_model("brain", "BrainSource")
    SourceParticipant = apps.get_model("brain", "SourceParticipant")
    shut = SourceParticipant.objects.filter(contact__user__isnull=False).values("source_id")
    BrainSource.objects.filter(pk__in=shut, kind="session", state="open").update(associate_due_at=timezone.now())


class Migration(migrations.Migration):

    dependencies = [
        ("brain", "0054_finding_task"),
        ("contacts", "0037_person_address_confirmed"),
    ]

    operations = [
        migrations.RunPython(look_again, migrations.RunPython.noop),
    ]
