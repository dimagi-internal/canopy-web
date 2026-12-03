"""A joint target (a project that `includes` others) becomes a target of a learning group holding them, with the runs it
had and what they found. The project it was aimed at is left as it is: its people decide whether it is still wanted."""
from django.db import migrations


def to_groups(apps, schema_editor):
    get = apps.get_model
    Target, Group, Member = (get("brain", n) for n in ("BrainTarget", "LearningGroup", "LearningGroupMember"))
    Run, Output, Schedule = get("brain", "BrainRun"), get("brain", "BrainOutput"), get("harness", "AgentSchedule")
    for t in Target.objects.filter(includes__isnull=False).distinct().select_related("project"):
        p, held = t.project, list(t.includes.all())
        if len(held) < 2:
            held.append(p)
        group, _ = Group.objects.get_or_create(
            workspace_id=t.workspace_id, handle=p.handle, defaults={"name": p.name, "created_by_id": t.created_by_id})
        for m in held:
            Member.objects.get_or_create(group=group, project=m, defaults={"added_by_id": t.created_by_id})
        Output.objects.filter(run__target=t, subject_type="project").update(subject_type="group", subject=str(group.pk))
        Run.objects.filter(target=t, subject_type="project").update(subject_type="group", subject=str(group.pk))
        t.includes.clear()
        Target.objects.filter(pk=t.pk).update(project=None, group=group)
        Schedule.objects.filter(pk=t.schedule_id).update(
            name=f"Learning: {t.capability.name} for {t.workspace_id}/{group.handle}"[:200])
    # What each run was told is kept as a typed document, and `includes` is no longer in its type.
    for run in Run.objects.filter(context__target__has_key="includes").only("pk", "context").iterator():
        run.context["target"].pop("includes")
        Run.objects.filter(pk=run.pk).update(context=run.context)


class Migration(migrations.Migration):
    dependencies = [("brain", "0030_learning_groups")]

    operations = [migrations.RunPython(to_groups, migrations.RunPython.noop)]
