import logging

from django.apps import AppConfig

from apps.common import ticks


class WorkspaceAppsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.workspace_apps"

    def ready(self) -> None:
        # Apps' own retention rules (a candidate's data past its keep date), twice a day.
        ticks.register("workspace_apps.retention", _retention, 12 * 60 * 60)
        ticks.register("workspace_apps.practice", _practice, 60 * 60)
        # The one sender of apps' emails, and its housekeeping.
        ticks.register("workspace_apps.email", _email, 30)
        ticks.register("workspace_apps.email_tidy", _email_tidy, 6 * 60 * 60)
        from apps.connections import declarations  # noqa: PLC0415 — the registry of what a screen is

        declarations.register_surface("app", _connection_surface)
        declarations.register_share_target("app", _connection_share_target)
        from apps.mail import reputation  # noqa: PLC0415 — the registry of who hears a sent email's events

        reputation.register_sender(_email_event)
        from django.db.models.signals import post_delete, pre_delete  # noqa: PLC0415 — beside what it hears

        from . import practice  # noqa: PLC0415 — models: the app registry is not ready at module load
        from .models import AppInstallation, AppPractice, AppRecord  # noqa: PLC0415 — models: as above

        post_delete.connect(_app_removed, sender=AppInstallation, dispatch_uid="workspace_apps.connection_shares")
        pre_delete.connect(_app_going, sender=AppInstallation, dispatch_uid="workspace_apps.app_email_app")
        pre_delete.connect(_record_going, sender=AppRecord, dispatch_uid="workspace_apps.app_email")
        pre_delete.connect(practice.clear, sender=AppPractice, dispatch_uid="workspace_apps.practice")
        from apps.workspaces import guests  # noqa: PLC0415 — the registry of what a guest may be in for

        from .access import describe_guest_apps, validate_guest_apps  # noqa: PLC0415 — models: registry not ready at load

        guests.register("apps", validate_guest_apps, describe_guest_apps)
        from apps.agents import app_entries  # noqa: PLC0415 — the registry of what an agent's app entry reaches

        from .agent_host import Host  # noqa: PLC0415 — models: registry not ready at load

        app_entries.register(Host())
        # Who may hold the key of an app's encrypted collections: vaults are framework, the app's roles are ours.
        from apps.agents.credentials import vault_members  # noqa: PLC0415 — models: registry not ready at load

        vault_members.on_app_members(_vault_members)
        # Jobs a person approves: the kind (approvals is framework and may not import a product app),
        # what an approved one opens, and the clock that keeps one running.
        from . import jobs_kind  # noqa: PLC0415 — needs the app registry ready

        jobs_kind.register_vaults()
        from apps.attention import alerts  # noqa: PLC0415 — models: registry not ready at load

        alerts.register("apps.workspace_apps.alerts_failing")
        alerts.register("apps.workspace_apps.alerts_job")
        ticks.register("workspace_apps.jobs", _jobs, 15)


def _connection_surface(request, ref):
    from .api import connection_surface  # noqa: PLC0415 — models: the app registry is not ready at module load

    return connection_surface(request, ref)


def _vault_members(vault):
    from .encrypted_records import people  # noqa: PLC0415 — models: the app registry is not ready at module load

    return people(vault)


def _app_removed(sender, instance, **kwargs):
    """Every way an app can go: a key can be installed again, and must not inherit what was approved.
    Its encrypted records are gone, so their keys go too."""
    if instance.vault_id:
        from apps.agents.models import Vault  # noqa: PLC0415 — models: registry not ready at load

        Vault.objects.filter(pk=instance.vault_id, kind=Vault.APP).delete()
    from apps.connections import declarations  # noqa: PLC0415 — the registry of what a screen is

    declarations.share_target_removed("app", f"{instance.workspace_id}/{instance.key}")


def _connection_share_target(ref):
    from .api import connection_share_target  # noqa: PLC0415 — models: the app registry is not ready at module load

    return connection_share_target(ref)


def _jobs() -> None:
    from .jobs import tick  # noqa: PLC0415 — models: the app registry is not ready at module load

    tick()


def _retention() -> None:
    from .bundles import sweep_unused_blobs  # noqa: PLC0415 — as above
    from .services import retention_sweep  # noqa: PLC0415 — models: the app registry is not ready at module load

    try:
        retention_sweep()
    except Exception:  # noqa: BLE001 — a failed sweep must not stop the clock's other jobs
        logging.getLogger(__name__).exception("workspace apps: retention sweep failed")
    try:
        sweep_unused_blobs()
    except Exception:  # noqa: BLE001 — likewise
        logging.getLogger(__name__).exception("workspace apps: bundle blob sweep failed")
    from .page_health import forget  # noqa: PLC0415 — as above

    try:
        forget()
    except Exception:  # noqa: BLE001 — likewise
        logging.getLogger(__name__).exception("workspace apps: page totals sweep failed")


def _practice() -> None:
    from .practice import sweep  # noqa: PLC0415 — models: the app registry is not ready at module load

    try:
        sweep()
    except Exception:  # noqa: BLE001 — a failed sweep must not stop the clock's other jobs
        logging.getLogger(__name__).exception("workspace apps: practice sweep failed")


def _record_going(sender, instance, **kwargs):
    """A record's emails go with it: what waits is never sent, and nothing keeps who they were to."""
    from .app_email import outbox  # noqa: PLC0415 — models: the app registry is not ready at module load

    outbox.forget(instance.emails.filter(erased_at__isnull=True))


def _app_going(sender, instance, **kwargs):
    from .app_email import control  # noqa: PLC0415 — models: the app registry is not ready at module load

    control.removed(instance)


def _email_event(event: dict) -> bool:
    from .app_email import sender  # noqa: PLC0415 — models: the app registry is not ready at module load

    return sender.event(event)


def _email() -> None:
    from .app_email import sender  # noqa: PLC0415 — models: the app registry is not ready at module load

    try:
        sender.tick()
    except Exception:  # noqa: BLE001 — a failed run must not stop the clock's other jobs
        logging.getLogger(__name__).exception("workspace apps: sending email failed")


def _email_tidy() -> None:
    from .app_email import notices, sender  # noqa: PLC0415 — as above

    for job in (sender.tidy, notices.summaries):
        try:
            job()
        except Exception:  # noqa: BLE001 — likewise
            logging.getLogger(__name__).exception("workspace apps: %s failed", job.__name__)
