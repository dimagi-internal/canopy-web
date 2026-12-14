"""A laptop box marked signed out re-tests its Claude login directly.

A signed-out box claims no turns, so no session arrives to prove the login is
back; without the probe the mark lifts only on a stray session's Stop hook or the
marker TTL, long after its owner signed in again.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from canopy_runner import desktop, hooks, login_probe, readiness


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(readiness.cdp_control, "cdp_healthy", lambda **kw: True)
    monkeypatch.setattr(desktop, "claude_cli", lambda: Path("/usr/bin/claude"))
    return SimpleNamespace(state_path=str(tmp_path / "runner-state.json"), cdp_port=9222, runner_id="r1")


def _answer(monkeypatch, status, detail=""):
    calls = []

    def run(cli):
        calls.append(cli)
        return status, detail
    monkeypatch.setattr(login_probe, "run_probe", run)
    return calls


def test_a_signed_out_box_whose_probe_answers_is_ready_on_the_next_compute(cfg, monkeypatch):
    readiness.mark_signed_out(cfg)
    calls = _answer(monkeypatch, "ok", "answered a prompt")
    assert readiness.compute(cfg) == (True, "")
    assert len(calls) == 1
    assert not readiness.is_signed_out(cfg)
    assert login_probe.health_check(cfg)["status"] == "ok"


def test_a_probe_that_says_not_logged_in_stays_not_ready(cfg, monkeypatch):
    readiness.mark_signed_out(cfg)
    marker = readiness._marker(cfg)
    old = time.time() - 600
    os.utime(marker, (old, old))
    _answer(monkeypatch, "dead", "Login reached its time limit · Please run /login")
    ready, note = readiness.compute(cfg)
    assert ready is False and note.startswith("Claude is not signed in")
    # A probe is not a new failure: the TTL keeps counting from the real one.
    assert marker.stat().st_mtime == pytest.approx(old, abs=1)
    check = login_probe.health_check(cfg)
    assert check["name"] == "claude.probe.local" and check["status"] == "fail"
    assert "not signed in" in check["detail"]


def test_no_probe_runs_while_the_box_is_not_marked_signed_out(cfg, monkeypatch):
    calls = _answer(monkeypatch, "ok")
    assert readiness.compute(cfg) == (True, "")
    readiness.mark_failed(cfg, "some other failure")
    assert readiness.compute(cfg)[0] is False
    assert calls == []
    assert login_probe.health_check(cfg) is None


def test_probes_are_rate_limited(cfg, monkeypatch):
    readiness.mark_signed_out(cfg)
    calls = _answer(monkeypatch, "dead", "Not logged in · Please run /login")
    readiness.compute(cfg)
    readiness.compute(cfg)   # the claim gate computes again in the same tick
    assert len(calls) == 1
    later = time.time() + login_probe.PROBE_INTERVAL_SECONDS + 1
    login_probe.maybe_probe(cfg, now=later)
    assert len(calls) == 2


def test_no_cli_means_no_probe(cfg, monkeypatch):
    readiness.mark_signed_out(cfg)
    monkeypatch.setattr(desktop, "claude_cli", lambda: None)
    calls = _answer(monkeypatch, "ok")
    assert login_probe.maybe_probe(cfg) is None and calls == []


@pytest.mark.parametrize("rc, stdout, stderr, status", [
    (0, json.dumps({"result": "OK", "is_error": False}), "", "ok"),
    (1, json.dumps({"result": "Login reached its time limit · Please run /login", "is_error": True}), "", "dead"),
    (1, "", "Not logged in · Please run /login", "dead"),
    (1, json.dumps({"result": "API Error: 500", "is_error": True}), "", "unknown"),
    (0, "not json", "", "unknown"),
])
def test_classify(rc, stdout, stderr, status):
    assert login_probe.classify(rc, stdout, stderr)[0] == status


def test_the_probe_runs_the_cli_without_user_hooks_or_a_saved_session(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return SimpleNamespace(returncode=0, stdout=json.dumps({"result": "OK", "is_error": False}), stderr="")
    monkeypatch.setattr(login_probe.subprocess, "run", fake_run)
    assert login_probe.run_probe(tmp_path / "claude")[0] == "ok"
    argv = seen["argv"]
    # No user settings: the canopy Stop hook must never see a probe and re-mark the box.
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert "--no-session-persistence" in argv


def test_the_signed_out_alert_no_longer_claims_it_never_resets(cfg):
    posted = []
    client = SimpleNamespace(post_alert=posted.append)
    hooks.report_signed_out(cfg, client, "Login reached its time limit · Please run /login")
    summary = posted[0]["summary"]
    assert "does not reset on its own" not in summary
    assert "2 minutes" in summary


# ── a headless turn the ACP adapter refused ─────────────────────────────────

CAP = "You've hit your weekly limit · resets 3pm (UTC)"


def _refusal_client():
    posted, paused = [], []
    return posted, paused, SimpleNamespace(
        post_alert=posted.append, set_paused=lambda *a, **kw: paused.append((a, kw)))


def test_a_refusal_with_a_dead_login_marks_the_box_signed_out_and_alerts(cfg, monkeypatch):
    _answer(monkeypatch, "dead", "Not logged in · Please run /login")
    posted, paused, client = _refusal_client()
    assert "not signed in" in login_probe.after_refusal(cfg, client)
    assert readiness.is_signed_out(cfg) and readiness.compute(cfg)[0] is False
    assert [a["kind"] for a in posted] == ["claude_auth_required"] and paused == []


def test_a_refusal_for_a_usage_cap_pauses_and_asks_nobody_to_sign_in(cfg, monkeypatch):
    out = json.dumps({"type": "result", "pad": "x" * 300, "result": CAP, "is_error": True})
    _answer(monkeypatch, *login_probe.classify(1, out, ""))
    posted, paused, client = _refusal_client()
    assert CAP in login_probe.after_refusal(cfg, client)
    assert len(paused) == 1 and posted == []
    assert not readiness.is_signed_out(cfg)


@pytest.mark.parametrize("status, says", [("ok", "answered"), ("unknown", "could not tell")])
def test_any_other_refusal_backs_off_without_an_alert(cfg, monkeypatch, status, says):
    _answer(monkeypatch, status, "whatever")
    posted, paused, client = _refusal_client()
    assert says in login_probe.after_refusal(cfg, client)
    assert readiness.compute(cfg)[0] is False and not readiness.is_signed_out(cfg)
    assert posted == [] and paused == []


def test_a_login_check_that_breaks_never_raises(cfg, monkeypatch):
    def boom(cli):
        raise RuntimeError("no")
    monkeypatch.setattr(login_probe, "run_probe", boom)
    assert "failed to run" in login_probe.after_refusal(cfg, SimpleNamespace())


def test_only_the_adapters_own_error_is_a_refusal():
    assert login_probe.is_acp_refusal("Authentication required (adapter still running)")
    assert not login_probe.is_acp_refusal("HQ said 401 Authentication required")
