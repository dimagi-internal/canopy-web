from django.apps import AppConfig


class ProductsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.products"

    def ready(self) -> None:
        from apps.harness import investigation_subjects  # noqa: PLC0415 — models load only once the registry is ready
        from apps.harness.models import FailureInvestigation  # noqa: PLC0415 — as above

        from . import own_errors, problem_work, scheduler  # noqa: PLC0415 — as above

        investigation_subjects.register(FailureInvestigation.PRODUCT_PREFIX, problem_work)
        scheduler.register()
        own_errors.install()
