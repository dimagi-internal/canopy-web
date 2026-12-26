"""Emails now live in `AppEmail` (0014). The old held-back ones are cancelled, never sent, and what the old rows
and the history kept of addresses and texts is erased; that each thing happened stays."""
from django.db import migrations


def retire(apps, schema_editor):
    old = apps.get_model("workspace_apps", "AppScheduledEmail")
    old.objects.filter(status="scheduled").update(status="cancelled", note="retired with the old sender; never sent")
    old.objects.update(to="", subject="", body="")
    event = apps.get_model("workspace_apps", "AppRecordEvent")
    for e in event.objects.exclude(effects=[]).only("pk", "effects").iterator(chunk_size=500):
        kept = [{k: v for k, v in x.items() if k not in ("to", "subject", "body")} if x.get("type") == "email" else x
                for x in e.effects]
        if kept != e.effects:
            event.objects.filter(pk=e.pk).update(effects=kept)


class Migration(migrations.Migration):
    dependencies = [("workspace_apps", "0014_app_email")]
    operations = [migrations.RunPython(retire, migrations.RunPython.noop)]
