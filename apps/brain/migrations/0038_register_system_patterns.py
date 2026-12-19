"""Register, dark, the `aggregate` class's learner: System patterns. A person's sessions count toward its patterns only
when they agreed to `aggregate` (or to `system`, which allows more), and only in patterns seen in the sessions of at
least five people, never quoted (`apps/brain/aggregate.py`). Registered `enabled` false with no operator: registering
it changes nothing until a canopy admin names an operator and switches it on (`registry.py`)."""
from django.db import migrations


def register(apps, schema_editor):
    BrainCapability = apps.get_model("brain", "BrainCapability")
    BrainCapability.objects.get_or_create(slug="system-patterns", defaults={
        "name": "System patterns",
        "description": "Canopy learns what goes wrong for many people at once, never quoting or naming anyone.",
        "purpose_class": "aggregate", "subject_type": "system", "purposes": ["improve"], "source_kinds": ["session"],
        "output_kinds": ["pattern"], "audience": ["canopy_admins", "agent_admins"], "enabled": False})


class Migration(migrations.Migration):
    dependencies = [("brain", "0037_audits")]
    operations = [migrations.RunPython(register, migrations.RunPython.noop)]
