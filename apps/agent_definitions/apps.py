from django.apps import AppConfig
from apps.common import ticks


class AgentDefinitionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.agent_definitions"

    def ready(self) -> None:
        # The approval kind lives with the feature (approvals' own `kinds/` package
        # registers only what it loads itself), so it registers from here.
        # So does the end of a draft's tests, which is what publishes it.

        from . import checks, publish_kind  # noqa: F401, PLC0415 — needs the app registry ready

        ticks.register("agent_definitions.addresses", _correct_addresses, 60 * 60)


def _correct_addresses() -> None:
    from . import services  # noqa: PLC0415 — needs the app registry ready

    services.correct_addresses()
