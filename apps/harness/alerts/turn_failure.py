"""Alert source `turn_failure`: an unexpected turn failure, from the moment it is
recorded until it is fixed.

One lifecycle. A failure becomes a `FailureInvestigation`
(the memory: fingerprint, occurrences, fix commit, evidence) and, at once, this
alert (its face) — `auto_debug.on_turn_failed` raises it with `raise_now` before
the debug turn it starts, and the tick's `reconcile` below agrees. WHO HAS IT is
the alert's handler (`Alert.handler_agent` / `handler_user`):

- `open`, `held`, `debugger_failed`, `pending_deploy` — the DEBUGGER AGENT's.
  Visible on canopy-web, silent: nobody is notified while an agent works it, and
  a clean fix closes it without anyone hearing of it.
- `escalated` — a PERSON's (`inv.handler`, the one-line `inv.ask`): the debugger
  handed it off, or it came back on a runner that runs the fix. The hand-off is
  the one notification.
- `resolved` — no alert; the open one closes with the cause, PR and deploy state
  on its `resolved` event (`auto_debug.resolve`).

An alert has an assignee, so the agent-owned stages are alerts too: the debugger
holds it, and handing it off assigns a person rather than resolving it (resolving
would clear the alert and re-arm the next escalation).

The alert's workspace is where the debugger records the investigation, which may
not be the failing agent's own workspace, except while the failing runner's owner
has it: then it is that runner's workspace (`auto_debug.handling_workspace`).
Otherwise the alert lives in the investigation's workspace on purpose, not in
the subject's: `auto_debug.can_handle`, the gate on everyone else's actions, is asked about that same
workspace, so an agent-workspace member who is not a log reader there would
see an alert with nothing to do on it. The agent and runners are still named
in its scopes, so their pages show it to those who can act.

The fingerprint is the investigation's status and who has it. A repeat of the
same failure (`auto_debug._add_occurrence` bumps `occurrences`, refreshes the
sample note) is not a new fact: a dismissed alert stays dismissed through
repeats, and reopens when the status or the handler changes.

`mark_resolved` is `auto_debug.resolve`, by a person; it refuses (`ValueError`,
a 409 from the API) once the investigation is already resolved, so a stale
alert cannot clobber a newer resolution.

Offered only to people who may read and resolve investigations there
(`auto_debug.can_handle`: log readers and the debugger's admins), because the
note is turn content, and to the person it was handed to, whose alert carries the
ask and not the note. There is no single-failure page, so "open" goes to the
agent's Turns tab (or the workspace activity log) where the failed turns are.

Its title and body are for a person (`title_for`, `body_for`): who could not do it, and that an
agent has it, or what they are asked to do in the debugger's words. The error is `details`, and
only while an agent has it: the person it is handed to reads it on the investigation.

The first line of `details` (`summary_for`) names the agents and runners and the first sentence of
the sample note, never an investigation id or fingerprint. An abort on the agent's own credentials
(`turn_abort.abort_note`, "… failed on the agent's credentials: <error>") is said
as what it is — whose login, for which service, and the error — not as a raw
`mcp__plugin_…` tool id (investigation 38: "turns keep failing on cloud-ec2-live:
… could not do its work in mcp__plugin_chrome-sales_salesforce__sf_query" named a
runner that was not at fault and neither agent whose login was missing).
"""
from __future__ import annotations

import re

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces import services as wsvc

from .. import auto_debug, investigation_subjects, login_refusal
from ..models import FailureInvestigation, Runner
from . import stuck_message

KIND = "turn_failure"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("mark_resolved", DISMISS.id)

#: Every status but resolved is an open alert.
RAISING_STATUSES = (
    FailureInvestigation.OPEN,
    FailureInvestigation.HELD,
    FailureInvestigation.DEBUGGER_FAILED,
    FailureInvestigation.PENDING_DEPLOY,
    FailureInvestigation.ESCALATED,
)
#: Of those, the ones a person has.
PERSON_STATUSES = (FailureInvestigation.ESCALATED,)

