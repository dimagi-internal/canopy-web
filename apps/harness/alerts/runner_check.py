"""Alert source `runner_check`: something on a machine has been broken for a day.

A box says what is wrong with it as health checks on its page, and a check could stay red for
weeks with nobody told: Claude Code that stopped updating, a clone that will not pull, an agent's
GitHub token that expired. This is the one alert for ALL of them, so a new check needs no alert of
its own. It raises a check that has been failing for `runner_behind.threshold` (a day on a cloud
box, a week on a laptop, which sleeps), counted by `runner_checks`.

One alert per problem, not per check or per machine:

* everything wrong with one MACHINE is one alert (`runner_check:<runner>`), for whoever administers it;
* an agent's GitHub access (`github.<slug>`) is the same answer on every machine, so it is one alert
  for the AGENT (`runner_check:github:<agent>`), for its admins. Once open it stays open while any
  machine still says so: a fleet replaces its machines daily, and a new one starts its own count.

* a nearly full DISK is told after `DISK_FOR`, not a day: work stops when it fills, and a fleet
  machine is replaced within a day, by one whose disk is empty, so its count would never get there.
  The disk is the machine's, so a fleet's other trees' runners on it do not say it again.

Left out: what another source already raises (`_told_elsewhere`), and boxes that are not beating.

A machine for sensitive data also checks itself with made-up data after every Claude Code update
(`drills.check_after_update`). That one failing is told at once: it is the whole of what the
machine is for.

`action`: the box still runs turns. The fingerprint is WHICH checks fail, so a detail that carries a
time or a count is not news.
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta

from django.db.models import Max, Q

from apps.agents.models import Agent
from apps.attention.alerts import DISMISS, Action, Raise
from apps.attention.models import Alert, AlertEvent

from .. import drills, runner_behind, runner_checks
from ..models import HEARTBEAT_ONLINE_WINDOW, Runner
from ..routing import agents_routed_to
from ..runners import can_administer_runner
from . import runner_credential
from .runner_behind import LIVE, THRESHOLDS, age, threshold

KIND = "runner_check"
SEVERITY = "action"
HANDLER = "agent"
PERSON_WITHOUT_STEWARD = True
CONFIRM_WITHIN = timedelta(hours=2)
CLOSING_ACTION_IDS = ("open", "dismiss")

#: A box that has just restarted has not reported every check yet: what it last said still stands this long.
SEEN_WITHIN = timedelta(hours=2)
GITHUB = "github."
DISK = "disk"
#: A machine clears old files by itself every half hour while its disk is this full. Still full
#: after two of those, clearing is not enough.
DISK_FOR = timedelta(hours=1)

#: What a check is called to a person, by its name or the part before its first dot.
WORDS = {
    "disk": "disk space", "claude.version": "Claude Code updates", "claude_cli": "Claude Code",
    "claude": "Claude", "shared_env": "tool updates", "update": "Canopy updates",
    "acp_adapter": "agent adapter updates",
    "updater_clone": "Canopy updates", "code_clone": "Canopy updates", "plugins": "agent plugins",
    "clones": "agents' code", "clone": "an agent's code", "prepare": "an agent's setup", "env": "an agent's settings",
    "zk": "an agent's locked settings", "secrets": "agents' secrets", "bootstrap": "machine setup",
    "box": "machine setup", "packages": "machine setup", "turn_users": "keeping agents apart",
    "egress": "the network lock", "claim": "taking new work", "github": "GitHub",
}


def _due_after(runner, f: runner_checks.Failing) -> timedelta:
    return min(DISK_FOR, threshold(runner)) if f.name == DISK and runner.kind == Runner.CLOUD else threshold(runner)


def words_for(name: str) -> str:
    return WORDS.get(name) or WORDS.get(name.partition(".")[0]) or name


def _told_elsewhere(runner, f: runner_checks.Failing) -> bool:
    if f.name == DISK and runner.fleet_tree_id is not None:
        return True                                             # the fleet's own runner on that machine
    if f.name == "refresh":
        return True                                             # runner_refresh
    if f.name == "canopy.cli":
        return bool(runner_behind.canopy_behind(runner))        # runner_behind
    if f.name == "update":
        return runner_behind.code_behind(runner)                # runner_code
    if f.name.startswith(runner_credential.PROBE_PREFIX):
        check = {"status": "fail", "detail": f.detail}
        return runner_credential.is_signed_out(check) or runner_credential.is_out_of_credit(check)
    return False


def _joined(words: list[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _machine(runner, failing: list, failed_drills: list, now) -> Raise:
    lines = [f"{f.name}, since {f.since:%d %b %H:%M} UTC: {f.detail or 'it gave no reason'}" for f in failing]
    lines += [f"Check of {d.agent.display_name} with made-up data, {d.finished_at:%d %b %H:%M} UTC: {d.summary}"
              for d in failed_drills]
    if failed_drills:
        who = _joined([d.agent.display_name for d in failed_drills])
        title = f"{who} may not be able to answer on {runner.name}"
        body = ("Canopy tested it with made-up data after an update, and it did not answer correctly. "
                "It tries again by itself. If this stays, ask your agent to look into it.")
    else:
        what = _joined(list(dict.fromkeys(words_for(f.name) for f in failing)))
        title = f"{runner.name}: a problem with {what} for {age(now - min(f.since for f in failing))}"
        body = ("It clears old files by itself, but it is still nearly full. When it is full, its work starts to fail. "
                "Ask your agent to find out what fills it.") if {f.name for f in failing} == {DISK} else (
                "It still takes work, but this has not fixed itself. Press Refresh on its page. If the problem "
                "is still there after that, ask your agent to look into it.")
    slugs = agents_routed_to(runner).values_list("slug", flat=True)
    return Raise(
        subject_key=f"{KIND}:{runner.pk}", workspace=runner.workspace_id, title=title,
        url=runner_credential.runner_path(runner),
        scopes=(f"runner:{runner.pk}", f"workspace:{runner.workspace_id}", *[f"agent:{s}" for s in slugs]),
        body=body, details="\n".join(lines),
        fingerprint="|".join([*[f.name for f in failing], *[f"drill:{d.agent.slug}" for d in failed_drills]]),
    )


def _github_path(agent) -> str:
    return f"/w/{agent.workspace_id}/agents/{agent.slug}/settings#cred-github"


def _agent_github(agent, f: runner_checks.Failing, now) -> Raise:
    return Raise(
        subject_key=f"{KIND}:github:{agent.pk}", workspace=agent.workspace_id,
        title=f"{agent.display_name} has not been able to use GitHub for {age(now - f.since)}",
        url=_github_path(agent), scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"),
        body="It cannot save its work there until someone gives it a new GitHub token, on its settings page.",
        details=f"{f.detail or 'The check gave no reason'}. Failing since at least {f.since:%d %b %H:%M} UTC.",
        fingerprint="github",
    )


def _told_since() -> dict[str, datetime]:
    """Agent pk -> when its GitHub alert, still open or dismissed, was last raised."""
    prefix = f"{KIND}:github:"
    return {a.subject_key.removeprefix(prefix): a.opened_at for a in
            Alert.objects.filter(kind=KIND, subject_key__startswith=prefix, status__in=[Alert.OPEN, Alert.DISMISSED])
            .annotate(opened_at=Max("events__at", filter=Q(
                events__kind__in=[AlertEvent.RAISED, AlertEvent.REOPENED])))}


def _continued(agent, f: runner_checks.Failing, told: dict[str, datetime]) -> runner_checks.Failing:
    """`f`, counted from before its alert was raised: the machine that says so now may be newer."""
    opened = told.get(str(agent.pk))
    return replace(f, since=min(f.since, opened - THRESHOLDS[Runner.CLOUD])) if opened else f


def reconcile(now) -> list[Raise]:
    rows = (Runner.objects.exclude(status=Runner.RETIRED)
            .filter(workspace_id__isnull=False, last_heartbeat_at__gte=now - HEARTBEAT_ONLINE_WINDOW))
    out: list[Raise] = []
    github: dict[str, runner_checks.Failing] = {}
    due: set[str] = set()                                       # agents failing long enough on one machine to tell
    for runner in rows:
        if runner.live_status not in LIVE:
            continue
        failing = [f for f in runner_checks.lasting(runner, now, timedelta(0), seen_within=SEEN_WITHIN)
                   if not _told_elsewhere(runner, f)]
        mine = []
        for f in failing:
            lasted = now - f.since >= _due_after(runner, f)
            if not f.name.startswith(GITHUB):
                if lasted:
                    mine.append(f)
                continue
            slug = f.name[len(GITHUB):]
            if lasted:
                due.add(slug)
            if slug not in github or f.since < github[slug].since:
                github[slug] = f
        failed = drills.failed_after_update(runner)
        if mine or failed:
            out.append(_machine(runner, mine, failed, now))
    told = _told_since() if github else {}
    for agent in Agent.objects.filter(slug__in=github, workspace_id__isnull=False).order_by("slug"):
        if agent.slug in due or str(agent.pk) in told:
            out.append(_agent_github(agent, _continued(agent, github[agent.slug], told), now))
    return out


def _subject(alert):
    """The Runner or the Agent an alert is about, or None."""
    prefix, _, rest = alert.subject_key.partition(":")
    if prefix != KIND:
        return None
    if rest.startswith("github:"):
        pk = rest.partition(":")[2]
        return Agent.objects.filter(pk=pk).select_related("owner").first() if pk.isdecimal() else None
    try:
        return Runner.objects.filter(pk=uuid.UUID(rest)).select_related("owner").first()
    except ValueError:
        return None


def default_person(alert):
    subject = _subject(alert)
    return subject.owner if subject is not None else None


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    subject = _subject(alert)
    if isinstance(subject, Agent):
        if subject.is_admin(user):
            return [Action("open", "Open its settings", True, href=_github_path(subject)), DISMISS]
    elif subject is not None and can_administer_runner(user, subject):
        return [Action("open", "Open this computer", True, href=runner_credential.runner_path(subject)), DISMISS]
    return []


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"runner_check has no handler for {action_id!r}")
