from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0175_fleet_charter_rsa_vouch"),
    ]

    operations = [
        migrations.AddField(
            model_name="runnerfleet",
            name="box_features",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
    ]
