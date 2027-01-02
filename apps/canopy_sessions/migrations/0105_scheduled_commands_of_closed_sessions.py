"""0104 again, for the sessions it passed over: one that is closed has no key left on its binding, so the turn that started it was
not found. `transcript_read.program_prompts` now finds it by the turn's own link. Once a deploy has run it, its body may become
a no-op."""
import importlib

from django.db import migrations


def untype(apps, schema_editor):
    importlib.import_module("apps.canopy_sessions.migrations.0104_scheduled_commands_not_typed").untype(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("canopy_sessions", "0104_scheduled_commands_not_typed")]
    operations = [migrations.RunPython(untype, migrations.RunPython.noop)]
