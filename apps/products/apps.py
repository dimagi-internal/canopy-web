from django.apps import AppConfig


class ProductsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.products"

    def ready(self) -> None:
        from . import own_errors, scheduler  # noqa: PLC0415 — its models load only once the registry is ready

        scheduler.register()
        own_errors.install()
