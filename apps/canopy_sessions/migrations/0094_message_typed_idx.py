"""Index the lines people typed, in order, for a session's opening (`transcript_read.with_opening`).

The session list names each conversation by the first line a person typed. With only the plain
session index to go on, Postgres read every message of the session (~320 on average in prod's
plan) and sorted them, for each of the list's 200 rows. The index is partial, so it holds only
the typed lines and a transcript's other rows never touch it.

Built CONCURRENTLY on Postgres, as 0054: a plain CREATE INDEX would hold every message write
while it runs. The sqlite test database has no CONCURRENTLY, so there it is an ordinary AddIndex.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class _AddIndexConcurrentlyOnPostgres(AddIndexConcurrently):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        return migrations.AddIndex.database_forwards(self, app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        return migrations.AddIndex.database_backwards(self, app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("canopy_sessions", "0093_finish_late_packs"),
    ]

    operations = [
        _AddIndexConcurrentlyOnPostgres(
            model_name="message",
            index=models.Index(fields=["session", "turn_index"], name="message_typed_idx",
                               condition=models.Q(role="user", typed=True)),
        ),
    ]
