from django.apps import AppConfig


class WorkspacesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.workspaces"

    def ready(self) -> None:
        # A test person is never notified (testpeople.py); the email kit asks through a registry.
        from apps.common import email  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import testpeople  # noqa: PLC0415 — ready(): models load only after the app registry

        email.register_suppressor(testpeople.test_addresses)
