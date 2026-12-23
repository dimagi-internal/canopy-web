from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0177_machineagenttoken"),
    ]

    operations = [
        migrations.AddField(
            model_name="runnerfleettree",
            name="box_features",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
    ]
