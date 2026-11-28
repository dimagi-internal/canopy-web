"""A learner has a set of operators (`BrainCapability.operators`), each operating where it lives and below, instead of
one canopy-wide operator. Every learner keeps the operator it had, as its first."""
from django.db import migrations, models


def copy_operator(apps, schema_editor):
    caps = apps.get_model("brain", "BrainCapability")
    for cap in caps.objects.exclude(operator__isnull=True):
        cap.operators.add(cap.operator_id)


class Migration(migrations.Migration):
    dependencies = [
        ("agents", "0135_task_recurrence_and_comments"),
        ("brain", "0026_session_triage"),
    ]

    operations = [
        migrations.AddField(
            model_name="braincapability",
            name="operators",
            field=models.ManyToManyField(blank=True, related_name="+", to="agents.agent"),
        ),
        migrations.RunPython(copy_operator, migrations.RunPython.noop),
    ]
