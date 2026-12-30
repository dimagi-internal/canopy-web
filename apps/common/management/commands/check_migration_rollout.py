"""Fail a PR whose new migrations would break the release still serving during a deploy.

    manage.py check_migration_rollout --base <sha>    # CI, on every PR

The deploy migrates before the service rolls, so the previous release serves for about
3.5 minutes against the new schema. `migrate_for_rollout` protects it from pure drops by
holding them until after the rollout. It cannot protect it from:

- a rename of a column or table (RenameField, RenameModel, AlterModelTable, an AlterField
  that changes db_column): it is not a drop, so it runs before the rollout, and every
  query the old release makes on that model fails;
- raw SQL that drops or renames a column or table;
- a drop that has an AddField or RunPython behind it in the same app: the whole deploy
  falls back to a plain `migrate`, and the dropped column vanishes under the old release;
- work a migration makes due at once (`some_due_at=now`, a new row whose due time defaults to now, or a
  status set to `pending`): the old release does it, by the old rule, and nothing is left for the new
  one (`apps/common/rollout.py`).

Each of these is a PR-time failure here, with the fix. A migration whose window is
genuinely fine (a table nothing reads on a request path) says so on a line of its own:

    # rollout-safe: <why the old release does not read it>
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import migrations
from django.db.migrations.loader import MigrationLoader

from apps.common.management.commands.migrate_for_rollout import split_plan

MARKER = re.compile(r"^\s*#\s*rollout-safe:\s*\S", re.MULTILINE)
RAW_SQL_BREAK = re.compile(r"\b(DROP\s+(COLUMN|TABLE)|RENAME\s+(COLUMN|TO)\b)", re.IGNORECASE)
_NAME = r'"?(\w+)"?'
# What a raw statement takes away: (table, column), or (table, None) for the whole table.
RAW_SQL_TARGETS = (
    re.compile(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}\s+DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?{_NAME}", re.I),
    re.compile(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}\s+RENAME\s+COLUMN\s+{_NAME}", re.I),
    re.compile(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}\s+RENAME\s+TO\b()", re.I),
    re.compile(rf"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}()", re.I),
)
MIGRATION_FILE = re.compile(r"^(?:.*/)?migrations/\d{4}_[^/]*\.py$")

#: The columns a clock reads to know what to do now.
DUE_COLUMN = re.compile(r"(?:\w+_)?due_at|next_\w*_?at|run_once_at|unpause_at")

#: What says that a row waits for a worker, and the words that say so.
STATUS_COLUMN = re.compile(r"(?:\w+_)?(?:status|state)")
WAITING = ("pending", "queued", "waiting")

RENAME_FIX = (
    "Add the new column, copy the data and point the code at it in this PR; drop the old "
    "one in a later PR (the pipeline holds a pure drop until after the rollout)."
)
SQL_FIX = (
    "Do the drop as a RemoveField/DeleteModel the pipeline can hold back, or do the "
    "rename as add-copy-then-drop across two PRs."
)
FALLBACK_FIX = (
    "Put the drop in a migration of its own, last in its app, with anything new in an "
    "earlier migration; or ship the drop in a later PR."
)

DUE_FIX = (
    "Make it due after the rollout: `after_rollout()` from apps.common.rollout. Until then the release "
    "before this one runs the clocks, and would do the work by its own rule."
)
WAITING_FIX = (
    "The release before this one takes such rows up at once. Ship the new rule first and queue the rows in a "
    "later deploy; if the old release does this work right, say so with `# rollout-safe: <why>`."
)


@dataclass(frozen=True)
class Problem:
    migration: str
    what: str
    fix: str

    def __str__(self) -> str:
        return f"{self.migration}: {self.what}\n    fix: {self.fix}"


def _database_ops(operations):
    """Every operation that reaches the database, unwrapping SeparateDatabaseAndState."""
    for op in operations:
        if isinstance(op, migrations.SeparateDatabaseAndState):
            yield from _database_ops(op.database_operations)
        else:
            yield op


def _sql_text(sql) -> str:
    if isinstance(sql, (list, tuple)):
        return " ".join(_sql_text(s) for s in sql)
    return str(sql)


def _live_columns(state) -> set[tuple[str, str | None]]:
    """(table, column) and (table, None) for everything the models in `state` read."""
    live = set()
    for model in state.apps.get_models():
        table = model._meta.db_table
        live.add((table, None))
        live.update((table, f.column) for f in model._meta.local_concrete_fields)
    return live


def _raw_sql_breaks(sql: str, before_state) -> str | None:
    """The statement in `sql` that takes away something the previous release reads, if any.

    A column the models stopped naming in an earlier deploy is the safe second step of a
    drop, so it passes. Without a state, or for a statement it cannot read, it flags.
    """
    hit = RAW_SQL_BREAK.search(sql)
    if not hit:
        return None
    if before_state is None:
        return hit.group(0)
    targets = [(m.group(1), m.group(2) or None) for pattern in RAW_SQL_TARGETS for m in pattern.finditer(sql)]
    if not targets:
        return hit.group(0)
    live = _live_columns(before_state)
    for table, column in targets:
        if (table, column) in live:
            return f"{hit.group(0)} {table}.{column}" if column else f"{hit.group(0)} {table}"
    return None


def column_breaks(migration, before_state=None) -> list[str]:
    """What, in one migration applied before the rollout, the previous release cannot survive."""
    found = []
    for op in _database_ops(migration.operations):
        name = type(op).__name__
        if isinstance(op, migrations.RenameField):
            found.append(f"{name} {op.model_name}.{op.old_name} -> {op.new_name}")
        elif isinstance(op, migrations.RenameModel):
            found.append(f"{name} {op.old_name} -> {op.new_name}")
        elif isinstance(op, migrations.AlterModelTable):
            found.append(f"{name} {op.name} -> {op.table}")
        elif isinstance(op, migrations.AlterField) and before_state is not None:
            old = before_state.models.get((migration.app_label, op.model_name_lower))
            old_field = old.fields.get(op.name) if old else None
            if old_field is not None and old_field.db_column != op.field.db_column:
                found.append(f"{name} {op.model_name}.{op.name} changes db_column")
        elif isinstance(op, migrations.RunSQL):
            broken = _raw_sql_breaks(_sql_text(op.sql), before_state)
            if broken:
                found.append(f"RunSQL that drops or renames ({broken})")
    return found


def _is_after_rollout(value: ast.expr, later: set[str]) -> bool:
    """`after_rollout()`, a name that holds it, or nothing at all (None takes the row off the clock)."""
    if isinstance(value, ast.Constant) and value.value is None:
        return True
    names = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
    return bool(names & later) or any(isinstance(n, ast.Attribute) and n.attr == "after_rollout" for n in ast.walk(value))


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _values_set(tree: ast.AST) -> list[tuple[str, ast.expr]]:
    """(column, value) for what a migration's own code sets: as an argument (`update(x_due_at=...)`), a key
    (`{"x_due_at": ...}`, `row["x_due_at"] = ...`), an attribute, or by `setattr`; the column may be a constant's name.
    A field's own definition (`AddField`) sets no row's value and is not one of these."""
    text = _constants(tree)

    def column(node) -> str:
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else text.get(
            getattr(node, "id", ""), "")

    sets: list[tuple[str, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = _called(node)
            if called not in ("filter", "exclude", "get", "Q"):   # these read
                sets += [(k.arg, k.value) for k in node.keywords if k.arg]
            if called == "setattr" and len(node.args) == 3:
                sets.append((column(node.args[1]), node.args[2]))
        elif isinstance(node, ast.Dict):
            sets += [(column(k), v) for k, v in zip(node.keys, node.values, strict=True)]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            pairs = [(t, node.value) for t in (node.targets if isinstance(node, ast.Assign) else [node.target])]
            for target, value in pairs:
                if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):   # a.x, a.y = 1, 2
                    pairs += zip(target.elts, value.elts, strict=False)
                elif isinstance(target, ast.Attribute):
                    sets.append((target.attr, value))
                elif isinstance(target, ast.Subscript):
                    sets.append((column(target.slice), value))
    return sets


def _constants(tree: ast.AST) -> dict[str, str]:
    return {t.id: n.value.value for n in ast.walk(tree)
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
            for t in n.targets if isinstance(t, ast.Name)}


def _model_of(node: ast.expr | None) -> tuple[str, str] | None:
    """("brain", "brainsource") for `apps.get_model("brain", "BrainSource")`, however it is spelled."""
    if not (isinstance(node, ast.Call) and _called(node) == "get_model"):
        return None
    named = ".".join(str(a.value) for a in node.args if isinstance(a, ast.Constant)).lower().split(".")
    return (named[0], named[1]) if len(named) == 2 else None


def _made_due_by_default(tree: ast.AST, sets, defaults) -> set[str]:
    """The due times that rows made here get from their model's default, because the code does not set them."""
    held = {t.id: _model_of(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Name) and _model_of(n.value)}
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        made = node.func
        if _called(node) in ("create", "get_or_create", "update_or_create"):
            while isinstance(made, ast.Attribute) or (isinstance(made, ast.Call) and not _model_of(made)):
                made = made.value if isinstance(made, ast.Attribute) else made.func
        model = _model_of(made) or held.get(getattr(made, "id", ""))
        if model is None:
            continue
        named = {k.arg for k in node.keywords}
        inside = {k.value for d in ast.walk(node) if isinstance(d, ast.Dict) for k in d.keys if isinstance(k, ast.Constant)}
        if None in named:   # **row: whatever the code sets anywhere
            inside |= {name for name, _ in sets}
        found |= set(defaults(*model)) - named - inside
    return found


