from django.apps import AppConfig


class HarnessConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.harness"
    verbose_name = "Agent execution harness"

    def ready(self) -> None:
        from . import departure  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        departure.register()
        from . import runner_sync, task_computers  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        runner_sync.register_section(task_computers.SECTION, task_computers.owed)
        # A readiness check's session closes itself once the check passed.
        from apps.canopy_sessions import close_policy  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import drills  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        close_policy.register(drills.WORK, drills.session_outcome)
        from apps.events import audit  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        audit.register_workspace_resolver("harness", _audit_workspace)
        from apps.events import after_record  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        after_record.register("harness.credential_notify", _notify_credential_problem)
        from apps.workspaces import role_cap  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        role_cap.register_turn_origin(_turn_origin_ref)
        # Importing is what CONNECTS the page-invalidation receiver. A signals
        # module nothing imports is dead code that looks alive — how
        # `apps/mcp/page_tools.py` shipped with ten passing tests and no
        # feature. `tests/test_item_invalidation` asserts against the connected
        # receiver, not the function, so this line cannot go silently.
        from . import signals  # noqa: F401
        # The harness's periodic jobs, on the off-request clock (apps/common/ticks.py):
        # the queue sweeps and scheduled unpauses (sweeps.py), and the schedule clock.
        from apps.common import ticks

        from . import fleets, retirement, schedule_clock, sweeps

        sweeps.register()
        fleets.register()
        # Whatever a retired runner still holds goes within minutes (`retirement.sweep`).
        retirement.register()
        ticks.register("harness.schedule_clock", schedule_clock.run, schedule_clock.interval_s, dedupe=False)
        # Act-as-you requests and permissions that ran out are written `expired` (and
        # recorded) within a minute, whether or not anyone reads them again.
        from . import act_as  # noqa: PLC0415 — AppConfig.ready() wiring, after the app registry is loaded

        ticks.register("harness.act_as_expire", act_as.expire_due, 60)
        # A machine's agent login ends once its key or its runner stops standing for the agent.
        from . import machine_logins  # noqa: PLC0415 — AppConfig.ready() wiring, after the app registry is loaded

        ticks.register("harness.machine_logins", machine_logins.revoke_stale, 60)


def _turn_origin_ref(turn_id, user):
    from .models import Turn  # noqa: PLC0415 — models load only after the app registry

    return (Turn.objects.filter(pk=turn_id, initiator_user=user)
            .values_list("origin_ref", flat=True).first())


def _audit_workspace(request, path_args):
    """The tenant of a setting changed on a runner (`{runner_id}`) — `events.audit`."""
    if "runner_id" not in path_args:
        return None
    from .models import Runner  # noqa: PLC0415 — models load only after the app registry

    runner = Runner.objects.filter(pk=path_args["runner_id"]).select_related("workspace").first()
    return runner.workspace if runner is not None and runner.workspace_id else None


def _notify_credential_problem(runner, item) -> None:
    """A box's first event of the day: a credential problem reaches the people who can fix it."""
    from . import credential_notify  # noqa: PLC0415 — models load only after the app registry

    credential_notify.notify(runner, item)
