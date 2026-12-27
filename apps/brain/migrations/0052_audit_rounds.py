from django.db import migrations, models


def drop_unjudged(apps, schema_editor):
    """The audits drawn for people, none of whom answered: an agent judges a new kind of round from here on."""
    apps.get_model("brain", "BrainAudit").objects.filter(labelled_at__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [("brain", "0051_brainpace")]

    operations = [
        migrations.AddField("brainaudit", "answers", models.JSONField(blank=True, db_default={}, default=dict)),
        migrations.AddField("brainaudit", "before", models.BooleanField(db_default=False, default=False)),
        migrations.RunPython(drop_unjudged, migrations.RunPython.noop),
    ]
