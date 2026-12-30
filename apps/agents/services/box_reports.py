from __future__ import annotations

from apps.harness.models import Runner

from ..models import AgentBootstrapReport, AgentCredential

#: How `canopy agent prepare` begins a note about the agent's code on that machine: the copy
#: there was left as it was, or there is none.
CODE_NOTES = ("repo not updated:", "repo: clone of ", "repo: could not materialize ",
              "repo: canopy-web")


def record_bootstrap_report(agent, *, runner_name, client_creds_ok, mailbox_ok,
                            gog_client="", detail="", turn_client="",
                            turn_ready=None, env_ok=None):
    """Upsert one box's view of this agent. Latest wins — this is current state,
    not a log: the question it answers is "can this agent run RIGHT NOW", and a
    history of that would bury the answer under every prior boot."""

    fields = {
        "client_creds_ok": bool(client_creds_ok),
        "mailbox_ok": bool(mailbox_ok),
        "gog_client": (gog_client or "").strip(),
        "turn_client": (turn_client or "").strip(),
        "detail": (detail or "").strip()[:2000],
    }
    # The tri-states are written ONLY when the box actually looked. "I did not
    # check" is not an observation and must not overwrite one — the same rule
    # the runner's `projects` follows, for the same reason.
    #
    # They were written as None instead, which erased the last real answer: the
    # updater's credentials-only pass (every 30 minutes) does not run
    # `canopy cred sync`, so minutes after a full bootstrap recorded `env_ok` for all
    # five agents, every one of them read "not checked".
    if turn_ready is not None:
        fields["turn_ready"] = bool(turn_ready)
    elif not mailbox_ok:
        # Except that a stored `turn_ready` TRUE cannot outlive a pass that just found no
        # working mailbox: turns read mail through that mailbox, so "turns can read it" is
        # no longer known. A box with no token computes no turn_ready at all, which left
        # lex's row saying true for a day while its mailbox was down and the setup
        # checklist read "done" off it. A stored false stays: it names why.
        AgentBootstrapReport.objects.filter(
            agent=agent, runner_name=runner_name.strip(), turn_ready=True,
        ).update(turn_ready=None)
    if env_ok is not None:
        fields["env_ok"] = bool(env_ok)

    row, _ = AgentBootstrapReport.objects.update_or_create(
        agent=agent, runner_name=runner_name.strip(), defaults=fields,
    )
    return row


def bootstrap_reports(agent) -> list:
    """Every LIVE box's view of this agent, newest first.

    A retired runner's last report is left out. Rows key on the box's NAME (see
    `AgentBootstrapReport.runner_name`), so retiring a runner never touched them,
    and a retired box would go on answering "can this
    agent run" for echo/eva/ada — a frozen all-green row from a machine that no
    longer exists, read as a second healthy box by anyone counting rows. A row is
    hidden only when EVERY runner of that name is retired: a report from a name
    with no runner row at all (a laptop that reports before it pairs) still shows,
    and unretiring the runner brings its row back, because nothing is deleted.
    """

    retired = set(
        Runner.objects.filter(status=Runner.RETIRED).values_list("name", flat=True)
    ) - set(
        Runner.objects.exclude(status=Runner.RETIRED).values_list("name", flat=True)
    )
    return list(
        AgentBootstrapReport.objects.filter(agent=agent)
        .exclude(runner_name__in=retired)
        .order_by("-reported_at")
    )


def report_problems(agent, reports: list) -> dict:
    """What stands against each report's "ready", by report id: plain sentences, each with the
    step that fixes it. `turn_ready` speaks only of the mailbox, so a machine that could not get
    the agent's code, and a report older than the credentials it speaks of, both read as ready.
    """
    changed = (AgentCredential.objects.filter(agent=agent).order_by("-updated_at")
               .values_list("updated_at", flat=True).first())
    return {r.pk: _problems(agent, r, changed) for r in reports}


def _problems(agent, report, credentials_changed) -> list[str]:
    out = []
    note = next((n.strip() for n in report.detail.split("; ") if n.strip().startswith(CODE_NOTES)), "")
    if note:
        # The machine's own words up to its advice, which is written for a GitHub agent only.
        why = note.split(": ", 1)[-1].split(" \u2014 ")[0].strip()[:300]
        fix = ("refresh the machine from its page"
               if agent.is_stored else
               "lend the agent a GitHub token that can read its repository "
               "(Settings \u2192 External accounts \u2192 GitHub)")
        out.append(f"This machine could not get the agent's latest code when it last checked ({why}), "
                   f"so a turn that cannot fetch it either runs on old code or not at all. To fix it: {fix}.")
    if credentials_changed is not None and credentials_changed > report.reported_at:
        out.append("This report is older than the agent's newest credential change, so it does not say "
                   "whether the machine can use what is stored now. The machine reports again on its "
                   "next check, or refresh it from its page.")
    if agent.user_id is None:
        out.append("The agent has no canopy login of its own, so its turns cannot use canopy as "
                   "themselves. An admin gives it one (Settings \u2192 Security \u2192 Canopy login).")
    return out
