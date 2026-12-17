""""Who can see this" — one line that says who a session is visible to.

Computed from the SAME pieces as the session ACL (`access.visible_session_q`):
each piece below is one leg, read for ONE session instead of for one person, and
the tenant gate is applied to every piece. `tests/test_session_audience.py`
holds the two to each other: for every session shape and every person, being
in `readers(session)` is exactly `access.can_read`. If a leg changes in
`access.py`, that test fails until the piece here changes with it.

The line is for people, so it names what they would recognise — the email
thread, the Slack channel, the machine, the agent — and says
"you" when the viewer is the one it is about. docs/architecture/access-sessions-and-people.md
§ Who can see a session.
"""
from __future__ import annotations

from django.utils import timezone

from apps.agents.models import AgentAdmin
from apps.harness import sensitivity
from apps.harness.models import Runner, RunnerAdmin
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership

from . import lineage
from .models import CoachingOptIn, CoachingRole, RunnerBinding, Session, SessionReviewAsk

#: Where an email-born session keeps its thread (`harness.session_sync.EMAIL_THREAD_KEY`).
EMAIL_THREAD_KEY = "email_thread_key"
#: Where a Slack-born session keeps its thread (`apps.slack.services.SLACK_THREAD_KEY`).
_SLACK_THREAD_KEY = "slack_thread"
#: The cached channel name (`apps.slack.location.LOCATION_KEY`).
_SLACK_LOCATION_KEY = "slack_location"


def _discovered(session) -> bool:
    return session.origin == Session.ORIGIN_RUNNER and session.created_by_id is None


def _binding(session):
    try:
        return session.runner_binding
    except RunnerBinding.DoesNotExist:
        return None


def _box_owners(session) -> set[int]:
    """Leg 3: the owner of the box a discovered session runs on (or, once it fell
    off the report, every owner of a box with the binding's host)."""
    if not _discovered(session):
        return set()
    b = _binding(session)
    if b is None:
        return set()
    if b.runner_id is not None:
        return {b.runner.owner_id} if b.runner.owner_id else set()
    if not b.host:
        return set()
    return set(Runner.objects.filter(host=b.host, owner__isnull=False).values_list("owner_id", flat=True))


def _agent_admins(session) -> set[int]:
    """Legs 4 and 4b: the admins of the agent whose runner-origin session, or whose
    conversation with a contact, this is (read-only on a contact's)."""
    if not session.agent_id or (session.origin != Session.ORIGIN_RUNNER and not session.contact_id):
        return set()
    agent = session.agent
    ids = set(AgentAdmin.objects.filter(agent=agent).values_list("user_id", flat=True))
    if agent.owner_id:
        ids.add(agent.owner_id)
    return ids | wsvc.owner_user_ids(agent.workspace_id)


def _own_login(session) -> set[int]:
    """Leg 4's other half: the agent's own login, on its own work."""
    if _discovered(session) and session.agent_id and session.agent.user_id:
        return {session.agent.user_id}
    return set()


def _grantor(session):
    """The person whose session this is, for coaching: its creator, or the owner of the box a
    discovered session (not an agent's) runs on. None for a contact's, a deleted one's, a sensitive
    one, one someone in it took out of learning, one outside what the person's learning consent allows
    coaching (its workspaces and standing rules, `brain.eligibility.coaching_allows`), and a person who has not opted in to coaching (`access._coach_q`)."""
    from apps.brain.eligibility import coaching_allows  # noqa: PLC0415 — brain imports this module's neighbours
    from apps.brain.models import LearningConsent  # noqa: PLC0415 — brain imports this module's neighbours

    from . import access  # noqa: PLC0415 — access imports this module's neighbours at load

    if session.contact_id or session.content_deleted_at or sensitivity.is_sensitive(session):
        return None
    person = session.created_by_id
    if person is None and _discovered(session) and not session.agent_id:
        b = _binding(session)
        person = b.runner.owner_id if (b is not None and b.runner_id) else None
    if person is None or not CoachingOptIn.objects.filter(user_id=person, revoked_at__isnull=True).exists():
        return None
    if access.is_removed_from_learning(session):
        return None
    consent = LearningConsent.objects.filter(user_id=person, revoked_at__isnull=True).first()
    if not coaching_allows(consent, session.workspace_id):
        return None
    return person


