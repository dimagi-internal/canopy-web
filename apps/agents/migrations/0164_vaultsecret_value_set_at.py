from django.db import migrations, models
from django.db.models import F


def backfill(apps, schema_editor):
    # Until now a value's last write was the best word on when it was set. From here a key
    # rotation moves `updated_at` but not this, so every existing row needs its own copy.
    apps.get_model("agents", "VaultSecret").objects.filter(value_set_at__isnull=True).update(
        value_set_at=F("updated_at"))


class Migration(migrations.Migration):

    dependencies = [
        ('agents', '0163_remove_agent_cli_features'),
    ]

    operations = [
        migrations.AddField(
            model_name='vaultsecret',
            name='value_set_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
