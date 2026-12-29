"""Alert source `google_sign_in_missing`: an agent's work goes to a computer that lacks its Google sign-in.

The computer says so itself (`google_sign_in`), and saving the route warned of it once. That warning is gone with the
page, and what the agent does with Google keeps failing there, so its people have it here until a sign-in arrives, the
route goes, or somebody dismisses it. One alert per agent, naming the computers. Only computers that are on: what an
absent one lacks fails nothing today.
"""
from __future__ import annotations

from datetime import timedelta

from apps.attention.alerts import DISMISS, Action, Raise
from apps.harness.models import Runner
from apps.harness.routing import load_assignment_rows

from . import google_sign_in
from .models import Agent, AgentBootstrapReport

KIND = "google_sign_in_missing"
SEVERITY = "setup"
HANDLER = "people"  # only a person can sign in with Google
CONFIRM_WITHIN: timedelta | None = None
CLOSING_ACTION_IDS = ("connect", DISMISS.id)


def _connect_path(agent) -> str:
    return f"/w/{agent.workspace_id}/agents/{agent.slug}/settings#cred-mailbox"


def _routed() -> dict:
    """{agent: the computers that are on and take its work}, by its own order, its rules or its workspace's order."""
    ids = set(AgentBootstrapReport.objects.values_list("agent_id", flat=True))
    ids |= set(Agent.objects.exclude(email="", google_account="").values_list("pk", flat=True))
    defaults, rules = load_assignment_rows(ids)
    out: dict = {pk: {r.pk: r for _rank, r in rows} for pk, rows in defaults.items()}
    for (pk, _source, _actor), rows in rules.items():
        out.setdefault(pk, {}).update({row.runner_id: row.runner for row in rows})
    agents = Agent.objects.select_related("owner", "workspace").in_bulk(out)
    return {agents[pk]: [r for r in runners.values() if r.live_status == Runner.ONLINE]
            for pk, runners in out.items() if pk in agents}


def reconcile(now) -> list[Raise]:
    routed = _routed()
    lacking = google_sign_in.lacking(routed)
    out: list[Raise] = []
    for agent, runners in sorted(routed.items(), key=lambda kv: kv[0].slug):
        names = sorted(r.name for r in runners if (agent.pk, r.pk) in lacking)
        if not names:
            continue
        out.append(Raise(
            subject_key=f"agent:{agent.slug}:google-sign-in",
            workspace=agent.workspace_id,
            title=f"{agent.display_name} cannot use Google on {len(names)} of its computers",
            body=(f"Its work goes to {', '.join(names)}, where it is not signed in to Google, so mail, documents and "
                  "calendar requests fail there. Sign it in with Google in its Settings, and it reaches every computer."),
            url=_connect_path(agent),
            scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"),
            fingerprint=",".join(names),
        ))
    return out


def _agent_of(alert):
    slug = alert.subject_key.removeprefix("agent:").removesuffix(":google-sign-in")
    return Agent.objects.filter(slug=slug, workspace_id=alert.workspace_id).first()


def default_person(alert):
    agent = _agent_of(alert)
    return agent.owner if agent is not None else None


def actions(alert, user) -> list[Action]:
    agent = _agent_of(alert) if getattr(user, "is_authenticated", False) else None
    if agent is None or not agent.is_admin(user):
        return []
    return [Action("connect", "Sign it in with Google", True, href=_connect_path(agent)), DISMISS]


def perform(alert, user, action_id) -> None:
    # `connect` is a link and `dismiss` is the framework's: nothing runs here.
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