def _coaches(session) -> dict[int, str]:
    """Leg 5: the coaches of the session's person: the login of every agent holding a live `CoachingRole`
    that covers this session's workspace (that workspace or one above it), when the person opted in.
    {user id: name}. A coach reads only inside a running turn; it is named here as the ACL's widest case."""
    person = _grantor(session)
    if person is None:
        return {}
    covering = wsvc.with_ancestors({session.workspace_id})
    out: dict[int, str] = {}
    roles = (CoachingRole.objects.filter(revoked_at__isnull=True, workspace_id__in=covering)
             .select_related("agent"))
    for r in roles:
        scope = {r.workspace_id} | wsvc.descendant_slugs({r.workspace_id})
        if not WorkspaceMembership.objects.filter(user_id=person, workspace_id__in=scope).exists():
            continue                      # the rule reads only people in a workspace the coach covers
        if r.agent.user_id:
            out[r.agent.user_id] = r.agent.display_name
    return out


def _asked_reviewers(session) -> dict[int, str]:
    """Agents the session's person asked to review this one session: {agent id: name}. Not a
    leg (their turn reads as the person, `access.turn_reach`), so `readers` leaves them out;
    the line says it anyway, since it is who else will see the words."""
    if session.contact_id or sensitivity.is_sensitive(session):
        return {}
    person = session.created_by_id
    if person is None and _discovered(session) and not session.agent_id:
        b = _binding(session)
        person = b.runner.owner_id if (b is not None and b.runner_id) else None
    if person is None:
        return {}
    asks = (SessionReviewAsk.objects
            .filter(session=session, user_id=person, revoked_at__isnull=True, expires_at__gt=timezone.now(),
                    review_session__isnull=False)
            .select_related("agent"))
    return {a.agent_id: a.agent.display_name for a in asks}


def _learning_readers(session) -> set[int]:
    """Leg 8: when the session's person is in learning mode (`_grantor`), the owners and admins of its workspace
    (here or above, `perms.LEARNING_READ`) and the admins of the agent it was with. Never an agent's login."""
    from apps.agents.models import Agent  # noqa: PLC0415 — as `_grantor`'s lazy imports
    from apps.workspaces import permissions as perms  # noqa: PLC0415 — as `_grantor`'s lazy imports

    if _grantor(session) is None:
        return set()
    ids = perms.user_ids_with(session.workspace_id, perms.LEARNING_READ)
    if session.agent_id:
        agent = session.agent
        ids |= set(AgentAdmin.objects.filter(agent=agent).values_list("user_id", flat=True))
        ids |= {agent.owner_id} if agent.owner_id else set()
        ids |= perms.user_ids_with(agent.workspace_id, perms.OWN)
    return ids - set(Agent.objects.exclude(user_id=None).values_list("user_id", flat=True))


def _runner_admins(session) -> set[int]:
    """Leg 6: admins of the box a discovered session is bound to."""
    b = _binding(session) if _discovered(session) else None
    if b is None or b.runner_id is None:
        return set()
    return set(RunnerAdmin.objects.filter(runner_id=b.runner_id).values_list("user_id", flat=True))


def _project_readers(session) -> set[int]:
    """Leg 7, the brain's: the people who read this session because it is tied to a project they may read
    (`brain.readers.project_reader_ids`; empty while the brain's rollout gate is off)."""
    from apps.brain import readers  # noqa: PLC0415 — brain imports this module's neighbours

    return readers.project_reader_ids(session)


def pieces(session) -> dict:
    """Every leg's people for this session, each already inside the tenant. Read once per
    session inside `access.read_once` (a detail read asks it from several places); each
    caller gets its own copy."""
    from . import access  # noqa: PLC0415 — access imports this module's neighbours at load

    kept = access.once(("audience", session.pk), lambda: _pieces(session))
    return {k: (v.copy() if isinstance(v, (set, dict)) else v) for k, v in kept.items()}


