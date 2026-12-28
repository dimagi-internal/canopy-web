"""Each opted-in project's GitHub `owner/name`, where it can be established and only there.

Until now a project was a bare name that every cloud box looked for in one organisation. So:
a project a cloud box holds is that organisation's repo of the name, which is what the box works in
today. Any other is the one repo of that name its owner's own sessions pushed to, the runner was asked
to clone, or the agent of that name comes from; when those name several, the one a cloud box reaches
today if it is among them, else none. A project left with none runs on laptops as before, and its
owner says whose it is in Settings before a cloud box takes it."""
import re
from collections import defaultdict

from django.db import migrations

OWNER = "dimagi-internal"
GITHUB = re.compile(r"github\.com[/:]([A-Za-z0-9][A-Za-z0-9_-]{0,38})/([A-Za-z0-9][A-Za-z0-9._-]{0,99}?)(?:\.git)?/?$", re.I)


def _address(url):
    found = GITHUB.search((url or "").strip())
    return "/".join(found.groups()) if found else ""


def _established(name, on_cloud, seen):
    today = f"{OWNER}/{name}"
    if on_cloud:
        return today
    seen = {s.lower(): s for s in seen if s}
    if today.lower() in seen:
        return today
    return next(iter(seen.values())) if len(seen) == 1 else ""


def say_whose(apps, schema_editor):
    model = lambda app, name: apps.get_model(app, name).objects  # noqa: E731
    agents = {a.slug: _address(a.repo_url) for a in model("agents", "Agent").exclude(repo_url="").only("slug", "repo_url")}
    for row in model("harness", "ProjectOptIn").all():
        names, on_cloud, seen = set(row.projects or []) | set(row.workspaces or {}), set(), defaultdict(set)
        runners = list(model("harness", "Runner").filter(owner_id=row.user_id).exclude(status="retired"))
        for runner in runners:
            held = {p for p in (runner.capabilities or {}).get("projects") or [] if p}
            names |= held
            if runner.kind == "cloud":
                on_cloud |= held
        for ask in model("harness", "RunnerProjectRequest").filter(runner__in=runners):
            seen[ask.name].add(_address(ask.repo_url))
        for project, activity in (model("canopy_sessions", "Session").filter(created_by_id=row.user_id, project__in=names)
                                  .exclude(project="").values_list("project", "activity").iterator()):
            remotes = (activity.get("remotes") if isinstance(activity, dict) else None) or []
            seen[project] |= {r for r in remotes if isinstance(r, str) and r.rpartition("/")[2] == project.lower()}
        for name in names & set(agents):
            seen[name].add(agents[name])
        said = {n: found for n in sorted(names)
                if n and "/" not in n and (found := _established(n, n in on_cloud, seen[n]))}
        if said:
            row.repos = {**said, **(row.repos or {})}
            row.save(update_fields=["repos"])


class Migration(migrations.Migration):

    dependencies = [
        ("harness", "0193_project_repo_owner_and_name"),
        ("agents", "0180_project_update_superseded"),
        ("canopy_sessions", "0097_closed_work_and_blocked"),
    ]

    operations = [migrations.RunPython(say_whose, migrations.RunPython.noop)]
