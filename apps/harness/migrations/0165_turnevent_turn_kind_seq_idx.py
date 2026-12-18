"""Index a turn's events by kind, newest first, for `claim._note_skips`.

Every claim poll asks, for up to five turns the box passed over, for their recent
`waiting` events (`kind = 'waiting' AND ts >= … AND turn_id = … ORDER BY seq DESC`).
With only (turn, seq) to go on, each read walked back through every event the turn
has: pg_stat_statements put it at 188k calls and 2M blocks read.

Built CONCURRENTLY on Postgres, as `canopy_sessions` 0054: the table is ~600k rows
written on every turn event, so a plain CREATE INDEX would hold those writes. The
sqlite test database has no CONCURRENTLY, so there it is an ordinary AddIndex.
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
        ("harness", "0164_fleet_tree_display_name_backfill"),
    ]

    operations = [
        _AddIndexConcurrentlyOnPostgres(
            model_name="turnevent",
            index=models.Index(fields=["turn", "kind", "-seq"], name="turnevent_turn_kind_seq_idx"),
        ),
    ]
