from django.apps import AppConfig


class BrainConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.brain"
    label = "brain"

    def ready(self) -> None:
        from apps.common import ticks  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import signals  # noqa: F401, PLC0415  (an activity fold schedules association)
        from . import targets  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        # Links are made off-request: the fold only marks a source due (`associate.schedule`).
        ticks.register("brain.associate", _associate, 60)
        # A removal reaches what was derived from it within one sweep (`cascade.sweep`), and the read record
        # is compacted into each person's disclosure summary (`disclosure.compact`).
        ticks.register("brain.cascade", _cascade, 15 * 60)
        ticks.register("brain.disclosure", _disclosure, 60 * 60)
        # The shadow auto-decider says what it would decide for each open finding, and changes nothing (`autodecide`).
        ticks.register("brain.autodecide.shadow", _shadow, 60 * 60)
        # Each week's round of random audits is drawn once per workspace (`audits.draw`; a later call draws nothing).
        ticks.register("brain.audits.draw", _draw_audits, 6 * 60 * 60)
        # The knowledge graph follows its origins (outputs, projects, HCP entries); only an origin that changed is
        # written. Then the consolidation pass proposes merges and contradictions for a person to decide, and two
        # learners' findings that look like one problem are offered for merging (`alike`).
        ticks.register("brain.knowledge", _knowledge, 15 * 60)
        # A learner that reads each session once it is finished starts as soon as one is due (`modes`).
        ticks.register("brain.finished", _finished, 2 * 60)
        # A learner runs where it is aimed, on each target's own canopy schedule: its fire starts a brain run.
        targets.register()
        # A conversation asked to fix a finding closes itself once that fix is done.
        from apps.canopy_sessions import close_policy  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import fix_done  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        close_policy.register(fix_done.WORK, fix_done.outcome)
        # A dispatch may name the finding its agent is sent to fix.
        from apps.harness import sent_to_fix  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import fixer  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        sent_to_fix.register("finding", fixer.sender)
        # A person's record of what was read of their words, and of what they agreed to, outlives the event log's
        # pruning: the disclosure summary is recomputed from the reads, and the cascade asks who ever agreed.
        from apps.events import services as events  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import consent, readers  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        events.keep(readers.EVENT_SOURCE, "a person's disclosure summary is recomputed from these (apps/brain)")
        events.keep(consent.SOURCE, "who ever agreed to a learning class (apps/brain/cascade.ever_agreed)")


def _associate() -> None:
    from . import associate  # noqa: PLC0415 — models: the app registry is not ready at module load

    associate.run_due()


def _finished() -> None:
    from . import targets  # noqa: PLC0415 — models: the app registry is not ready at module load

    targets.start_finished()


def _cascade() -> None:
    from . import cascade  # noqa: PLC0415 — models: the app registry is not ready at module load

    cascade.sweep()


def _disclosure() -> None:
    from . import disclosure  # noqa: PLC0415 — models: the app registry is not ready at module load

    disclosure.compact()


def _shadow() -> None:
    from . import autodecide  # noqa: PLC0415 — models: the app registry is not ready at module load

    autodecide.sweep()


def _draw_audits() -> None:
    from . import audits  # noqa: PLC0415 — models: the app registry is not ready at module load

    audits.draw()


def _knowledge() -> None:
    from . import alike  # noqa: PLC0415 — models: the app registry is not ready at module load
    from .knowledge import consolidate, project  # noqa: PLC0415 — models: the app registry is not ready at module load

    project.sync()
    consolidate.run()
    alike.look()