def _pieces(session) -> dict:
    members = wsvc.member_user_ids(session.workspace_id)
    within = lambda ids: set(ids) & members  # noqa: E731
    coaches = _coaches(session)
    asked = _asked_reviewers(session)
    return {
        "creator": within({session.created_by_id} if session.created_by_id else set()),
        "participants": within(session.participants.values_list("user_id", flat=True)),
        "box_owner": within(_box_owners(session)),
        "agent_admins": within(_agent_admins(session)),
        "own_login": within(_own_login(session)),
        "coaches": {uid: name for uid, name in coaches.items() if uid in members},
        "asked_reviewers": asked,
        "runner_admins": within(_runner_admins(session)),
        "project_readers": within(_project_readers(session)),
        "learning_readers": within(_learning_readers(session)),
    }


def readers(session) -> set[int]:
    """Everyone who may read `session` — the union of the pieces. A contact's own
    session (the panel) has no member readers beyond these."""
    p = pieces(session)
    out = p["creator"] | p["participants"] | p["box_owner"] | p["agent_admins"] | p["own_login"]
    out |= set(p["coaches"]) | p["runner_admins"] | p["project_readers"] | p["learning_readers"]
    return out


def _name(user) -> str:
    return (user.get_full_name() or user.email or user.username) if user is not None else "someone"


def _added(n: int, you: bool) -> str:
    if n <= 0:
        return ""
    who = "you" if you else "they"
    return f" and {n} {'person' if n == 1 else 'people'} {who} added"


def summary(session, viewer) -> dict:
    """`{label, extras, count}` for `viewer`: one line naming who sees it, extra
    lines for who else may (a coach, a runner's admins), and how many people in all."""
    p = pieces(session)
    total = len(readers(session))
    vid = getattr(viewer, "pk", None)
    meta = session.metadata or {}
    others = set(p["participants"])
    extras: list[str] = []

    if session.contact_id:
        agent = session.agent.display_name if session.agent_id else ""
        label = (f"The visitor who started it, and {agent}'s admins (read-only)" if agent
                 else "The visitor who started it")
    elif meta.get(EMAIL_THREAD_KEY) or meta.get("source") == "email":
        label = f"Everyone on this email thread ({len(p['participants'])})"
    elif meta.get(_SLACK_THREAD_KEY):
        loc = meta.get(_SLACK_LOCATION_KEY) or {}
        channel = loc.get("channel_name") if isinstance(loc, dict) else None
        label = f"Members of #{channel}" if channel else "The people in this Slack conversation"
    elif _discovered(session) and not session.agent_id:
        owners = p["box_owner"]
        if vid in owners:
            label = "Only you" + _added(len(others - owners), True)
        else:
            owner = Runner.objects.filter(owner_id__in=owners).select_related("owner").first()
            label = f"{_name(owner.owner if owner else None)}'s machine" + _added(len(others - owners), False)
    elif session.origin == Session.ORIGIN_RUNNER and session.agent_id and session.created_by_id is None:
        agent = session.agent.display_name
        label = f"{agent}'s admins (the agent's own work)"
        if others:
            label += _added(len(others), False).replace(" they added", " added")
    elif session.parent_session_id and lineage.inherits_people(session.relation):
        label = f"You and the people of the conversation it came from ({total})" if vid in readers(session) \
            else f"The people of the conversation it came from ({total})"
    else:
        creator = session.created_by
        added = len(others - {session.created_by_id})
        label = ("Only you" + _added(added, True)) if vid == session.created_by_id \
            else (_name(creator) + _added(added, False))

    if p["coaches"]:
        extras.append(", ".join(sorted(set(p["coaches"].values()))) + " may review (coaching)")
    for name in sorted(set(p["asked_reviewers"].values())):
        extras.append(f"{name} may review this one session (asked from its page)")
    if p["learning_readers"] - p["creator"] - p["box_owner"]:
        extras.append("Its workspace's owners and admins, and the agent's admins, may read it (learning mode)")
    if p["runner_admins"] - p["box_owner"]:
        extras.append("This machine's admins can read it, to move it")
    if p["project_readers"] - set(p["participants"]) - p["creator"]:
        extras.append("People who can read its project may read it (read-only, secrets scrubbed)")
    return {"label": label, "extras": extras, "count": total}
