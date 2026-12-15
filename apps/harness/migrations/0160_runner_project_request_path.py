from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0159_fleet_rsa_keys"),
    ]

    operations = [
        migrations.AddField(
            model_name="runnerprojectrequest",
            name="path",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
    ]
