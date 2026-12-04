"""Delete recipe runs past their `delete_after` (`apps/recipes/retention.py`)."""
from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.recipes.retention import sweep


class Command(BaseCommand):
    help = "Delete recipe runs (and their agent runs) past their delete_after. Artifacts outside canopy are untouched."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="List what would be deleted; delete nothing.")

    def handle(self, *args, dry_run: bool = False, **options):
        gone = sweep(dry_run=dry_run)
        verb = "would delete" if dry_run else "deleted"
        self.stdout.write(f"{verb} {len(gone)} recipe run(s)")
        for ext_id in gone:
            self.stdout.write(f"  {ext_id}")
