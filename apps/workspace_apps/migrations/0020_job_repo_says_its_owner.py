"""An app job's repo is `owner/name`, or a bare name read in its agent's own organisation. The bare
names saved so far meant one organisation's (`harness.0192`), and are written out in full, so an
installed app keeps asking for the repo, and the AWS roles, it has now."""
from django.db import migrations

OWNER = "dimagi-internal"


def _full(repo):
    return repo if not isinstance(repo, str) or not repo or "/" in repo else f"{OWNER}/{repo}"


def say_the_owner(apps, schema_editor):
    for model in ("AppTemplateVersion", "AppInstallation"):
        for row in apps.get_model("workspace_apps", model).objects.filter(manifest__has_key="jobs").iterator():
            jobs = row.manifest.get("jobs")
            if not isinstance(jobs, dict) or not jobs:
                continue
            after = {k: {**j, "repo": _full(j.get("repo"))} for k, j in jobs.items()}
            if after != jobs:
                row.manifest = {**row.manifest, "jobs": after}
                row.save(update_fields=["manifest"])
    for run in apps.get_model("workspace_apps", "AppJobRun").objects.filter(status__in=("waiting", "live")):
        if _full(run.spec.get("repo")) != run.spec.get("repo"):
            run.spec = {**run.spec, "repo": _full(run.spec["repo"])}
            run.save(update_fields=["spec"])


class Migration(migrations.Migration):

    dependencies = [("workspace_apps", "0019_drop_scheduled_email"), ("harness", "0192_job_repo_says_its_owner")]

    operations = [migrations.RunPython(say_the_owner, migrations.RunPython.noop)]
