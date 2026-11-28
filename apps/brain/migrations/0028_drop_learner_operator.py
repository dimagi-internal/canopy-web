"""The one canopy-wide operator is gone; `operators` (0027) holds it."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("brain", "0027_learner_operators"),
    ]

    operations = [
        migrations.RemoveField(model_name="braincapability", name="operator"),
    ]
