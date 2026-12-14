from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("canopy_sessions", "0081_conversation_key_versions"),
    ]

    operations = [
        migrations.AddField(
            model_name="session",
            name="reported_back_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
