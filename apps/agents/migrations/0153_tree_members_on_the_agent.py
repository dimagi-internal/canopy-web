"""The 'members inherit agent access' WORKSPACE setting became an AGENT setting
(`member_access.TREE_MEMBERS`). A workspace line the old setting kept stays, as an ordinary line a
person can see and remove, so nobody loses access by this change. Its own migration: it updates
rows other tables reference (CLAUDE.md, migrations)."""
from django.db import migrations


def release(apps, schema_editor):
    apps.get_model("agents", "AgentGrant").objects.filter(
        workspace__isnull=False, managed="members_inherit").update(managed="")


class Migration(migrations.Migration):
    dependencies = [("agents", "0152_agentgrant_managed")]

    operations = [migrations.RunPython(release, migrations.RunPython.noop)]
