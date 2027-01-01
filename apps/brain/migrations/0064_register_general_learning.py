"""Register, dark, General learning: the learner of the `general` mode (`brain.modes`), which reads each finished session
once and asks what System learning and Project learning ask, filing what it finds under those. Registered `enabled`
false with no operator and no target: registering it changes nothing until someone switches it on and aims it."""
from django.db import migrations


def register(apps, schema_editor):
    BrainCapability = apps.get_model("brain", "BrainCapability")
    BrainCapability.objects.get_or_create(slug="general-learning", defaults={
        "name": "General learning",
        "description": "Reads each finished session once and asks what System learning and Project learning ask, each only "
                       "where everyone in it agreed; what it finds is filed under those.",
        "purpose_class": "general", "subject_type": "system", "purposes": ["general"], "source_kinds": ["session"],
        "output_kinds": [], "audience": [], "enabled": False})


class Migration(migrations.Migration):
    dependencies = [("brain", "0063_run_lanes")]
    operations = [migrations.RunPython(register, migrations.RunPython.noop)]
