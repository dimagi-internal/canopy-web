from django.apps import AppConfig

from apps.common import db_stats, pg_datetime, ticks


class CommonConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.common"

    def ready(self) -> None:
        pg_datetime.install()
        # What Postgres says about our tables, hourly, for CloudWatch (apps/common/db_stats.py).
        ticks.register("db.stats", db_stats.log_stats, db_stats.EVERY_S)
        # Password sign-in's second factor (apps/common/mfa_enforcement.py): a password
        # signup counts as a password sign-in, and enrolling a factor proves it.
        from allauth.account.signals import user_signed_up  # noqa: PLC0415 — models load only once apps are ready
        from allauth.mfa.signals import authenticator_added  # noqa: PLC0415 — models load only once apps are ready

        from apps.common.mfa_enforcement import record_enrolment  # noqa: PLC0415 — imports allauth's models
        from apps.common.password_auth import on_signed_up  # noqa: PLC0415 — imports allauth's models

        user_signed_up.connect(on_signed_up, dispatch_uid="canopy-password-signup")
        authenticator_added.connect(record_enrolment, dispatch_uid="canopy-mfa-enrolment")
