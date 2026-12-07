from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0151_keeper_refusals"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentgrant",
            name="managed",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
    ]
