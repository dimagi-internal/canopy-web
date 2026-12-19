from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0161_retire_team_credential"),
    ]

    operations = [
        migrations.AddField(
            model_name="agent",
            name="cli_features",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
