import logging

from django.apps import AppConfig

from apps.common import ticks


class RecipesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.recipes"

    def ready(self) -> None:
        # Recipe runs past their `delete_after`, once an hour (`retention.sweep`).
        ticks.register("recipes.run_retention", _run_retention, 60 * 60)
        from apps.agent_runs import kinds  # noqa: PLC0415 — the registry of kinds another app governs

        from . import access  # noqa: PLC0415 — models: the app registry is not ready at module load
        from .models import RUN_KIND  # noqa: PLC0415 — as above

        # A recipe run's AgentRun is read and written by its recipe's access, on every run route.
        kinds.register(RUN_KIND, read_q=access.agent_run_read_q, may_write=access.agent_run_may_write)


def _run_retention() -> None:
    from .retention import sweep  # noqa: PLC0415 — models: the app registry is not ready at module load

    try:
        sweep()
    except Exception:  # noqa: BLE001 — a failed sweep must not stop the clock's other jobs
        logging.getLogger(__name__).exception("recipes: run retention sweep failed")
