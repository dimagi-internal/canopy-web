"""`manage.py brain_purge_run_copies [--apply]`: delete the words of every copy a box made of a learning run's
conversation (`brain.runs.run_copies`), which archives it. A copy carries no `brain_run` stamp, so the agent's login and
admins could read what the run read, and it could be learned from; the cascade never reached it. Deleting its content
(`content_deletion.delete_content`) also withdraws it as a learning source and takes what came from it
(`brain.signals`). A dry run by default: it lists what it would delete."""
from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.brain import runs
from apps.canopy_sessions import content_deletion


class Command(BaseCommand):
    help = "Delete the words of the copies boxes made of learning runs' conversations."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="delete; without it, only list")

    def handle(self, *args, apply, **opts):
        copies = runs.run_copies()
        done = 0
        for copy, conversation in copies:
            line = f"{copy.pk} ({copy.agent.slug}, {copy.title!r}) copies run conversation {conversation.pk}"
            if not apply:
                self.stdout.write(f"would delete {line}")
                continue
            try:
                content_deletion.delete_content(copy, by=None)
            except ValueError as e:                                      # a live turn: left for a later run
                self.stdout.write(f"skipped {line}: {e}")
                continue
            done += 1
            self.stdout.write(f"deleted {line}")
        self.stdout.write(f"{len(copies)} cop{'y' if len(copies) == 1 else 'ies'}"
                          + (f", {done} deleted" if apply else " (dry run; --apply deletes)"))
