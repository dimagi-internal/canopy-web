"""`BrainTarget.includes` is gone; a learning group (0030, filled by 0031) holds what it held."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("brain", "0031_joint_targets_to_groups")]

    operations = [migrations.RemoveField(model_name="braintarget", name="includes")]
