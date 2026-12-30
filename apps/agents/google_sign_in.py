"""Which machines lack an agent's Google sign-in, by what they said of themselves.

Google work (mail in a Google mailbox, Drive, Docs, Calendar) runs with the agent's sign-in on the machine that has
the turn, and each machine gets that sign-in, or does not, on its own. So work moved to another machine can fail there
while the agent looks set up. Two reports say so: what the machine's heartbeat says it reads (`mail_reading`), and what
its last set-up of the agent found (`AgentBootstrapReport`). A machine that reported nothing has nothing said of it.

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
            for agent in agents for r in routed[agent]
            if _lacks(agent, r, reports.get((agent.pk, r.name)), stored.get(agent.pk))}


def _lacks(agent, runner, report, stored) -> bool:
    address = (agent.google_account or agent.email or "").strip().lower()
    if mail_reading.cannot_read(runner, address):
        return True
    if report is None or mail_reading.reads(runner, address):
        return False
    if stored is not None and report.reported_at < stored:
        return False  # it speaks of the sign-in this one replaced
    if report.mailbox_ok:
        # A Google mailbox it reads; or mail canopy hosts, which is fine without Google, so its Google is said apart.
        return NOT_STAGED in report.detail or bool(
            agent.google_account and not report.gog_client and mailbox.describe(agent)["kind"] == "hosted")
    # The machine stopped at the agent's code, and never got as far as Google.
    return report.turn_ready is not True and not report.detail.strip().startswith("repo:")


def _sentence(agent, runner) -> str:
    return (f"{runner.name} does not have {agent.display_name}'s Google sign-in, so what {agent.display_name} does with "
            f"Google there (mail, Drive, Docs, Calendar) fails. Connect Google in {agent.display_name}'s Settings, under "
            f"External accounts.")
