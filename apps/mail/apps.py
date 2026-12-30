import uuid

from django.apps import AppConfig

from apps.common import ticks


class MailConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.mail"
    label = "mail"

    def ready(self):
        # Moving an agent carries its mail (apps/agents/move.py). The move is
        # framework tier and cannot import this app, so the app registers itself.
        from apps.agents import move

        from .agent_move import participant

        move.register(participant)

        # A learning run's mail draft is undone by deleting it when a session it came from is removed
        # (apps/brain/lineage.py); a sent message cannot be, and is flagged.
        from apps.brain import lineage  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        lineage.register_undo("mail.maildraft", _undo_draft)

        # Whether a thread holds mail that started no turn, before learning reads a session started by email.
        from apps.brain import participants  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        participants.register_hosted_counts(_message_counts)

        # Hosted mailboxes for agents, and domain sign-in, through the framework's seams
        # (apps/agents/mailbox.py, workspaces.login_gate.register_verified_domain_owner).
        from apps.agents import mailbox, team_context
        from apps.workspaces import login_gate

        from . import domains

        mailbox.register(domains.MailboxProvider())
        team_context.register_address(domains.team_address)

        # Every agent gets <slug>@<domain> where a domain says so: kept in sync as agents
        # are created and moved and workspaces re-parented (auto_addresses.py).
        from django.db.models.signals import post_save, pre_delete

        from apps.agents.models import Agent
        from apps.workspaces.models import Workspace

        from . import auto_addresses, storage, threads
        from .models import MailRoute

        post_save.connect(auto_addresses.on_agent_saved, sender=Agent,
                          dispatch_uid="mail.agent_addresses.agent")
        post_save.connect(auto_addresses.on_workspace_saved, sender=Workspace,
                          dispatch_uid="mail.agent_addresses.workspace")
        pre_delete.connect(threads.on_route_removed, sender=MailRoute, dispatch_uid="mail.route_removed")
        login_gate.register_verified_domain_owner(domains.verified_domain_owner)

        # A confined email turn's caller token reads and answers its own thread (caller_thread.py);
        # the bearer middleware is framework tier and cannot import this app.
        from apps.tokens import middleware as token_middleware  # noqa: PLC0415 — ready(): wiring

        from . import caller_thread  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        token_middleware.caller_token_own_thread = caller_thread.decide

        # Trash past its 30 days, and files picked for a message that was never sent.
        ticks.register("mail.purge_expired", storage.purge_expired, 24 * 60 * 60)


def _undo_draft(draft) -> bool:
    draft.delete()
    return True


def _message_counts(thread_ids) -> dict[str, int]:
    from .models import MailThread  # noqa: PLC0415 — models load after the app registry

    known = set()
    for value in thread_ids:
        try:
            known.add(uuid.UUID(value))
        except ValueError:
            continue
    return {str(pk): n for pk, n in MailThread.objects.filter(uuid__in=known).values_list("uuid", "message_count")}
