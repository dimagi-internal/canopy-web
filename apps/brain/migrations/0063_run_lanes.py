"""A run that asks several learners' questions keeps which, fixed as it starts (`brain.lanes`)."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("brain", "0062_output_opened")]
    operations = [migrations.AddField(model_name="brainrun", name="lanes",
                                      field=models.JSONField(blank=True, db_default=[], default=list))]
