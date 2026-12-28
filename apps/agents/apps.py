from django.apps import AppConfig


class AgentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.agents"

    def ready(self) -> None:
        from . import departure  # noqa: PLC0415 — ready(): the registry loads after the app registry

        departure.register()
        from apps.events import audit  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        audit.register_workspace_resolver("agents", _audit_workspace)
        from apps.events import activity  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        activity.register_agent_account(_is_agent_account)
        from apps.events import services as events  # noqa: PLC0415 — ready(): wiring after the app registry is loaded

        events.keep("agents.aws", "who was given AWS keys, for which role and when (apps/agents/api_aws.py)")

        # Vault-key holders are told an approved device or new admin waits for a
        # zero-knowledge agent's key; the canopy-pat rotation and stale-proposal
        # expiry run on the same off-request clock.
        from django.db.models.signals import post_save  # noqa: PLC0415 — ready(): kept beside the connect it serves

        from apps.common import ticks
        from apps.workspaces.models import Workspace  # noqa: PLC0415 — ready(): models load only after the app registry

        from . import signals  # noqa: F401,PLC0415 — ready(): connects the task-collection page invalidation
        from . import testpeople  # noqa: PLC0415 — ready(): models load only after the app registry
        from .credentials import agent_mints, pat_rotation
        from .models import Agent  # noqa: PLC0415 — ready(): models load only after the app registry

        # Every agent has its own vault from the moment it exists, linked to the
        # agent (credentials.vault_members) — made here so no read path writes.
        post_save.connect(_make_vault, sender=Agent, dispatch_uid="agents.make_vault")

        # A project is never shared across organisations: moving a workspace under
        # another parent ends the shares that would now straddle two trees.
        post_save.connect(_prune_shares, sender=Workspace, dispatch_uid="agents.prune_shares")

        # Moving a workspace in the tree changes which roles its lines may hold.
        post_save.connect(_carry_role_lines, sender=Workspace, dispatch_uid="agents.carry_role_lines")

        # A new root workspace starts with the built-in roles (read only, read and write, editor).
        post_save.connect(_seed_roles, sender=Workspace, dispatch_uid="agents.seed_roles")

        from apps.workspaces import teams  # noqa: PLC0415 — ready(): kept beside the hook it registers

        teams.on_made(_open_team_agents)

        ticks.register("agents.zk_notify", _zk_notify, 60)

        # A test person lapses unless renewed (apps/agents/testpeople.py).
        ticks.register("agents.test_people_expiry", testpeople.sweep_expired, 60 * 60)
        # A value made for an agent and not stored in time is undone (credentials/agent_mints.py).
        ticks.register("agents.vault_mint_expiry", agent_mints.sweep_expired, 60)
        ticks.register("agents.pat_rotation", _pat_rotation, pat_rotation.interval_s, dedupe=False)
        ticks.register("agents.skill_catalog", _skill_catalog, 5 * 60)
        # A card nobody answered goes back to its agent (services/stale_waits.py).
        ticks.register("agents.stale_waits", _stale_waits, 60 * 60)
        # Each auto recurring task's instance for the period that has begun (idempotent per period,
        # so a tick that runs twice, or late, makes each one once).
        ticks.register("agents.recurrence", _recurrence, 10 * 60)
        # Rotation campaigns: items re-read (who is ready now), deadlines turned immediate,
        # post-rotation steps retried (credentials/rotation_campaigns.py).
        from .credentials import rotation_campaigns  # noqa: PLC0415 — ready(): kept beside the job it registers

        ticks.register("agents.rotation_campaigns", _rotation_campaigns, rotation_campaigns.interval_s)


def _is_agent_account(user) -> bool:
    """Whether an account is an agent's, for counting people (`events.activity`): its canopy login
    (`Agent.user`), or the account at its own address when nobody linked the two — never its owner's.
    `Agent.email` is free text, so this decides a count and never access."""
    from django.db.models import Q  # noqa: PLC0415 — a hook: imported once the app is ready

    from .models import Agent  # noqa: PLC0415 — models load only after the app registry

    theirs = Q(user_id=user.pk)
    if user.email:
        theirs |= Q(email__iexact=user.email) & (Q(owner=None) | ~Q(owner_id=user.pk))
    return Agent.objects.filter(theirs).exists()


def _make_vault(sender, instance, created, raw=False, **kwargs) -> None:
    if created and not raw:
        from .credentials import vault_members  # noqa: PLC0415 — a signal handler: imported once the app is ready

        vault_members.vault_for_agent(instance)


def _open_team_agents(team, by) -> None:
    from . import member_access  # noqa: PLC0415 — a hook: imported once the app is ready

    member_access.open_to_team(team, by)


def _seed_roles(sender, instance, created, raw=False, **kwargs) -> None:
    if created and not raw and not instance.parent_id:
        from . import rolecatalog  # noqa: PLC0415 — a signal handler: imported once the app is ready

        rolecatalog.ensure_seeded(instance.pk)


def _carry_role_lines(sender, instance, created, raw=False, **kwargs) -> None:
    if not created and not raw:
        from . import roleadmin  # noqa: PLC0415 — a signal handler: imported once the app is ready

        roleadmin.carry_lines_after_move(instance)


def _prune_shares(sender, instance, created, raw=False, **kwargs) -> None:
    if not created and not raw:
        from . import services  # noqa: PLC0415 — a signal handler: imported once the app is ready

        services.prune_cross_tree_shares(instance)


def _rotation_campaigns() -> None:
    from .credentials import rotation_campaigns  # noqa: PLC0415 — a tick: imported once the app is ready

    rotation_campaigns.tick()


def _zk_notify() -> None:
    from .credentials import zk_notify

    zk_notify.maybe_sweep()


def _pat_rotation() -> None:
    """`pat_rotation.tick_if_due` (its own cache lock), then stale-proposal expiry
    — guarded on its own: a failed rotation must not keep stale proposals open."""
    import logging

    from . import proposals
    from .credentials import pat_rotation

    try:
        pat_rotation.tick_if_due(pat_rotation.interval_s())
    finally:
        try:
            proposals.expire_stale()
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("proposed-project expiry failed")


def _audit_workspace(request, path_args):
    """The tenant of a setting changed at `/api/agents/{slug}…` (`events.audit`)."""
    if not (request.path.startswith("/api/agents/") and "slug" in path_args):
        return None
    from .models import Agent  # noqa: PLC0415 — models load only after the app registry

    qs = Agent.objects.filter(slug=path_args["slug"])
    pinned = getattr(request, "workspace_slug", None)
    if pinned:
        qs = qs.filter(workspace__slug=pinned)
    agent = qs.select_related("workspace").first()
    return agent.workspace if agent is not None else None


def _skill_catalog() -> None:
    from . import skill_catalog  # noqa: PLC0415 — a tick job: imported when it runs, once the app registry is ready

    skill_catalog.refresh_all()


def _stale_waits() -> None:
    from .services import stale_waits  # noqa: PLC0415 — a tick job: imported when it runs, once the app registry is ready

    stale_waits.return_unanswered()


def _recurrence() -> None:
    from .services import recurrence  # noqa: PLC0415 — a tick job: imported when it runs, once the app registry is ready

    recurrence.spawn_due()
