"""Register, dark, the team level's learner: Team learning. It is a `project` learner (a project's own sessions, read on
the consent of everyone in them, its outputs for the project's readers) that looks at how the project's people and
agents work together: handoffs, waiting, who unblocks whom. Registered `enabled` false with no operator: registering it
changes nothing until someone names an operator, switches it on and aims it at a project (`registry.py`)."""
from django.db import migrations


def register(apps, schema_editor):
    BrainCapability = apps.get_model("brain", "BrainCapability")
    BrainCapability.objects.get_or_create(slug="team-learning", defaults={
        "name": "Team learning",
        "description": "How a project's people and agents work together: handoffs, waiting, who unblocks whom.",
        "purpose_class": "project", "subject_type": "project", "purposes": ["team"], "source_kinds": ["session"],
        "output_kinds": ["pattern", "practice", "risk"], "audience": ["project_readers"], "enabled": False})


class Migration(migrations.Migration):
    dependencies = [("brain", "0041_target_person_and_agent")]
    operations = [migrations.RunPython(register, migrations.RunPython.noop)]