def due_defaults(state):
    """A model's due columns that a new row gets a time in unless it says otherwise."""
    def of(app: str, model: str) -> list[str]:
        known = state.models.get((app, model))
        return [name for name, field in known.fields.items()
                if DUE_COLUMN.fullmatch(name) and field.has_default() and field.default is not None] if known else []
    return of


def work_due_at_once(source: str, defaults=lambda app, model: ()) -> list[str]:
    """The due columns a migration's own code sets to a time that is not `after_rollout()`, or leaves to a default."""
    tree = ast.parse(source)
    later = {"after_rollout"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "apps.common.rollout":
            later |= {a.asname or a.name for a in node.names if a.name == "after_rollout"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_after_rollout(node.value, later) and not isinstance(node.value, ast.Constant):
            later |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    sets = _values_set(tree)
    at_once = {name for name, value in sets if DUE_COLUMN.fullmatch(name) and not _is_after_rollout(value, later)}
    return sorted(at_once | _made_due_by_default(tree, sets, defaults))


def work_set_waiting(source: str) -> list[str]:
    """The status columns a migration's own code sets to a word a worker looks for (`WAITING`)."""
    tree = ast.parse(source)
    text = _constants(tree)
    return sorted({name for name, value in _values_set(tree) if STATUS_COLUMN.fullmatch(name)
                   and (getattr(value, "value", None) if isinstance(value, ast.Constant)
                        else text.get(getattr(value, "id", ""))) in WAITING})


def problems(plan, graph, before_state=lambda migration: None) -> list[Problem]:
    """Problems with a forwards plan of new migrations, as the deploy would run it."""
    split = split_plan(plan, graph)
    if split.fallback_reason:
        culprit = split.fallback_reason.split(" ", 1)[0]
        return [Problem(culprit, f"falls back to a plain migrate: {split.fallback_reason}", FALLBACK_FIX)]
    found = []
    for migration in split.now:
        label = f"{migration.app_label}.{migration.name}"
        for what in column_breaks(migration, before_state(migration)):
            fix = SQL_FIX if what.startswith("RunSQL") else RENAME_FIX
            found.append(Problem(label, f"runs before the rollout: {what}", fix))
    return found


def _added_migration_files(base: str) -> list[Path]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=A", f"{base}...HEAD"],
        cwd=settings.BASE_DIR,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [Path(settings.BASE_DIR) / p for p in out.split() if MIGRATION_FILE.match(p)]


class Command(BaseCommand):
    help = "Fail when new migrations would break the release still serving during a deploy."

    def add_arguments(self, parser):
        parser.add_argument("--base", required=True, help="the commit the PR branches from")

    def handle(self, *args, base, **options):
        try:
            added = {p.resolve() for p in _added_migration_files(base)}
        except subprocess.CalledProcessError as exc:
            raise CommandError(f"git diff against {base} failed: {exc.stderr}") from exc
        if not added:
            self.stdout.write("No new migrations.")
            return

        loader = MigrationLoader(None, ignore_no_migrations=True)
        graph = loader.graph
        new, waived = {}, []
        for key, migration in graph.nodes.items():
            path = Path(sys.modules[type(migration).__module__].__file__).resolve()
            if path not in added:
                continue
            if MARKER.search(path.read_text()):
                waived.append(f"{key[0]}.{key[1]}")
            else:
                new[key] = migration

        plan, seen = [], set()
        for leaf in graph.leaf_nodes():
            for key in graph.forwards_plan(leaf):
                if key in new and key not in seen:
                    seen.add(key)
                    plan.append(new[key])

        found = problems(
            plan,
            graph,
            lambda m: loader.project_state((m.app_label, m.name), at_end=False),
        )
        for (app, name), migration in new.items():
            source = Path(sys.modules[type(migration).__module__].__file__).read_text()
            found += [Problem(f"{app}.{name}", f"sets {column} for the release still serving", DUE_FIX)
                      for column in work_due_at_once(source, due_defaults(loader.project_state((app, name))))]
            found += [Problem(f"{app}.{name}", f"sets {column} waiting for the release still serving", WAITING_FIX)
                      for column in work_set_waiting(source)]
        for label in waived:
            self.stdout.write(f"{label}: marked rollout-safe, not checked")
        if not found:
            self.stdout.write(f"{len(plan)} new migration(s) are safe for the running release.")
            return
        for problem in found:
            self.stderr.write(f"::error::{problem}")
        raise CommandError(
            f"{len(found)} migration problem(s) would break the release still serving during the deploy. "
            "If the window is genuinely fine, add `# rollout-safe: <why>` to the migration."
        )
