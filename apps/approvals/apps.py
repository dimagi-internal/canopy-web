import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class ApprovalsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.approvals"

    def ready(self) -> None:
        from apps.common import ticks  # noqa: PLC0415 — ready(): the app registry is loaded

        from . import signals  # noqa: F401, PLC0415 — ready(): connects the receivers

        # Delivery happens on commit of the filing; this is the backstop for one that was lost (a
        # restart between the commit and the send), and the clock that expires what nobody decided.
        ticks.register("approvals.backstop", _backstop, 60)
        # An agent's credential change files its approval through this (agents sits below approvals).
        from apps.agents.credentials import credential_changes  # noqa: PLC0415 — ready(): models loaded

        from .api_credential_changes import file_approval  # noqa: PLC0415 — ready(): models loaded

        credential_changes.register_filer(file_approval)
        # As above, for a note between an agent's own chats (canopy_sessions sits below approvals).
        from apps.canopy_sessions import own_chat_notes  # noqa: PLC0415 — ready(): models loaded

        from .kinds import agent_own_chat_note  # noqa: PLC0415 — ready(): models loaded

        own_chat_notes.register_filer(agent_own_chat_note.file)
        # The settings log is read by tokens and admins: what a browser-only request says stays out of it.
        from apps.events import audit  # noqa: PLC0415 — ready(): models loaded

        from . import kept_out  # noqa: PLC0415 — ready(): models loaded

        audit.register_recordable("approvals.approvalrequest", kept_out.recordable_requests)
        audit.register_recordable("approvals.approvalevent", kept_out.recordable_events)


def _backstop() -> None:
    from . import act_as_news, delivery, services  # noqa: PLC0415 — models are not importable at module load
    from .kinds import fleet_new_key  # noqa: PLC0415 — as above

    try:
        fleet_new_key.file_due()
    except Exception:  # noqa: BLE001 — never costs the delivery and expiry below
        logger.exception("approvals: could not ask about fleets' new keys")
    delivery.deliver_missed()
    services.expire_due()
    act_as_news.tell_due()
