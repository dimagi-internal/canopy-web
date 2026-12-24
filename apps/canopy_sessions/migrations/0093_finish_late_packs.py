"""Finish the tasks packed at last while `record_capture` did not yet act on it.

During the rolling deploy of 0092 a new instance asked the source to pack a KEPT task again
and an old one took the answer: packed, but still kept as "could not be packed", and never
asked for again. Same rule as `handoff.record_capture`.
"""
from django.db import migrations

OWN = ("local_commits", "staged_files", "unstaged_files", "untracked_files", "files", "skipped")
HOLDS_WORK = ("left open: it holds work that never reached the session. It is packed now: "
              "restore it into the session, or close it if it is not needed")


def forwards(apps, schema_editor):
    rows = apps.get_model("canopy_sessions", "SessionHandoff").objects.filter(
        close_status="kept", capture_status="captured", restore_status="",
        close_error__startswith="left open: its work could not be packed")
    for h in rows:
        if any((h.manifest or {}).get(k) for k in OWN):
            h.close_error = HOLDS_WORK
        else:
            h.close_status, h.close_error = "pending", ""
        h.save(update_fields=["close_status", "close_error"])


class Migration(migrations.Migration):

    dependencies = [("canopy_sessions", "0092_handoff_pack_failed_at")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
