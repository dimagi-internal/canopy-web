"""Rewrite the stored reason of the two seeded confined-email rules.

The old text blamed "a caller who is not the owner", which reads as if every non-owner is
rejected; the rule matches only a CONFINED turn (read mode or a host site). Only a row whose
reason is EXACTLY the retired seeded text changes; one a person edited is left alone. Its own
migration: it updates rows other tables reference (CLAUDE.md, migrations)."""
from django.db import migrations

OLD = ("email from a caller who is not the owner runs in manual mode, and {where} has no one "
       "to approve the reply.")
NEW = ("email from someone who may use only the agent's read mode or a host site runs in manual "
       "mode (such a turn is never run in auto), and {where} has no one to approve the reply.")
WHERE = {
    "email-confined-manual-cloud": "a cloud session",
    "email-confined-manual-laptop": "a laptop session nobody is watching",
}


def rewrite(apps, schema_editor):
    rule = apps.get_model("admission", "AdmissionRule")
    for key, where in WHERE.items():
        rule.objects.filter(seed_key=key, reason=OLD.format(where=where)).update(
            reason=NEW.format(where=where))


class Migration(migrations.Migration):
    dependencies = [("admission", "0014_agent_daily_turns")]

    operations = [migrations.RunPython(rewrite, migrations.RunPython.noop)]
