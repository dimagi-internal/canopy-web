"""A migration plan and its graph, from nothing on disk."""
from __future__ import annotations

from django.db import migrations
from django.db.migrations.graph import MigrationGraph


def build(*specs):
    """specs: (app, name, parents, operations). Returns (plan, graph)."""
    graph = MigrationGraph()
    plan = []
    for app, name, parents, operations in specs:
        migration = type("M", (migrations.Migration,), {"operations": operations})(name, app)
        graph.add_node((app, name), migration)
        for parent in parents:
            graph.add_dependency(migration, (app, name), parent)
        plan.append(migration)
    return plan, graph
