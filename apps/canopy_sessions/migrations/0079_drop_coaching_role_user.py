"""The column that named a person coach goes; no role holds one (0077, 0078)."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('canopy_sessions', '0078_coaching_role_is_an_agent'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='coachingrole',
            name='user',
        ),
    ]
