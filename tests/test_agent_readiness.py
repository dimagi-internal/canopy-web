"""What a BOX reports, as distinct from what canopy-web stored.

The distinction is the whole point. canopy-web can hold a valid
gog-token for an agent — `credentials/status` shows it set, with a green
tick — while every gmail call on the box fails, because the OAuth client
id+secret the token is useless without has not materialized. Both are true at
once, and only one of them is visible outside journald.

So readiness is POSTED by the box, from a call it actually made, and it is
gated to a caller pairing a live runner the agent routes to: a readiness signal
anyone could write is one nobody can trust, and this one is meant to be trusted
over the control plane's own record.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentCredential
from apps.harness.models import Runner, RunnerAssignment
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import pat_token
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def fleet(client):
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=ws)
    runner = Runner.objects.create(
        name="cloud-ec2-1", kind=Runner.CLOUD, owner=jj, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), capabilities={},
    )
    RunnerAssignment.objects.create(agent=agent, runner=runner, rank=0)
    client.force_login(jj)
    return {"client": client, "agent": agent, "user": jj, "ws": ws}


def _post(user, body):
    return Client().post(
        "/api/agents/ace/bootstrap-report", data=body,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {pat_token(user)}",
    )


DEAD = {
    "runner_name": "cloud-ec2-1", "client_creds_ok": False, "mailbox_ok": False,
    "gog_client": "canopy-web",
    "detail": "op read op://Canopy-Shared/gog-oauth-client-web/credential failed",
}


def test_a_box_reports_a_dead_mailbox_and_it_is_visible(fleet):
    """Everything stored, nothing working."""
    assert _post(fleet["user"], DEAD).status_code == 200
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert len(rows) == 1
    assert rows[0]["mailbox_ok"] is False
    assert rows[0]["client_creds_ok"] is False
    assert "gog-oauth-client-web" in rows[0]["detail"]
    assert rows[0]["gog_client"] == "canopy-web"


def test_the_latest_report_replaces_the_previous_one(fleet):
    """Current state, not a log. A history of every boot would bury the one
    answer this is for: can the agent run right now."""
    _post(fleet["user"], DEAD)
    _post(fleet["user"], {**DEAD, "client_creds_ok": True, "mailbox_ok": True, "detail": ""})
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert len(rows) == 1
    assert rows[0]["mailbox_ok"] is True


def test_two_boxes_are_reported_separately(fleet):
    """Per-box, because two boxes running one agent can differ — and 'which box'
    is the first thing you need when one of them is broken."""
    _post(fleet["user"], DEAD)
    _post(fleet["user"], {**DEAD, "runner_name": "jj-mbp-cdp", "mailbox_ok": True})
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert {r["runner_name"] for r in rows} == {"cloud-ec2-1", "jj-mbp-cdp"}


def test_a_non_member_cannot_even_see_the_agent(fleet):
    """404, not 403 — agent lookup is workspace-scoped, so an outsider cannot
    tell a real agent from a typo. Same no-existence-leak rule as the rest of
    the surface, and stronger than the gate this test originally asserted."""
    outsider = get_user_model().objects.create_user(username="out", email="out@dimagi.com")
    assert _post(outsider, DEAD).status_code == 404


def test_a_member_who_pairs_no_runner_may_not_report(fleet):
    """The gate that actually matters here, and the same one credentials/resolve
    uses: being able to SEE an agent is not being able to speak for a box that
    runs it. A readiness signal anyone in the workspace could write is one
    nobody can trust — and this one is meant to outrank the control plane's own
    record of what it stored."""
    mate = get_user_model().objects.create_user(username="mate", email="mate@dimagi.com")
    WorkspaceMembership.objects.create(
        workspace=fleet["ws"], user=mate, role=WorkspaceMembership.EDITOR)
    assert _post(mate, DEAD).status_code == 403


def test_an_agent_no_box_has_reported_is_empty_not_healthy(fleet):
    """Absence must read as 'nobody has said', never as a pass. Silence being
    indistinguishable from health is the failure mode this replaces."""
    assert fleet["client"].get("/api/agents/ace/readiness").json() == []


# ── The client the TURN uses, vs the client whose token happens to be live ────
#
# The failure this module opens with, one layer up: `mailbox_ok` can be TRUE
# while every ACE email turn aborts at preflight with
# `No auth for gmail ace@dimagi-ai.com`. Nothing is broken in a
# way either half can see: bootstrap verifies the client whose token
# AUTHENTICATES (correctly — an OAuth token only works with the client it was
# minted for), while `/ace:turn` presents the client `config/agent.json`
# DECLARES. ACE's token came from a browser mint, so it was bound to
# `canopy-web`; its turns ask for `canopy`.
#
# A check that passes under a client the consumer never uses is not a check.


def test_mailbox_ok_does_not_imply_turns_work(fleet):
    """The exact shape of the outage: a green mailbox and dead turns, together."""
    r = _post(fleet["user"], {
        "runner_name": "cloud-ec2-1", "client_creds_ok": True,
        "mailbox_ok": True, "gog_client": "canopy-web",
        "turn_client": "canopy", "turn_ready": False,
    })
    assert r.status_code == 200, r.content
    body = r.json()
    # Both are reported, and they disagree — which is the readable diagnosis
    # that did not exist before: "the mailbox is fine AND turns are dead".
    assert body["mailbox_ok"] is True
    assert body["turn_ready"] is False
    assert body["gog_client"] == "canopy-web"
    assert body["turn_client"] == "canopy"


def test_turn_ready_is_null_when_the_box_did_not_check(fleet):
    """None must never collapse to False.

    An older box, or one without `gog`, reports nothing here. Rendering that as
    "turns are broken" would page someone about a healthy agent — the same
    false-negative trade this file's opening docstring is about, inverted.
    """
    r = _post(fleet["user"], {
        "runner_name": "cloud-ec2-1", "client_creds_ok": True,
        "mailbox_ok": True, "gog_client": "canopy",
    })
    assert r.status_code == 200, r.content
    assert r.json()["turn_ready"] is None

    readiness = fleet["client"].get("/api/agents/ace/readiness")
    assert readiness.status_code == 200
    assert readiness.json()[0]["turn_ready"] is None


def test_readiness_surfaces_the_turn_client(fleet):
    """The GET is what an operator reads; the fields must survive the round trip."""
    _post(fleet["user"], {
        "runner_name": "cloud-ec2-1", "client_creds_ok": True,
        "mailbox_ok": True, "gog_client": "canopy-web",
        "turn_client": "canopy", "turn_ready": False,
    })
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert len(rows) == 1
    assert rows[0]["turn_client"] == "canopy"
    assert rows[0]["turn_ready"] is False


def test_a_later_report_can_clear_the_alarm(fleet):
    """Upsert semantics: once a canopy-client token lands, turn_ready flips true.

    Latest-wins is what makes this current state rather than a log, and an alarm
    that cannot clear is one people learn to ignore.
    """
    _post(fleet["user"], {
        "runner_name": "cloud-ec2-1", "client_creds_ok": True, "mailbox_ok": True,
        "gog_client": "canopy-web", "turn_client": "canopy", "turn_ready": False,
    })
    _post(fleet["user"], {
        "runner_name": "cloud-ec2-1", "client_creds_ok": True, "mailbox_ok": True,
        "gog_client": "canopy", "turn_client": "canopy", "turn_ready": True,
    })
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert len(rows) == 1, "one row per (agent, runner) — this is state, not history"
    assert rows[0]["turn_ready"] is True
    assert rows[0]["gog_client"] == "canopy"


def test_env_ok_is_reported_and_unsaid_is_not_an_answer(fleet):
    """`op inject` failing keeps the box's OLD .env — the agent runs, on secrets
    that may be stale. That state is visible only in journald.

    A report that does not mention it leaves the last real answer standing;
    never-reported is what reads as unknown (see the pair of tests at the end
    of this file)."""
    r = _post(fleet["user"], {**DEAD, "env_ok": False})
    assert r.status_code == 200, r.content
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["env_ok"] is False
    _post(fleet["user"], DEAD)
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["env_ok"] is False


def test_never_reported_env_ok_is_unknown(fleet):
    """The other half: with no observation ever, it is None — not False. An
    agent nobody has provisioned is unknown, not broken."""
    _post(fleet["user"], DEAD)
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["env_ok"] is None


def test_a_pass_that_did_not_check_does_not_erase_what_did(fleet):
    """"I did not check" is not an observation, so it must not overwrite one.

    The updater's credentials-only pass (every 30 min) does not run `op inject`
    and so reports no `env_ok`. If it upserted the row anyway it would write None over
    the real answer, so agents a full bootstrap had recorded `env_ok` for would
    read "not checked". Same hazard as `turn_ready`, and the same rule as the
    runner's `projects`: absent leaves the stored value alone.
    """
    from apps.agents import services

    agent = fleet["agent"]
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True,
        env_ok=False, turn_ready=True, detail="op inject failed: no vault",
    )
    # The credentials-only shape: no env_ok, no turn_ready.
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True,
    )
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert rows[0]["env_ok"] is False
    assert rows[0]["turn_ready"] is True


def test_a_dead_mailbox_clears_a_stale_turn_ready(fleet):
    """A box with no token computes no turn_ready, so the last TRUE must not survive the
    pass that found the mailbox dead. A stored false, which names why,
    stays."""
    from apps.agents import services

    agent = fleet["agent"]
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True, turn_ready=True)
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=False, mailbox_ok=False)
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["turn_ready"] is None

    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True, turn_ready=False)
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=False, mailbox_ok=False)
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["turn_ready"] is False


def test_a_real_observation_still_flips_it(fleet):
    from apps.agents import services

    agent = fleet["agent"]
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True, env_ok=False)
    services.record_bootstrap_report(
        agent, runner_name="cloud-ec2-1", client_creds_ok=True, mailbox_ok=True, env_ok=True)
    assert fleet["client"].get("/api/agents/ace/readiness").json()[0]["env_ok"] is True


def test_a_retired_runners_report_is_left_out(fleet):
    """A retired runner's last all-green report must not keep
    answering "can this agent run": it is a frozen row from a box that
    no longer exists. Retiring the runner hides it; nothing is deleted, so
    unretiring brings it back."""
    _post(fleet["user"], {**DEAD, "mailbox_ok": True, "client_creds_ok": True, "detail": ""})
    test_box = Runner.objects.create(
        name="cloud-ec2-test", kind=Runner.CLOUD, owner=fleet["user"], status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), capabilities={},
    )
    RunnerAssignment.objects.create(agent=fleet["agent"], runner=test_box, rank=1)
    _post(fleet["user"], {**DEAD, "runner_name": "cloud-ec2-test", "mailbox_ok": True})

    def names():
        return {r["runner_name"] for r in fleet["client"].get("/api/agents/ace/readiness").json()}

    assert names() == {"cloud-ec2-1", "cloud-ec2-test"}
    assert fleet["client"].post(f"/api/harness/runners/{test_box.pk}/retire").status_code == 200
    assert names() == {"cloud-ec2-1"}
    assert fleet["client"].post(f"/api/harness/runners/{test_box.pk}/unretire").status_code == 200
    assert names() == {"cloud-ec2-1", "cloud-ec2-test"}


def test_a_name_reused_by_a_live_runner_still_reports(fleet):
    """Names are not unique. A retired box whose name a live one now carries (a
    rebuilt cloud runner) must not hide the live box's report."""
    Runner.objects.create(name="cloud-ec2-1", kind=Runner.CLOUD, owner=fleet["user"],
                          status=Runner.RETIRED, capabilities={})
    _post(fleet["user"], DEAD)
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert [r["runner_name"] for r in rows] == ["cloud-ec2-1"]


