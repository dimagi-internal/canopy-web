"""A command a schedule or another program started a session with ("/ada:turn …") was stored as typed by a person, because the
transcript keeps it in tags that the sent prompt does not have. Judge those rows again by the live rule
(`transcript_read.is_human_input`). It sets one column of `Message`, which nothing references. Once a deploy has run it,
its body may become a no-op."""
from django.db import migrations

#: Sessions read at a time.
BATCH = 200


def untype(apps, schema_editor):
    rows = apps.get_model("canopy_sessions", "Message").objects.filter(
        role="user", typed=True, author__isnull=True, plaintext__startswith="<command-")
    session_ids = list(rows.order_by().values_list("session_id", flat=True).distinct())
    if not session_ids:
        return
    # The live models: the rule finds a session's own turns through the runner's binding, which the historical one lacks.
    from apps.canopy_sessions import transcript_read
    from apps.canopy_sessions.models import Message, Session

    for start in range(0, len(session_ids), BATCH):
        wrong = []
        for session in (Session.objects.filter(pk__in=session_ids[start:start + BATCH])
                        .select_related("runner_binding").only("agent_id", "runner_binding__session_key")):
            program = transcript_read.program_prompts(session)
            wrong += [m.pk for m in Message.objects.filter(session=session, role="user", typed=True, author__isnull=True,
                                                           plaintext__startswith="<command-")
                      .only("role", "plaintext", "content", "author") if not transcript_read.is_human_input(m, program)]
        Message.objects.filter(pk__in=wrong).update(typed=False)


class Migration(migrations.Migration):
    dependencies = [("canopy_sessions", "0103_pr_watch_end_link")]
    operations = [migrations.RunPython(untype, migrations.RunPython.noop)]
