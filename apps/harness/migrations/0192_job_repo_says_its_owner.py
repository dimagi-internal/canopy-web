"""A job's repo is stored as `owner/name`. Until now it was a bare name every box looked for in one
organisation, so each row says that one: it keeps the repo it has always reached."""
from django.db import migrations
from django.db.models import Value
from django.db.models.functions import Concat

OWNER = "dimagi-internal"
UNFINISHED = ("queued", "claimed", "running", "needs_human")


def say_the_owner(apps, schema_editor):
    for model, rows in (("AgentSchedule", {}), ("Turn", {"status__in": UNFINISHED})):
        (apps.get_model("harness", model).objects.filter(**rows).exclude(job_repo="")
         .exclude(job_repo__contains="/").exclude(job_repo__startswith="canopy:")
         .update(job_repo=Concat(Value(f"{OWNER}/"), "job_repo")))


class Migration(migrations.Migration):

    dependencies = [("harness", "0191_job_repo_owner_and_name")]

    operations = [migrations.RunPython(say_the_owner, migrations.RunPython.noop)]
