from django.apps import AppConfig


class WorkspacesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.workspaces"

    def ready(self) -> None:
        # A test person is never notified (test_people.py); the email kit asks through a registry.
        from apps.common import email  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        from . import test_people  # noqa: PLC0415 — ready(): models load only after the app registry

        email.register_suppressor(test_people.test_addresses)