NOTE_MAX = 120
_SPACE = re.compile(r"\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _first_sentence(note: str) -> str:
    text = _SPACE.sub(" ", note or "").strip()
    first = _SENTENCE_END.split(text, maxsplit=1)[0]
    if len(first) > NOTE_MAX:
        first = first[: NOTE_MAX - 1].rstrip() + "…"
    return first or "no details recorded"


#: `turn_abort.abort_note` for a tool that failed on the agent's own login.
_CREDENTIAL_ABORT = re.compile(
    r"could not do its work in (?P<tool>\S+?)\. \S+ failed on the agent's credentials: (?P<error>.+)$")
#: An MCP tool id: `mcp__plugin_<plugin>_<server>__<tool>` or `mcp__<server>__<tool>`.
_MCP_TOOL = re.compile(r"^mcp__(?:plugin_[^_]+_)?(?P<server>[^_].*?)__(?P<tool>.+)$")


def _service(tool: str) -> str:
    """`mcp__plugin_chrome-sales_salesforce__sf_query` → `salesforce`; a non-MCP
    tool (Bash) is named as itself."""
    m = _MCP_TOOL.match(tool or "")
    return m.group("server") if m else (tool or "a tool")


def _what_failed(inv) -> str:
    text = _SPACE.sub(" ", inv.sample_note or "").strip()
    m = _CREDENTIAL_ABORT.search(text)
    if m is None:
        return _first_sentence(text)
    whose = "their" if len(inv.agents or []) > 1 else "its" if inv.agents else "the agent's"
    if login_refusal.google_login_refused(text):
        return f"{whose} Google login was refused"
    said = _first_sentence(m.group("error"))
    return f"{whose} {_service(m.group('tool'))} login was refused ({said})"


def title_for(inv) -> str:
    """What went wrong, for a person: who could not do it. Where and why are `details_for`."""
    if inv.is_product:
        what = f"{investigation_subjects.of(inv).name(inv)} has a problem"
    else:
        who = [_name(s) for s in (inv.agents or [])[:3]] or ["An agent"]
        keeps = "keep failing to finish work" if len(who) > 1 else "keeps failing to finish work"
        what = f"{' and '.join(who)} {keeps if (inv.occurrences or 0) > 1 else 'could not finish something'}"
    if inv.status == FailureInvestigation.PENDING_DEPLOY:
        return f"{what}: the fix is on its way"
    return f"{what} and needs you" if inv.status in PERSON_STATUSES else what


def _name(slug: str) -> str:
    return Agent.objects.filter(slug=slug).values_list("name", flat=True).first() or slug


def body_for(inv) -> str:
    if inv.status in PERSON_STATUSES:
        ask = inv.ask or "An agent looked into it and could not fix it. Open it to see what it found."
        return f"{ask}\n\nWhat happened: {inv.found}" if inv.found else ask
    if inv.status == FailureInvestigation.PENDING_DEPLOY:
        return "Nothing is needed from you. It is fixed, and the fix is being put in place."
    agent = auto_debug.investigator(inv)
    return f"Nothing is needed from you. {agent.name if agent is not None else 'An agent'} is looking into it."


def details_for(inv) -> str:
    """The failure for whoever fixes it. "" once a person has it: the note is turn content, which
    the runner's owner it was handed to may not read (the investigation's page checks)."""
    if inv.status in PERSON_STATUSES:
        return ""
    return f"{summary_for(inv)}\n\n{(inv.sample_note or '')[:1000]}".strip()


def summary_for(inv) -> str:
    """The failure in one technical line, for whoever fixes it."""
    if inv.is_product:   # canopy's own line about it: the product, the class and where (`problem_prompt.summary`)
        return _first_sentence((inv.sample_note or "").split("\n", 1)[0])
    runners = ", ".join(inv.runners or []) or "the fleet"
    agents = ", ".join(inv.agents or [])
    where = f"for {agents} on {runners}" if agents else f"on {runners}"
    # One failure is not a pattern: saying "keep failing" sends the reader looking
    # for an outage.
    subject = "turns keep failing" if (inv.occurrences or 0) > 1 else "a turn failed"
    lead = (f"Fix pending deploy {where}" if inv.status == FailureInvestigation.PENDING_DEPLOY
            else f"{subject[0].upper()}{subject[1:]} {where}")
    return f"{lead}: {_what_failed(inv)}"


def page_path(inv, workspace: str) -> str:
    """The investigation's own page, in the alert's workspace — where the alert opens."""
    return f"/w/{workspace}/investigations/{inv.pk}"


def product_path(inv) -> str:
    """The page of the product whose problem this is, where Fixed and Ignore are."""
    return investigation_subjects.of(inv).page_path(inv)


def failed_turns_path(inv) -> str:
    """Where its failed turns are listed: the agent's Turns tab, else the workspace's
    activity log, opened on its failed turns (of that agent, when there is one).
    App-relative.

    The agent may live in a workspace BELOW the investigation's: link to its
    Turns tab in its own workspace, because the investigation's workspace's
    activity log lists none of that agent's turns."""
    ws = inv.workspace_id
    slug = (inv.agents or [None])[-1]  # the latest failure's agent (most recent last)
    if slug:
        tree = {ws} | wsvc.descendant_slugs({ws})
        agent_ws = (Agent.objects.filter(slug=slug, workspace_id__in=tree)
                    .values_list("workspace_id", flat=True).first())
        if agent_ws:
            return f"/w/{agent_ws}/agents/{slug}/turns"
    return f"/w/{ws}/activity?status=failed" + (f"&agent={slug}" if slug else "")


def subject_key(inv) -> str:
    return f"investigation:{inv.pk}"


def _scopes(inv) -> tuple[str, ...]:
    tree = {inv.workspace_id} | wsvc.descendant_slugs({inv.workspace_id})
    runner_ids = []
    for name in inv.runners or []:  # names the investigation recorded; skip unknown
        runner = Runner.objects.filter(name=name, workspace_id__in=tree).order_by("pk").first()
        if runner is not None:
            runner_ids.append(runner.pk)
    agent_slugs = Agent.objects.filter(slug__in=inv.agents or [], workspace_id__in=tree) \
        .values_list("slug", flat=True)
    return (f"workspace:{inv.workspace_id}",
            *[f"runner:{pk}" for pk in runner_ids],
            *[f"agent:{s}" for s in agent_slugs])


def _handler(inv) -> tuple[int | None, int | None]:
    """(agent pk, user pk) — who has it. A person's row with no person recorded
    (the owner is gone) is unassigned: everyone who can close it sees it."""
    if inv.status in PERSON_STATUSES:
        return None, inv.handler_id
    agent = auto_debug.investigator(inv)
    return (agent.pk if agent is not None else None), None


def raise_for(inv) -> Raise:
    agent_id, user_id = _handler(inv)
    workspace = inv.workspace_id
    if inv.status in PERSON_STATUSES:
        if inv.handler is not None:
            workspace = auto_debug.handling_workspace(inv.handler, inv) or workspace
    return Raise(
        subject_key=subject_key(inv),
        workspace=workspace,
        title=title_for(inv),
        details=details_for(inv),
        url=page_path(inv, workspace),
        scopes=_scopes(inv),
        body=body_for(inv),
        # Not occurrences: a repeat is not a new fact. Who has it is.
        fingerprint=f"{inv.status}:{agent_id or ''}:{user_id or ''}",
        handler_agent=agent_id,
        handler_user=user_id,
        ask=inv.ask if user_id else "",
        work=(alerts.TO_START if inv.status in (FailureInvestigation.HELD, FailureInvestigation.DEBUGGER_FAILED)
              else alerts.NOTHING_OWED if inv.status == FailureInvestigation.PENDING_DEPLOY else alerts.STARTED),
        # The people whose stuck messages, or scheduled runs, it holds: told once each, in their words
        # (`stuck_message.informs_for`), so the message gets this one alert, not a second.
        inform=stuck_message.informs_for(inv),
    )


def reconcile(now) -> list[Raise]:
    auto_debug.close_live_fixes(now)
    return [raise_for(inv) for inv in FailureInvestigation.objects.filter(status__in=RAISING_STATUSES)]


def _investigation_of(alert):
    kind, _, pk = alert.subject_key.partition(":")
    if kind != "investigation" or not pk.isdecimal():
        return None
    return FailureInvestigation.objects.filter(pk=int(pk)).first()


def actions(alert, user) -> list[Action]:
    inv = _investigation_of(alert)
    # The person it was handed to may always close it, whatever their role.
    theirs = alert.handler_user_id is not None and alert.handler_user_id == user.pk
    if inv is None or not (theirs or auto_debug.can_handle(user, alert.workspace_id)):
        return []
    where = (Action("product", "See its problems", False, href=product_path(inv)) if inv.is_product
             else Action("turns", "See what failed", False, href=failed_turns_path(inv)))
    return [Action("open", "See what was found", False, href=page_path(inv, alert.workspace_id)), where,
            Action("mark_resolved", "It is fixed", True),
            DISMISS]


def perform(alert, user, action_id) -> None:
    if action_id != "mark_resolved":
        raise ValueError(f"turn_failure has no handler for {action_id!r}")
    inv = _investigation_of(alert)
    if inv is None:
        return  # gone: nothing left to resolve, and the alert closing is true
    if inv.status not in RAISING_STATUSES:
        raise ValueError(f"this investigation is already "
                         f"{inv.get_status_display().lower()}; nothing was changed")
    if investigation_subjects.quieting(inv) and Agent.objects.filter(user=user).exists():
        # The button is a person's word that it is fixed. An agent says what it changed, and whether it can come back.
        raise ValueError(f"close it with `resolve_failure_investigation` (investigation_id {inv.pk}), saying what you changed")
    # The framework closes the alert itself (reason=action) once this returns.
    auto_debug.resolve_from_alert(inv, by=user, close_alert=False)
