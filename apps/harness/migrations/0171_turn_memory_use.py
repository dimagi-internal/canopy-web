from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("harness", "0170_drop_credential_set"),
    ]

    operations = [
        migrations.AddField(
            model_name="turn",
            name="memory_use",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
