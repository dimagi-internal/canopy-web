from django.apps import AppConfig


class ConnectionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.connections"
    label = "connections"
    verbose_name = "Connections"

    def ready(self) -> None:
        # Moving an agent says which of its connections stop working
        # (apps/agents/move.py). The move is core and cannot import this app, so
        # the app registers itself, as `apps.mail` does.
        from apps.agents import move  # noqa: PLC0415 - registry; models must be loaded first

        from .agent_move import participant  # noqa: PLC0415 - same

        move.register(participant)

        # Revoking rows nobody will finish, and removed apps, on the off-request clock.
        from . import scheduler  # noqa: PLC0415 - same

        scheduler.register()

        # A project or app gone for good takes what was approved for it.
        from . import declarations, services  # noqa: PLC0415 - same

        declarations.on_share_target_removed(services.surface_removed)

        # Turning an agent's test key off disconnects the connections its login owns.
        from apps.agents.credentials import login_test_key  # noqa: PLC0415 - same

        login_test_key.on_disable(services.disconnect_owned_by)

        # An ended fleet charter takes its fleet's machines out of every connection that carried it.
        from apps.harness import fleet_charters  # noqa: PLC0415 - same

        from . import recipients  # noqa: PLC0415 - same

        fleet_charters.on_ended(recipients.charters_ended)
