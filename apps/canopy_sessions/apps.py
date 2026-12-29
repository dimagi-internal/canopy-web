import datetime as dt

from django.apps import AppConfig


class CanopySessionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.canopy_sessions"
    label = "canopy_sessions"

    def ready(self) -> None:
        from . import departure  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        departure.register()
        from apps.harness import schedule_hooks  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from .coaching import nobody_enrolled  # noqa: PLC0415 — ready(): as above

        schedule_hooks.register_idle_check("coaching_pass", nobody_enrolled)
        from . import signals  # noqa: F401  (Message projection receiver)
        from . import autotitle  # noqa: F401  (auto-title receiver)
        from . import child_failed  # noqa: F401, PLC0415 — ready(): a failed managed child tells its parent
        from . import child_signals  # noqa: F401, PLC0415 — ready(): a managed child's ask, answer and idle reach its parent
        from . import person_wrote  # noqa: F401, PLC0415 — ready(): a person's message withdraws a waiting carry-on
        # Shared chat secrets past their 30 minutes are deleted off-request, so the
        # ciphertext goes even if nobody reads the chat again.
        from apps.common import ticks

        ticks.register("canopy_sessions.purge_expired_secrets", _purge_expired_secrets, 60)
        # A transfer whose source never answers goes on without its snapshot.
        ticks.register("canopy_sessions.settle_handoffs", _settle_handoffs, 30)
        # A leaving runner's sessions move once no turn drives them (`runner_leave`);
        # the backstop for a turn whose end its box reported late.
        ticks.register("canopy_sessions.runner_leave", _drain_leaving_runners, 30)
        # A move asked for during a turn is made when it ends (`transfer_requests.after_turn`);
        # the backstop for a box that still reported the session at work then.
        ticks.register("canopy_sessions.kept_transfers", _make_kept_transfers, 30)
        # A laptop parked at its Claude usage cap: what it holds up moves (`cap_pause`);
        # the backstop for a turn still running when the pause began.
        ticks.register("canopy_sessions.cap_pause", _move_off_capped_laptops, 60)
        # A private conversation's page no turn ever ends for is forgotten after a while.
        ticks.register("canopy_sessions.forget_idle_sensitive_pages", _forget_idle_sensitive_pages, 60)
        # A private conversation's file is held for its agent no longer than its turn's words.
        ticks.register("canopy_sessions.private_attachments", _sweep_private_attachments, 60)
        # The clock for the one change nothing reports: a runner that died. Off-request:
        # it re-derives every unfinished turn's reach, which on a runner's ~10s report
        # was most of that report's queries. It keeps its own fleet-wide lock.
        from .status_feed import SWEEP_EVERY_SECONDS, sweep  # noqa: PLC0415 — ready(): app registry loaded

        ticks.register("canopy_sessions.turn_status_sweep", sweep, SWEEP_EVERY_SECONDS, dedupe=False)
        # A fault the fleet owns on a session (a stall, a message no turn picked up) is
        # retried where that is safe, else handed to a failure investigation (`faults`).
        ticks.register("canopy_sessions.faults_sweep", _sweep_faults, 60)
        # A conversation waiting for a pull request is started again when that is over (`pr_watches`).
        ticks.register("canopy_sessions.pr_watches", _tick_pr_watches, 60)
        # An upload no send ever claimed (`manage.py sweep_orphaned_attachments` by hand).
        ticks.register("canopy_sessions.orphaned_attachments", _sweep_orphaned_attachments, 60 * 60)


def _tick_pr_watches() -> None:
    from .pr_watches import tick  # noqa: PLC0415 — models: the app registry is not ready at module load

    tick()


def _sweep_faults() -> None:
    from .faults import sweep  # noqa: PLC0415 — models: the app registry is not ready at module load

    sweep()


def _purge_expired_secrets() -> None:
    from .secrets import purge_expired

    purge_expired()


def _settle_handoffs() -> None:
    from .handoff import settle_overdue  # noqa: PLC0415 — models: the app registry is not ready at module load

    settle_overdue()


def _drain_leaving_runners() -> None:
    from .runner_leave import tick  # noqa: PLC0415 — models: the app registry is not ready at module load

    tick()


def _make_kept_transfers() -> None:
    from .transfer_requests import tick  # noqa: PLC0415 — models: the app registry is not ready at module load

    tick()


def _move_off_capped_laptops() -> None:
    from .cap_pause import tick  # noqa: PLC0415 — models: the app registry is not ready at module load

    tick()


def _forget_idle_sensitive_pages() -> None:
    from .page_state import forget_idle_sensitive_pages  # noqa: PLC0415 — models: the app registry is not ready at module load

    forget_idle_sensitive_pages()


def _sweep_private_attachments() -> None:
    from .private_attachments import sweep  # noqa: PLC0415 — models: the app registry is not ready at module load

    sweep()


def _sweep_orphaned_attachments() -> None:
    from .send import sweep_orphaned_attachments  # noqa: PLC0415 — models: the app registry is not ready at module load

    sweep_orphaned_attachments(older_than=dt.timedelta(hours=24))