def test_a_report_from_an_unpaired_name_still_shows(fleet):
    """Only RETIRED names are hidden — a report from a name with no runner row at
    all is still an observation someone should see."""
    _post(fleet["user"], {**DEAD, "runner_name": "jj-mbp-cdp"})
    rows = fleet["client"].get("/api/agents/ace/readiness").json()
    assert [r["runner_name"] for r in rows] == ["jj-mbp-cdp"]


# ── what stands against "ready" ──────────────────────────────────────────────

READY = {"runner_name": "cloud-ec2-1", "client_creds_ok": True, "mailbox_ok": True,
         "turn_ready": True, "env_ok": True, "detail": ""}


def _login(fleet):
    agent = fleet["agent"]
    agent.user = get_user_model().objects.create_user(username="ace-agent", email="ace@example.org")
    agent.save(update_fields=["user"])


def _row(fleet):
    return fleet["client"].get("/api/agents/ace/readiness").json()[0]


def test_a_ready_report_with_nothing_against_it_has_no_problems(fleet):
    _login(fleet)
    _post(fleet["user"], READY)
    assert _row(fleet)["problems"] == []


def test_a_machine_that_could_not_update_the_code_says_so_beside_ready(fleet):
    _login(fleet)
    _post(fleet["user"], {**READY, "detail": (
        "plugins: one skipped; repo not updated: fatal: could not read Username for "
        "'https://github.com' \u2014 its owner may have lent no GitHub token")})
    row = _row(fleet)
    assert row["turn_ready"] is True
    [problem] = row["problems"]
    assert "could not get the agent's latest code" in problem and "could not read Username" in problem
    assert "GitHub token that can read its repository" in problem


def test_a_report_older_than_the_newest_credential_is_marked_out_of_date(fleet):
    _login(fleet)
    _post(fleet["user"], READY)
    AgentCredential.objects.create(agent=fleet["agent"], name="A_KEY", value_zk="zk1:x", kv=1)
    [problem] = _row(fleet)["problems"]
    assert "older than the agent's newest credential change" in problem
    _post(fleet["user"], READY)  # the machine's next check
    assert _row(fleet)["problems"] == []


def test_an_agent_with_no_canopy_login_says_so_beside_ready(fleet):
    _post(fleet["user"], READY)
    [problem] = _row(fleet)["problems"]
    assert "no canopy login of its own" in problem and "Canopy login" in problem
