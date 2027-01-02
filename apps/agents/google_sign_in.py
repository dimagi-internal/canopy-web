"""Which machines lack an agent's Google sign-in, by what they said of themselves.

Google work (mail in a Google mailbox, Drive, Docs, Calendar) runs with the agent's sign-in on the machine that has
the turn, and each machine gets that sign-in, or does not, on its own. So work moved to another machine can fail there
while the agent looks set up. Two reports say so: what the machine's heartbeat says it reads (`mail_reading`), and what
its last set-up of the agent found (`AgentBootstrapReport`).

"Missing" is only ever what a machine FOUND. An agent with no Google account has nothing to miss, and a machine that
reported nothing, or whose set-up stopped before it got as far as Google, has not said: neither is warned of.

It only ever warns: the routing writes and reads carry it on the machine's row, `alerts_google_sign_in` shows it to the
agent's people. No route is refused or changed for it.
"""
from __future__ import annotations

from apps.harness import mail_reading

from . import mailbox
from .credentials.google_mint import GOG_TOKEN_REF
from .models import AgentBootstrapReport, AgentCredential

#: How a machine notes that an agent whose mail canopy hosts has a Google sign-in that did not arrive there.
NOT_STAGED = "google sign-in (optional"
#: How its report begins when it has no copy of the agent's code: the set-up ended there, before anything of Google's.
NO_CODE = "repo:"
#: What it notes when the sign-in was delivered but could not be tried, for want of that same code (a fleet machine
#: is given an agent's sign-in before the agent's first turn there brings its code).
NOT_TRIED = "verify: no .claude-plugin/plugin.json"
#: What it notes beside that when the sign-in it was given is no good, which shows without the code.
NO_GOOD = ("token: gog auth tokens import failed", "is revoked and turns still")


def warnings(agent, runners) -> dict:
    """{runner pk: one sentence} for each of `runners` that lacks `agent`'s Google sign-in."""
    return {pk: said for (_agent, pk), said in lacking({agent: runners}).items()}


def lacking(routed: dict) -> dict:
    """{(agent pk, runner pk): one sentence} over {agent: its runners}. Two queries, however many there are."""
    agents = list(routed)
    if not any(routed.values()):
        return {}
    reports = {(r.agent_id, r.runner_name): r for r in AgentBootstrapReport.objects.filter(agent__in=agents)}
    stored = dict(AgentCredential.objects.filter(agent__in=agents, name=GOG_TOKEN_REF).order_by("updated_at")
                  .values_list("agent_id", "updated_at"))
    return {(agent.pk, r.pk): _sentence(agent, r)
            for agent in agents if _google_address(agent) for r in routed[agent]
            if _lacks(agent, r, reports.get((agent.pk, r.name)), stored.get(agent.pk))}


def _google_address(agent) -> str:
    """The address its Google sign-in is for, or "" for an agent that has none."""
    return (agent.google_account or agent.email or "").strip().lower()


def _lacks(agent, runner, report, stored_at) -> bool:
    """Did `runner` find `agent`'s sign-in missing? Its heartbeat is the newer word, so it is asked before its
    `report`; `stored_at` is when canopy-web was last given a sign-in to hand out, or None."""
    address = _google_address(agent)
    if mail_reading.cannot_read(runner, address):
        return True
    if report is None or mail_reading.reads(runner, address):
        return False
    if stored_at is not None and report.reported_at < stored_at:
        return False  # it speaks of the sign-in this one replaced
    if report.mailbox_ok:
        return _hosted_without_google(agent, report)
    return report.turn_ready is not True and not _never_checked(report)


def _hosted_without_google(agent, report) -> bool:
    """The mailbox works. A Google one works by the sign-in, so that is there; mail canopy hosts works without one, so
    there the report says it apart, or the agent names a Google account the machine holds nothing for."""
    return NOT_STAGED in report.detail or bool(
        agent.google_account and not report.gog_client and mailbox.describe(agent)["kind"] == "hosted")


def _never_checked(report) -> bool:
    """The mailbox was not found working only because the machine lacks the agent's code. Whether Google works there is
    then unknown, unless the sign-in itself did not arrive, which needs no code to see."""
    return report.detail.strip().startswith(NO_CODE) or not_tried(report)


def not_tried(report) -> bool:
    """The sign-in is on the machine, and no more is known: trying it needs the agent's code, which is not there yet."""
    return (bool(report.gog_client) and report.client_creds_ok and NOT_TRIED in report.detail
            and report.turn_ready is not False and not any(said in report.detail for said in NO_GOOD))


def _sentence(agent, runner) -> str:
    return (f"{runner.name} does not have {agent.display_name}'s Google sign-in, so what {agent.display_name} does with "
            f"Google there (mail, Drive, Docs, Calendar) fails. Connect Google in {agent.display_name}'s Settings, under "
            f"External accounts.")
