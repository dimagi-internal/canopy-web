"""`manage.py knowledge_sync`: bring the knowledge graph in step with every Brain output and project record now (the
tick does the same every 15 minutes; this is the first fill and a manual catch-up). Idempotent."""
from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.brain.knowledge import project


class Command(BaseCommand):
    help = "Bring the knowledge graph in step with Brain's outputs and canopy's project records"

    def handle(self, *args, **options):
        self.stdout.write(str(project.sync()))
