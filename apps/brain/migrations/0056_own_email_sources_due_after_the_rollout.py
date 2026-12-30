"""Look again at the sources a person's own email had shut, an hour from now. A migration runs while the version before
it still serves, and that version's ticks took everything 0055 made due and read it by the old rule."""
import datetime as dt

from django.db import migrations
from django.utils import timezone

AFTER = dt.timedelta(hours=1)


def look_again(apps, schema_editor):
    BrainSource = apps.get_model("brain", "BrainSource")
    SourceParticipant = apps.get_model("brain", "SourceParticipant")
    shut = SourceParticipant.objects.filter(contact__user__isnull=False).values("source_id")
    BrainSource.objects.filter(pk__in=shut, kind="session", state="open").update(associate_due_at=timezone.now() + AFTER)


class Migration(migrations.Migration):

    dependencies = [
        ("brain", "0055_own_email_sources_due"),
        ("contacts", "0037_person_address_confirmed"),
    ]

    operations = [
        migrations.RunPython(look_again, migrations.RunPython.noop),
    ]
