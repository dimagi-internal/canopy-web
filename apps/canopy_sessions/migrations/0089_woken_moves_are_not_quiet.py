from django.db import migrations


def forwards(apps, schema_editor):
    """A woken move was marked by `woken_at`; from here it is one that is no longer `quiet`."""
    apps.get_model("canopy_sessions", "SessionHandoff").objects.filter(
        woken_at__isnull=False).update(quiet=False)


class Migration(migrations.Migration):

    dependencies = [("canopy_sessions", "0088_quiet_moves")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
