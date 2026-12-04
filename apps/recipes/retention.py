"""Recipe runs past their `delete_after` are deleted, with their `AgentRun`.

Runs are kept only as long as someone asked (a run's `delete_after`, or its
recipe's `default_retention_days` when it was started), so a run shared for
review can go once it has been read. Artifacts outside canopy (a Drive doc, a
sheet) are untouched: canopy holds only their links. Run by the off-request
clock (`apps.py`) and by `manage.py recipe_run_sweep`.
"""
from __future__ import annotations

from django.utils import timezone

from apps.agent_runs.models import AgentRun

from .models import RecipeRun


def due(now=None):
    return RecipeRun.objects.filter(delete_after__isnull=False, delete_after__lte=now or timezone.now())


def sweep(*, dry_run: bool = False, now=None) -> list[str]:
    """Delete every run past its `delete_after`; the ext_ids it deleted (or would)."""
    ids = list(due(now).values_list("agent_run_id", "agent_run__ext_id"))
    if not dry_run and ids:
        AgentRun.objects.filter(pk__in=[pk for pk, _ in ids]).delete()
    return [ext for _, ext in ids]
