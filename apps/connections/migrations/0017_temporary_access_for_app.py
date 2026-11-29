"""A grant for screens names what it is for: one workspace app, or the screens in no app.

Grants made before this are kept as they were made, for the person's screens in the workspace, which
now means the screens that are in no app (`for_app` ""). An app's page no longer uses one, so a person
using an app allows it once more, for that app.
"""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("connections", "0016_temporary_access_renews"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="temporaryaccess",
            name="one_temporary_access_for_screens",
        ),
        migrations.AddField(
            model_name="temporaryaccess",
            name="for_app",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
        ),
        migrations.AddConstraint(
            model_name="temporaryaccess",
            constraint=models.UniqueConstraint(
                condition=models.Q(("agent__isnull", True)),
                fields=("user", "app", "for_app"),
                name="one_temporary_access_for_screens",
            ),
        ),
    ]
