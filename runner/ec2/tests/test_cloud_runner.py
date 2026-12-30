"""Unit tests for runner/ec2/cloud_runner.py.

Everything here is pure-python or mocks subprocess.Popen / the runner's own
`_api` helper — there is no live canopy-web and no live EC2 box to test
against (see the PR2 report for what this suite does and does not cover).
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

# review N7: a lock-ordering regression in run_claude's threading
# (transcript_lock / transcript_post_lock) can DEADLOCK rather than raise or
# fail an assertion — verified in review by reintroducing an inverse
# acquisition order, which hung these tests until a manual --timeout stopped
# them. Without a per-test bound, that hang stalls the whole CI job instead
# of failing it. Applied to every test that drives run_claude's locking
# machinery (not just the two dedicated concurrency tests), since any of them
# could in principle hang on the same regression.
LOCK_REGRESSION_TIMEOUT = pytest.mark.timeout(20)

ENV_KEYS = (
    "RUNNER_SESSIONS", "RUNNER_HOST", "RUNNER_NAME", "RUNNER_PROJECTS",
    "RUNNER_AGENTS", "RUNNER_WORKSPACE",
)


def _clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


# ── capability declaration ──────────────────────────────────────────────────

def test_bool_env_default_when_unset(cloud_runner):
    assert cloud_runner._bool_env("NOPE_NOT_SET", True) is True
    assert cloud_runner._bool_env("NOPE_NOT_SET", False) is False


def test_bool_env_falsy_spellings(cloud_runner, monkeypatch):
    for spelling in ("0", "false", "False", "FALSE", "no", "No", ""):
        monkeypatch.setenv("X_FLAG", spelling)
        assert cloud_runner._bool_env("X_FLAG", True) is False, spelling


def test_bool_env_truthy_spellings(cloud_runner, monkeypatch):
    for spelling in ("1", "true", "yes", "anything"):
        monkeypatch.setenv("X_FLAG", spelling)
        assert cloud_runner._bool_env("X_FLAG", False) is True, spelling


def test_sessions_capability_default_off(load_cloud_runner, monkeypatch):
    """Opt-in, not opt-out: this runner has no durable-record path for a chat
    session yet (review C1), so claiming session turns must not happen unless
    an operator deliberately turns it on."""
    _clean_env(monkeypatch)
    mod = load_cloud_runner()
    assert mod.RUNNER_SESSIONS is False
    assert "sessions" not in mod.RUNNER_CAPS


def test_sessions_capability_opt_in(load_cloud_runner, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("RUNNER_SESSIONS", "1")
    mod = load_cloud_runner()
    assert mod.RUNNER_SESSIONS is True
    assert mod.RUNNER_CAPS.get("sessions") is True


def test_runner_host_defaults_to_runner_name(load_cloud_runner, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("RUNNER_NAME", "cloud-box-7")
    mod = load_cloud_runner()
    assert mod.RUNNER_HOST == "cloud-box-7"


def test_runner_host_explicit_override(load_cloud_runner, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("RUNNER_NAME", "cloud-box-7")
    monkeypatch.setenv("RUNNER_HOST", "pinned-host")
    mod = load_cloud_runner()
    assert mod.RUNNER_HOST == "pinned-host"


# ── capability sync on reuse (pair_or_load) ─────────────────────────────────

def test_pair_or_load_reuse_syncs_capabilities(cloud_runner, monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"runner_id": "existing-rid"}')
    monkeypatch.setattr(cloud_runner, "STATE_FILE", state_file)

    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        if path == "/runners/existing-rid/heartbeat":
            return 200, {}
        if path == "/runners/existing-rid":
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)
    rid = cloud_runner.pair_or_load()

    assert rid == "existing-rid"
    methods_paths = [(m, p) for m, p, _ in calls]
    assert ("POST", "/runners/existing-rid/heartbeat") in methods_paths
    assert ("PATCH", "/runners/existing-rid") in methods_paths
    patch_body = next(b for m, p, b in calls if p == "/runners/existing-rid")
    # `projects` is REPORTED on the heartbeat, so the server
    # 422s a PATCH that carries it — sending one would silently lose the agents/
    # sessions sync riding along in the same call.
    assert "projects" not in patch_body["capabilities"]
    assert patch_body["capabilities"] == {
        k: v for k, v in cloud_runner.RUNNER_CAPS.items() if k != "projects"
    }
    # A reused runner is never re-paired via POST /runners/.
    assert all(p != "/runners/" for _m, p in methods_paths)


def test_pair_or_load_reuse_reports_projects_on_the_heartbeat(
    cloud_runner, monkeypatch, tmp_path
):
    """A cloud box has no emdash to observe, so its configured list IS its truth —
    but it still has to REPORT it, because the PATCH route no longer accepts it.
    Without this a redeploy that changes RUNNER_PROJECTS would never take effect."""
    state_file = tmp_path / "state.json"
    state_file.write_text('{"runner_id": "existing-rid"}')
    monkeypatch.setattr(cloud_runner, "STATE_FILE", state_file)
    monkeypatch.setattr(cloud_runner, "RUNNER_CAPS",
                        {"projects": ["canopy-web"], "sessions": True})

    calls = []
    monkeypatch.setattr(
        cloud_runner, "_api",
        lambda method, path, body=None: (calls.append((method, path, body)), (200, {}))[1],
    )
    cloud_runner.pair_or_load()

    beat = next(b for _m, p, b in calls if p.endswith("/heartbeat"))
    assert beat["projects"] == ["canopy-web"]


def test_a_cloud_box_with_no_configured_projects_reports_an_empty_list(
    cloud_runner, monkeypatch, tmp_path
):
    """[] is the honest report for a box that declares none — and it is safe here
    in a way it never is on a laptop: this list is read from env, so it cannot
    fail to be read. The omit-on-failure rule protects an emdash READ; there is no
    read to fail."""
    state_file = tmp_path / "state.json"
    state_file.write_text('{"runner_id": "existing-rid"}')
    monkeypatch.setattr(cloud_runner, "STATE_FILE", state_file)
    monkeypatch.setattr(cloud_runner, "RUNNER_CAPS", {"sessions": True})

    calls = []
    monkeypatch.setattr(
        cloud_runner, "_api",
        lambda method, path, body=None: (calls.append((method, path, body)), (200, {}))[1],
    )
    cloud_runner.pair_or_load()

    beat = next(b for _m, p, b in calls if p.endswith("/heartbeat"))
    assert beat["projects"] == []


# ── transcript batching ──────────────────────────────────────────────────────

def test_chunk_transcript_lines_empty(cloud_runner):
    assert cloud_runner._chunk_transcript_lines([]) == []


def test_chunk_transcript_lines_stays_under_cap(cloud_runner):
    lines = [f'{{"i":{i}}}' for i in range(100)]
    batches = cloud_runner._chunk_transcript_lines(lines, max_bytes=50)
    assert [line for batch in batches for line in batch] == lines  # nothing lost, no reordering
    for batch in batches:
        assert sum(len(line.encode("utf-8")) for line in batch) <= 50 or len(batch) == 1


def test_chunk_transcript_lines_oversized_single_line_becomes_marker(cloud_runner):
    """An oversized line can never fit even alone (the server 422s the whole
    request over its byte cap before the 100MB per-turn ceiling is ever
    consulted) — it must not be shipped verbatim, and must not vanish either
    (review I4)."""
    huge = "x" * 1000
    batches = cloud_runner._chunk_transcript_lines(["a", huge, "b"], max_bytes=10)
    assert batches[0] == ["a"]
    assert batches[-1] == ["b"]
    assert len(batches) == 3
    marker = json.loads(batches[1][0])
    assert marker["type"] == "canopy_runner_line_dropped"
    assert marker["bytes"] == 1000
    # The marker itself must fit comfortably under the cap, or it would just
    # recreate the same problem.
    assert len(batches[1][0].encode("utf-8")) <= 200


def test_chunk_transcript_lines_oversized_line_does_not_merge_with_neighbors(cloud_runner):
    huge = "y" * 500
    batches = cloud_runner._chunk_transcript_lines(["a", "b", huge, "c", "d"], max_bytes=10)
    # "a","b" batch together; the marker stands alone; "c","d" batch together.
    assert batches[0] == ["a", "b"]
    assert json.loads(batches[1][0])["type"] == "canopy_runner_line_dropped"
    assert batches[2] == ["c", "d"]


# ── --resume argv ────────────────────────────────────────────────────────────

def test_claude_cmd_without_resume(cloud_runner):
    cmd = cloud_runner._claude_cmd("hello")
    assert "--resume" not in cmd
    assert cmd[:3] == [cloud_runner.CLAUDE_BIN, "-p", "hello"]


def test_claude_cmd_with_resume(cloud_runner):
    cmd = cloud_runner._claude_cmd("hello", "sess-123")
    assert cmd[cmd.index("--resume") + 1] == "sess-123"
    # Both would ask the CLI to be two sessions at once.
    assert "--session-id" not in cmd


# ── a turn must be VISIBLE to the duplicate/sibling check ───────────────────
#
# canopy's live-turns.sh enumerates live sessions out of argv
# (`--session-id|--resume <uuid>`) — the only handle a process has on which
# session it is. A bare `claude -p` matches neither, so on cloud-ec2-1 the check
# found no sessions, could not see itself, and exited 2 on every turn. The check
# was right to refuse ("I could not look" must not read as "nobody is there");
# the consequence was that the fleet's protection against two turns working the
# same thread did not exist on a cloud runner at all.

def test_a_fresh_turn_names_its_session_so_it_can_be_enumerated(cloud_runner):
    cmd = cloud_runner._claude_cmd("hello")
    assert "--session-id" in cmd, (
        "a turn with no session id in argv is invisible to live-turns.sh, "
        "which disables duplicate-turn protection on this box"
    )
    import uuid as _uuid
    sid = cmd[cmd.index("--session-id") + 1]
    _uuid.UUID(sid)  # raises if it is not a real uuid


def test_each_turn_gets_its_own_session_id(cloud_runner):
    """A shared id would make two concurrent turns look like one session."""
    a = cloud_runner._claude_cmd("one")
    b = cloud_runner._claude_cmd("two")
    assert a[a.index("--session-id") + 1] != b[b.index("--session-id") + 1]


def test_the_enumeration_pattern_live_turns_uses_actually_matches(cloud_runner):
    """Pinned against the REAL regex from live-turns.sh, not a paraphrase of it:
    `grep -oE -- '--(session-id|resume) [0-9a-f-]{36}'`. If that pattern and this
    argv ever drift apart again, the failure is silent everywhere else."""
    import re
    pattern = re.compile(r"--(session-id|resume) [0-9a-f-]{36}")
    for cmd in (cloud_runner._claude_cmd("fresh"),
                cloud_runner._claude_cmd("resumed", "0e2f1c9a-4b7d-4f0e-9a11-2b3c4d5e6f70")):
        assert pattern.search(" ".join(cmd)), f"not enumerable: {cmd}"


# ── resume-target existence check (review C2 / I1) ──────────────────────────

def _stage_resume_target(cloud_runner, monkeypatch, tmp_path, cwd, session_id):
    """Make it look like claude has a real transcript for (cwd, session_id) —
    the exact convention `_resume_target_exists` reads
    (~/.claude/projects/<encoded-cwd>/<session-id>.jsonl)."""
    projects_home = tmp_path / "claude-projects-home"
    monkeypatch.setattr(cloud_runner, "CLAUDE_PROJECTS_HOME", projects_home)
    proj_dir = projects_home / cloud_runner._encode_project_dir(cwd)
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / f"{session_id}.jsonl").write_text("")
    return projects_home


def test_resume_target_exists_false_when_no_file(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner, "CLAUDE_PROJECTS_HOME", tmp_path / "nope")
    assert cloud_runner._resume_target_exists(tmp_path / "work", "some-session") is False


def test_resume_target_exists_true_when_staged(cloud_runner, monkeypatch, tmp_path):
    cwd = tmp_path / "work"
    _stage_resume_target(cloud_runner, monkeypatch, tmp_path, cwd, "some-session")
    assert cloud_runner._resume_target_exists(cwd, "some-session") is True


def test_resume_target_exists_false_for_empty_session_id(cloud_runner, tmp_path):
    assert cloud_runner._resume_target_exists(tmp_path, "") is False


# ── stable per-session workdir (review C2) ──────────────────────────────────

def test_turn_cwd_session_turn_is_stable_across_turn_ids(cloud_runner):
    """The whole point of the fix: two DIFFERENT turns on the SAME canopy
    Session must resolve to the SAME cwd, or --resume can never find its
    target (Claude Code resolves a session by cwd-derived project dir)."""
    turn_a = {"origin_ref": {"chat_session_id": "sess-fixed-1"}}
    turn_b = {"origin_ref": {"chat_session_id": "sess-fixed-1"}}
    cwd_a = cloud_runner._turn_cwd(turn_a, "turn-id-aaaaaaaa")
    cwd_b = cloud_runner._turn_cwd(turn_b, "turn-id-bbbbbbbb")
    assert cwd_a == cwd_b


def test_turn_cwd_different_sessions_get_different_dirs(cloud_runner):
    turn_a = {"origin_ref": {"chat_session_id": "sess-1"}}
    turn_b = {"origin_ref": {"chat_session_id": "sess-2"}}
    assert (cloud_runner._turn_cwd(turn_a, "t1")
            != cloud_runner._turn_cwd(turn_b, "t2"))


def test_turn_cwd_session_turn_ignores_agent_slug(cloud_runner):
    """A session turn can carry agent_slug too (you chat WITH an agent), but it
    must still get the stable session dir, not the agent's clone — a session
    turn is one message in an ongoing conversation, not "go work in this repo"."""
    turn = {"agent_slug": "ace", "origin_ref": {"chat_session_id": "sess-99"}}
    cwd = cloud_runner._turn_cwd(turn, "t1")
    assert "sessions" in cwd.parts
    assert "sess-99" in cwd.parts


def test_turn_cwd_non_session_agent_turn_unaffected(cloud_runner, tmp_path, monkeypatch):
    """A non-session agent turn with no bootstrapped clone (no AGENT_ROOT/<slug>/
    .git) keeps the pre-existing turn-id-keyed scratch-dir behavior — the C2
    fix only changes behavior for SESSION turns."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))  # no .git -> falls through
    turn = {"agent_slug": "ace", "origin_ref": {}}
    cwd = cloud_runner._turn_cwd(turn, "turn-id-12345678")
    assert cwd == cloud_runner.pathlib.Path(cloud_runner.WORK_DIR) / "turn-id-12345678"[:8]
    assert "sessions" not in cwd.parts


# ── session continuity plumbing ──────────────────────────────────────────────

def _session_turn(**overrides):
    turn = {
        "id": "11111111-1111-1111-1111-111111111111",
        "agent_slug": "ace",
        "project": "",
        "workspace_slug": "acme",
        "prompt": "hi",
        "origin_ref": {"thread_key": "thread-abc", "chat_session_id": "sess-uuid"},
    }
    turn.update(overrides)
    return turn


def test_session_thread_key_non_session_turn(cloud_runner):
    turn = {"agent_slug": "ace", "origin_ref": {}}
    assert cloud_runner._session_thread_key(turn) == ""


def test_session_thread_key_falls_back_to_chat_session_id(cloud_runner):
    turn = {"origin_ref": {"chat_session_id": "sess-uuid"}}
    assert cloud_runner._session_thread_key(turn) == "sess-uuid"


def test_session_resume_plan_skips_non_session_turn(cloud_runner, monkeypatch):
    called = []
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: called.append(a) or (200, {}))
    turn = {"agent_slug": "ace", "project": "", "origin_ref": {}}
    assert cloud_runner._session_resume_plan("runner-1", turn) == ""
    assert not called


def test_session_resume_plan_skips_agentless_projectless(cloud_runner, monkeypatch):
    called = []
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: called.append(a) or (200, {}))
    turn = _session_turn(agent_slug="", project="")
    assert cloud_runner._session_resume_plan("runner-1", turn) == ""
    assert not called


def test_session_resume_plan_returns_engine_handle_on_reuse(cloud_runner, monkeypatch):
    def fake_api(method, path, body=None):
        assert path == "/runners/runner-1/resolve-session"
        assert body == {"thread_key": "thread-abc", "agent_slug": "ace"}
        return 200, {"reuse": True, "emdash_task_id": "cli-sess-9", "new_thread": False}

    monkeypatch.setattr(cloud_runner, "_api", fake_api)
    turn = _session_turn()
    assert cloud_runner._session_resume_plan("runner-1", turn) == "cli-sess-9"


def test_session_resume_plan_reads_the_renamed_session_key(cloud_runner, monkeypatch):
    """The server now names the handle `session_key` (and still sends the old
    `emdash_task_id` for one release); the test above pins the old spelling."""
    monkeypatch.setattr(cloud_runner, "_api", lambda m, p, b=None: (
        200, {"reuse": True, "session_key": "cli-sess-10", "new_thread": False}))
    assert cloud_runner._session_resume_plan("runner-1", _session_turn()) == "cli-sess-10"


def test_session_resume_plan_no_reuse_returns_empty(cloud_runner, monkeypatch):
    monkeypatch.setattr(
        cloud_runner, "_api",
        lambda *a, **k: (200, {"reuse": False, "emdash_task_id": "", "new_thread": True}),
    )
    turn = _session_turn()
    assert cloud_runner._session_resume_plan("runner-1", turn) == ""


def test_session_resume_plan_project_turn_sends_workspace(cloud_runner, monkeypatch):
    called = []

    def fake_api(method, path, body=None):
        called.append((method, path, body))
        assert body == {"thread_key": "thread-abc", "project": "canopy-web", "workspace": "acme"}
        return 200, {"reuse": False, "emdash_task_id": ""}

    monkeypatch.setattr(cloud_runner, "_api", fake_api)
    turn = _session_turn(agent_slug="", project="canopy-web")
    cloud_runner._session_resume_plan("runner-1", turn)
    # Vacuous-pass guard (review): if _session_resume_plan stopped calling _api
    # entirely, the assertions inside fake_api would never run and this test
    # would pass for the wrong reason.
    assert called, "_session_resume_plan never called _api"


def test_record_session_resume_sends_both_fields(cloud_runner, monkeypatch):
    calls = []
    monkeypatch.setattr(
        cloud_runner, "_api",
        lambda *a, **k: calls.append(a) or (200, {}),
    )
    turn = _session_turn()
    cloud_runner._record_session_resume("runner-1", turn, "cli-sess-9")
    assert len(calls) == 1
    method, path, body = calls[0]
    assert method == "POST"
    assert path == "/runners/runner-1/record-session"
    assert body["session_key"] == "cli-sess-9"
    assert body["session_id"] == "cli-sess-9"
    assert body["thread_key"] == "thread-abc"


def test_record_session_resume_noop_without_cli_session_id(cloud_runner, monkeypatch):
    calls = []
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: calls.append(a))
    cloud_runner._record_session_resume("runner-1", _session_turn(), "")
    assert not calls


def test_record_session_resume_never_raises_on_transport_failure(cloud_runner, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("network is down")

    monkeypatch.setattr(cloud_runner, "_api", boom)
    # Must not raise — a transcript/session-record hiccup must never fail the turn.
    cloud_runner._record_session_resume("runner-1", _session_turn(), "cli-sess-9")


# ── transcript POST retry / truncation (review I5) ──────────────────────────

def test_post_transcript_batch_retries_then_succeeds(cloud_runner, monkeypatch):
    attempts = []

    def flaky_api(method, path, body=None):
        attempts.append(body["batch_id"])
        if len(attempts) < 3:
            return 500, None
        return 200, {"truncated": False}

    monkeypatch.setattr(cloud_runner, "_api", flaky_api)
    monkeypatch.setattr(cloud_runner.time, "sleep", lambda *_a: None)  # don't slow the test down
    ok = cloud_runner._post_transcript_batch("turn-1", "att1", 1, ["line-a"])
    assert ok is True
    assert len(attempts) == 3
    # Same batch_id on every retry — a fabricated new id per attempt would
    # defeat the server's dedup and is exactly what the docstring warns against.
    assert len(set(attempts)) == 1


def test_post_transcript_batch_gives_up_after_max_retries_without_raising(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (500, None))
    monkeypatch.setattr(cloud_runner.time, "sleep", lambda *_a: None)
    # Must not raise, and must return True (keep trying future batches) even
    # though THIS batch never landed.
    assert cloud_runner._post_transcript_batch("turn-1", "att1", 1, ["line-a"]) is True


def test_post_transcript_batch_stops_on_truncated(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {"truncated": True}))
    assert cloud_runner._post_transcript_batch("turn-1", "att1", 1, ["line-a"]) is False


# ── run_claude: transcript forwarding + session-id capture + resume fallback ─

class _FakeProc:
    def __init__(self, lines, returncode: int = 0):
        self.stdout = iter(lines)
        self.returncode = returncode
        self.killed = False

    def wait(self, timeout=None):
        # Accepting (and ignoring) `timeout` matters: without it, EVERY test
        # using this fake would hit a TypeError on run_claude's real
        # `proc.wait(timeout=...)` call, silently masked by the `finally`
        # block's broad `except Exception`, and would never actually
        # exercise the real reap path (review N4's regression lived exactly
        # in that path).
        return self.returncode

    def kill(self):
        self.killed = True


def _stream_json_lines(session_id: str, text: str) -> list[str]:
    return [
        json.dumps({"type": "system", "subtype": "init", "session_id": session_id}) + "\n",
        json.dumps({
            "type": "assistant", "session_id": session_id,
            "message": {"content": [{"type": "text", "text": text}]},
        }) + "\n",
        json.dumps({"type": "result", "session_id": session_id, "result": text, "is_error": False}) + "\n",
    ]


def test_run_claude_captures_session_id_and_forwards_transcript(cloud_runner, monkeypatch, tmp_path):
    lines = _stream_json_lines("real-cli-session-1", "hello there")
    fake_proc = _FakeProc(lines, returncode=0)
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: fake_proc)

    transcript_calls = []

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            transcript_calls.append(body)
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)

    events = []
    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-abc12345", lambda batch: events.extend(batch), cwd=tmp_path,
    )

    assert ok is True
    assert text == "hello there"
    assert cli_session_id == "real-cli-session-1"
    # Every raw line shipped verbatim, in order, across however many batches.
    shipped = [line for call in transcript_calls for line in call["lines"]]
    assert shipped == [line.strip() for line in lines]
    # batch_id is `{turn_id}:{attempt_id}:{seq}` — STABLE attempt id across
    # every batch of this one attempt, with strictly increasing seq. A bare
    # uuid4() per POST (the exact regression this guards against — it would
    # destroy the server's retry-dedup) would fail the "same attempt id"
    # assertion below even though a naive distinctness check could not
    # tell it apart from the real thing.
    parsed = [call["batch_id"].split(":") for call in transcript_calls]
    assert all(p[0] == "turn-abc12345" for p in parsed)
    attempt_ids = {p[1] for p in parsed}
    assert len(attempt_ids) == 1, "attempt id must be stable across all batches of one attempt"
    seqs = [int(p[2]) for p in parsed]
    assert seqs == sorted(seqs) == list(range(1, len(seqs) + 1))
    assert any(e["kind"] == "assistant" for e in events)
    # review N4: a clean turn that reached EOF on its own must never be
    # killed — only a genuinely hung child (bounded wait times out) may be.
    assert fake_proc.killed is False


# ── tool_use_id correlation (RC/run-convergence PR3) ────────────────────────
# With parallel tool calls — routine for Claude — a flat tool_start x N /
# tool_end x N stream is genuinely ambiguous without a correlating id: the
# consumer has no way to tell which tool_end belongs to which tool_start.
# These tests drive run_claude with real stream-json shapes (a `tool_use`
# content block on an `assistant` event, a `tool_result` block on a `user`
# event) and assert the emitted TurnEvent payloads carry the id end to end.

def _tool_use_line(session_id: str, tool_use_id: str, name: str, tool_input: dict) -> str:
    return json.dumps({
        "type": "assistant", "session_id": session_id,
        "message": {"content": [
            {"type": "tool_use", "id": tool_use_id, "name": name, "input": tool_input},
        ]},
    }) + "\n"


def _tool_result_line(session_id: str, tool_use_id: str, content, is_error: bool = False) -> str:
    return json.dumps({
        "type": "user", "session_id": session_id,
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error},
        ]},
    }) + "\n"


def test_run_claude_tool_start_carries_id_and_input(cloud_runner, monkeypatch, tmp_path):
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}) + "\n",
        _tool_use_line("s1", "call-1", "Bash", {"command": "ls"}),
        json.dumps({"type": "result", "session_id": "s1", "result": "done", "is_error": False}) + "\n",
    ]
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines, returncode=0))
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    events = []
    cloud_runner.run_claude("hi", "turn-tool-1", lambda batch: events.extend(batch), cwd=tmp_path)

    starts = [e for e in events if e["kind"] == "tool_start"]
    assert len(starts) == 1
    assert starts[0]["payload"]["id"] == "call-1"
    assert starts[0]["payload"]["name"] == "Bash"
    assert starts[0]["payload"]["input"] == {"command": "ls"}


def test_run_claude_tool_end_carries_matching_id_is_error_and_content(cloud_runner, monkeypatch, tmp_path):
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}) + "\n",
        _tool_use_line("s1", "call-1", "Bash", {"command": "false"}),
        _tool_result_line("s1", "call-1", "boom", is_error=True),
        json.dumps({"type": "result", "session_id": "s1", "result": "done", "is_error": False}) + "\n",
    ]
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines, returncode=0))
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    events = []
    cloud_runner.run_claude("hi", "turn-tool-2", lambda batch: events.extend(batch), cwd=tmp_path)

    ends = [e for e in events if e["kind"] == "tool_end"]
    assert len(ends) == 1
    assert ends[0]["payload"]["tool_use_id"] == "call-1"
    assert ends[0]["payload"]["is_error"] is True
    assert ends[0]["payload"]["content"] == "boom"


def test_run_claude_parallel_tool_calls_each_keep_their_own_id(cloud_runner, monkeypatch, tmp_path):
    """The case that motivates this feature: two tool calls overlap (both
    tool_use blocks land before either tool_result), and their results come
    back out of order. Without ids there is no way to tell which result goes
    with which call — this asserts the ids survive the whole event pipeline
    so a downstream consumer CAN pair them correctly."""
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}) + "\n",
        _tool_use_line("s1", "call-a", "Bash", {"command": "sleep 10"}),
        _tool_use_line("s1", "call-b", "Bash", {"command": "sleep 1"}),  # SAME tool name as call-a
        _tool_result_line("s1", "call-b", "b done"),  # finishes first
        _tool_result_line("s1", "call-a", "a done"),
        json.dumps({"type": "result", "session_id": "s1", "result": "done", "is_error": False}) + "\n",
    ]
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines, returncode=0))
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    events = []
    cloud_runner.run_claude("hi", "turn-tool-3", lambda batch: events.extend(batch), cwd=tmp_path)

    starts = [e for e in events if e["kind"] == "tool_start"]
    ends = [e for e in events if e["kind"] == "tool_end"]
    assert [s["payload"]["id"] for s in starts] == ["call-a", "call-b"]
    # Both calls share a name — id is the ONLY thing that disambiguates them.
    assert {s["payload"]["name"] for s in starts} == {"Bash"}
    # Results arrive out of order (b before a); ids must reflect that, not
    # stream position, so a consumer can still recover which result is whose.
    assert [e["payload"]["tool_use_id"] for e in ends] == ["call-b", "call-a"]


def test_run_claude_clean_turn_without_result_event_is_not_killed_or_marked_failed(
    cloud_runner, monkeypatch, tmp_path,
):
    """review N4: the regression's exact precondition — claude ends its
    stdout stream (no more stream-json lines, i.e. the loop reaches EOF)
    WITHOUT ever emitting a `result` event, then exits 0 (e.g. real `claude`
    doing a little housekeeping — closing out its own transcript file, the
    very file I1/C2's --resume depends on — after its last visible line).
    An unconditional kill()-before-wait() at EOF would SIGKILL a process
    that was already exiting cleanly, flipping this turn's outcome to a
    stderr-tail failure even though nothing went wrong. Must stay ok=True,
    and kill() must never be called for this shape."""
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "sess-clean"}) + "\n",
        json.dumps({
            "type": "assistant", "session_id": "sess-clean",
            "message": {"content": [{"type": "text", "text": "all done"}]},
        }) + "\n",
        # No `result` line — the loop still reaches EOF (proc.stdout is
        # exhausted) and the process is about to exit 0 on its own.
    ]
    fake_proc = _FakeProc(lines, returncode=0)
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: fake_proc)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    ok, _text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-clean-no-result", lambda batch: None, cwd=tmp_path,
    )

    assert fake_proc.killed is False
    assert ok is True
    assert cli_session_id == "sess-clean"


def test_run_claude_transcript_failure_does_not_fail_turn(cloud_runner, monkeypatch, tmp_path):
    lines = _stream_json_lines("sess-2", "ok")
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines))

    def boom(*_a, **_k):
        raise RuntimeError("network is down")

    monkeypatch.setattr(cloud_runner, "_api", boom)
    # A raising _api lands in the retry loop, which sleeps
    # TRANSCRIPT_POST_RETRY_SLEEP_SECONDS (1.0s) between each of its 3 attempts.
    # Nothing here asserts on elapsed time, so that was 2s of dead wall-clock —
    # the slowest single test in the repo. Same idiom as the retry tests above.
    monkeypatch.setattr(cloud_runner.time, "sleep", lambda *_a: None)
    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-xyz", lambda batch: None, cwd=tmp_path,
    )
    assert ok is True
    assert cli_session_id == "sess-2"


def test_run_claude_no_resume_target_never_invokes_resume(cloud_runner, monkeypatch, tmp_path):
    """No staged transcript for the given (cwd, session_id) -> claude is never
    even invoked with --resume; it goes straight to a fresh spawn in ONE
    subprocess call, not a wasted resume-then-fallback round trip."""
    monkeypatch.setattr(cloud_runner, "CLAUDE_PROJECTS_HOME", tmp_path / "nothing-here")
    fresh_lines = _stream_json_lines("brand-new", "fresh")
    popen_calls = []

    def fake_popen(cmd, **_kwargs):
        popen_calls.append(cmd)
        return _FakeProc(fresh_lines, returncode=0)

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-noresume", lambda batch: None, cwd=tmp_path / "work",
        resume_session_id="never-existed",
    )
    assert len(popen_calls) == 1
    assert "--resume" not in popen_calls[0]
    assert ok is True
    assert cli_session_id == "brand-new"


def test_run_claude_resume_fallback_to_fresh_spawn(cloud_runner, monkeypatch, tmp_path):
    """A staged (existing) --resume target that STILL yields NOTHING (no
    lines, non-zero exit) retries once as a fresh spawn, dropping --resume
    from argv the second time."""
    cwd = tmp_path / "work"
    _stage_resume_target(cloud_runner, monkeypatch, tmp_path, cwd, "stale-session-id")
    fresh_lines = _stream_json_lines("brand-new-session", "fresh reply")
    popen_calls: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        popen_calls.append(cmd)
        if "--resume" in cmd:
            return _FakeProc([], returncode=1)  # resume target gone: nothing emitted
        return _FakeProc(fresh_lines, returncode=0)

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-resume", lambda batch: None, cwd=cwd,
        resume_session_id="stale-session-id",
    )

    assert len(popen_calls) == 2
    assert "--resume" in popen_calls[0]
    assert "--resume" not in popen_calls[1]
    assert ok is True
    assert cli_session_id == "brand-new-session"


def test_run_claude_genuine_failure_after_output_does_not_retry(cloud_runner, monkeypatch, tmp_path):
    """A resumed session that DID produce output before failing must not be
    silently retried fresh — that would duplicate work under a new session."""
    cwd = tmp_path / "work"
    _stage_resume_target(cloud_runner, monkeypatch, tmp_path, cwd, "stale-session-id")
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "resumed-1"}) + "\n",
        json.dumps({"type": "result", "session_id": "resumed-1", "result": "", "is_error": True}) + "\n",
    ]
    popen_calls = []

    def fake_popen(cmd, **_kwargs):
        popen_calls.append(cmd)
        return _FakeProc(lines, returncode=1)

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {}))

    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-genuine-fail", lambda batch: None, cwd=cwd,
        resume_session_id="stale-session-id",
    )

    assert len(popen_calls) == 1  # no fallback retry
    assert ok is False
    assert cli_session_id == "resumed-1"


@LOCK_REGRESSION_TIMEOUT
def test_run_claude_production_batching_crosses_flush_threshold(cloud_runner, monkeypatch, tmp_path):
    """Drives run_claude's OWN byte-threshold flush logic (not just the pure
    _chunk_transcript_lines helper) — review coverage gap: feed enough bytes
    to cross TRANSCRIPT_FLUSH_BYTES twice mid-stream and assert more than one
    transcript POST happened, with the full content preserved across them."""
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_BYTES", 200)
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_SECONDS", 999)  # isolate the byte trigger
    big_text = "z" * 100
    lines = []
    for i in range(6):
        lines.append(json.dumps({
            "type": "assistant", "session_id": "sess-batch",
            "message": {"content": [{"type": "text", "text": f"{big_text}-{i}"}]},
        }) + "\n")
    lines.append(json.dumps({"type": "result", "session_id": "sess-batch", "result": "done", "is_error": False}) + "\n")

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines))
    transcript_calls = []

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            transcript_calls.append(body)
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)
    ok, _text, _sid = cloud_runner.run_claude(
        "hi", "turn-batching", lambda batch: None, cwd=tmp_path,
    )
    assert ok is True
    assert len(transcript_calls) > 1, "expected the byte threshold to trigger more than one flush"
    shipped = [line for call in transcript_calls for line in call["lines"]]
    assert shipped == [line.strip() for line in lines]


@LOCK_REGRESSION_TIMEOUT
def test_run_claude_periodic_flush_fires_during_a_quiet_stdout(cloud_runner, monkeypatch, tmp_path):
    """review I2: the byte/size flush only runs when a NEW line arrives, so a
    long-quiet stdout (a multi-minute tool call) must not sit on unflushed
    lines until the process exits. Uses a short TRANSCRIPT_FLUSH_SECONDS and a
    slow-yielding fake stdout so the background flush thread gets a real
    chance to fire mid-turn."""
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_SECONDS", 0.05)
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_BYTES", 10 ** 9)  # isolate the timer trigger

    first_line = json.dumps({"type": "system", "subtype": "init", "session_id": "sess-slow"}) + "\n"
    second_line = json.dumps(
        {"type": "result", "session_id": "sess-slow", "result": "done", "is_error": False}
    ) + "\n"

    class _SlowFakeProc:
        def __init__(self):
            self.returncode = 0

        @property
        def stdout(self):
            yield first_line
            time.sleep(0.3)  # generous vs. the 0.05s flush interval above
            yield second_line

        def wait(self):
            return self.returncode

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _SlowFakeProc())
    transcript_calls = []
    lock = threading.Lock()

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            with lock:
                transcript_calls.append(body)
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)
    ok, _text, _sid = cloud_runner.run_claude(
        "hi", "turn-slow", lambda batch: None, cwd=tmp_path,
    )
    assert ok is True
    # The first line must have been flushed by the PERIODIC thread while the
    # loop was still blocked waiting for the second line — i.e. more than one
    # POST happened, not just the single final flush.
    assert len(transcript_calls) >= 2


class _HangingFakeProc:
    """Simulates claude STILL ALIVE and blocked on a full, undrained stdout
    pipe at the moment the read loop exits early via an exception (review
    N1's exact scenario) — `_FakeProc`'s plain list-iterator stdout cannot
    represent this, because iterating it to exhaustion is what "the loop
    reached EOF" means; this fake is deliberately never exhausted.

    Rather than literally hanging (which would hang the test suite on a
    regression), `wait()` FAILS THE TEST LOUDLY if called before the process
    was killed/its stdout closed, or without a bounded timeout — the two
    preconditions the fix must establish. That makes this test deterministic
    AND diagnostic: run against the pre-fix code (bare `proc.wait()`, no
    kill, no timeout), it fails immediately with an assertion naming exactly
    what's missing, instead of hanging pytest.
    """

    def __init__(self, lines):
        self._iter = iter(lines)
        self.returncode = None
        self.killed = False
        self.stdout_closed = False

    @property
    def stdout(self):
        return self  # so both `for line in proc.stdout` and `proc.stdout.close()` work

    def __iter__(self):
        return self._iter

    def close(self):
        self.stdout_closed = True

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout=None):
        if not (self.killed or self.stdout_closed):
            raise AssertionError(
                "wait() called on a still-alive/still-piped process — this is exactly "
                "the pipe-deadlock regression (review N1): kill/close must happen BEFORE wait()"
            )
        if timeout is None:
            raise AssertionError(
                "wait() called with no timeout — an unbounded wait can hang the runner forever"
            )
        return self.returncode if self.returncode is not None else 0


@LOCK_REGRESSION_TIMEOUT
def test_run_claude_finally_reaps_safely_on_genuine_mid_loop_exception(
    cloud_runner, monkeypatch, tmp_path,
):
    """review N1 (and the rewrite of the old, misnamed I3 test): the raise must
    happen while claude is STILL RUNNING and stdout is STILL UNDRAINED — more
    than TRANSCRIPT batch-worth of events queued so `flush()` fires INSIDE the
    loop (not just in the `finally`), and the underlying iterator still has
    unconsumed lines when it raises, proving the loop genuinely exited early.
    """
    # 11 tool_use events: the 10th triggers the in-loop `flush()` (batch >= 10),
    # which is where `emit` raises — with a further (unconsumed) line still
    # queued behind it in the fake's iterator.
    lines = [json.dumps({"type": "system", "subtype": "init", "session_id": "sess-crash"}) + "\n"]
    for i in range(11):
        lines.append(json.dumps({
            "type": "assistant", "session_id": "sess-crash",
            "message": {"content": [{"type": "tool_use", "name": f"Bash{i}"}]},
        }) + "\n")
    fake_proc = _HangingFakeProc(lines)
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: fake_proc)

    transcript_calls = []

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            transcript_calls.append(body)
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)

    emitted = []

    def crashing_emit(batch):
        emitted.append(batch)
        raise RuntimeError("socket dropped")

    ok, text, cli_session_id = cloud_runner.run_claude(
        "hi", "turn-crash", crashing_emit, cwd=tmp_path,
    )

    # The crash genuinely happened mid-loop: at least one line was still
    # unconsumed in the fake's stdout iterator when `emit` raised — proving
    # early exit, not a full drain (the defect the old, misnamed test missed).
    remaining = list(fake_proc._iter)
    assert len(remaining) > 0, "loop must exit before exhausting stdout to be a genuine mid-loop case"
    assert len(emitted) == 1  # flush() ran exactly once, from inside the loop
    # The fix's contract, proven via _HangingFakeProc's own assertions: kill()
    # or stdout.close() happened, and wait() was given a bounded timeout —
    # otherwise the fake itself would have raised inside run_claude and this
    # call would have propagated an AssertionError instead of returning.
    assert fake_proc.killed or fake_proc.stdout_closed
    assert ok is False
    assert "socket dropped" in text
    assert cli_session_id == "sess-crash"  # captured before the crash, not lost
    # Whatever WAS buffered before the crash made it to the transcript, in
    # order, as an exact PREFIX of the full stream (the trailing lines never
    # read off stdout are correctly absent — this loop crashed, it didn't
    # invent content it never saw).
    shipped = [line for call in transcript_calls for line in call["lines"]]
    all_stripped = [line.strip() for line in lines]
    assert shipped, "the finally's flush_transcript() must have shipped something"
    assert shipped == all_stripped[: len(shipped)]
    assert len(shipped) < len(all_stripped), "some lines must remain unshipped — a genuine early exit"


# ── genuine concurrency tests (review: "two real concurrency tests over ─────
# thirteen structural ones") ─────────────────────────────────────────────────

@LOCK_REGRESSION_TIMEOUT
def test_run_claude_concurrent_flushes_never_reorder_duplicate_or_drop(cloud_runner, monkeypatch, tmp_path):
    """Drives the READ LOOP's own byte-triggered flush and the PERIODIC
    background thread's flush against each other for real: a tiny
    TRANSCRIPT_FLUSH_SECONDS makes the periodic thread fire almost
    continuously while a fast-yielding fake stdout keeps crossing the byte
    threshold too, so both producers of flush_transcript() genuinely race for
    the same buffer across ~40 lines. Asserts the property the locking is
    FOR: every line reaches the server in original order, exactly once, and
    batch_ids are unique (no accidental re-post) with the seq component
    strictly increasing across the whole run — i.e. no reorder, no
    duplication, no loss, even though two threads are contending for the
    buffer and the post-serialization lock throughout."""
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_SECONDS", 0.01)
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_BYTES", 200)  # small: forces many flushes

    n = 40
    lines = [
        json.dumps({
            "type": "assistant", "session_id": "sess-race",
            "message": {"content": [{"type": "text", "text": f"line-{i:03d}-" + ("x" * 30)}]},
        }) + "\n"
        for i in range(n)
    ]
    lines.append(json.dumps({"type": "result", "session_id": "sess-race", "result": "done", "is_error": False}) + "\n")

    class _RealisticSlowStdout:
        """A real generator (unlike a bare list) so the periodic thread gets
        genuine wall-clock windows to race against the read loop — a tiny
        sleep per line lets the 0.01s periodic timer fire multiple times
        while lines are still arriving, without making the test slow."""
        def __init__(self, src):
            self._src = src

        def __iter__(self):
            for line in self._src:
                time.sleep(0.002)
                yield line

    class _FakeProcRealistic:
        def __init__(self, src):
            self.stdout = _RealisticSlowStdout(src)
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProcRealistic(lines))

    transcript_calls = []
    calls_lock = threading.Lock()

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            # Jitter (review N6): without this, the fake server returns so
            # fast that the window between seq-allocation and the call being
            # RECORDED is nanoseconds — a real reorder essentially never
            # materializes even with transcript_post_lock deleted entirely
            # (verified: that mutant passed this test 5/5 before this jitter
            # was added). Delaying every other (odd-seq) call gives a missing
            # lock a real chance to let a later, even-seq call's POST land
            # and get recorded FIRST — turning "no lock" into an actually
            # observable, not just theoretical, failure.
            seq = int(body["batch_id"].split(":")[2])
            if seq % 2:
                time.sleep(0.02)
            with calls_lock:
                transcript_calls.append(body)
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)

    ok, _text, _sid = cloud_runner.run_claude(
        "hi", "turn-race", lambda batch: None, cwd=tmp_path,
    )
    assert ok is True

    # No loss, no reorder, no duplication: the concatenation of every batch's
    # lines, IN THE ORDER THE FAKE SERVER RECEIVED THEM, must equal the
    # original stream exactly.
    shipped = [line for call in transcript_calls for line in call["lines"]]
    assert shipped == [line.strip() for line in lines]

    # batch_ids: all unique (no duplicate posts), all sharing one attempt id,
    # and seq strictly increasing in RECEIPT order (proves posts landed in
    # swap order despite two threads producing them).
    batch_ids = [call["batch_id"] for call in transcript_calls]
    assert len(batch_ids) == len(set(batch_ids)), "a batch_id repeated — duplicate/racy post"
    parsed = [bid.split(":") for bid in batch_ids]
    assert len({p[1] for p in parsed}) == 1, "attempt id must be stable across the whole run"
    seqs = [int(p[2]) for p in parsed]
    assert seqs == sorted(seqs) == list(range(1, len(seqs) + 1)), "seq must be gap-free and in receipt order"
    assert len(transcript_calls) > 1, "expected genuine contention to produce more than one flush"


@LOCK_REGRESSION_TIMEOUT
def test_run_claude_append_not_blocked_by_a_slow_transcript_post(cloud_runner, monkeypatch, tmp_path):
    """review N2 (hardened per round-2 N7): before the fix, every per-line
    append held `transcript_lock` for the ENTIRE duration of a flush's
    network POST (including retries). This drives a slow POST specifically
    from the PERIODIC thread while the read loop keeps consuming fresh lines
    on the main thread.

    Asserts STRUCTURALLY rather than on total elapsed wall-clock time (a
    round-2 finding: a 0.43-0.44s vs. 0.5s bound is only ~13% headroom, thin
    enough to flake on a loaded/shared CI runner): records the timestamp each
    line is CONSUMED off stdout, and requires the LAST one to land before the
    slow POST returns. If per-line appends were blocked behind the in-flight
    POST, no further line could be consumed until it finished, so the last
    line's timestamp would fall AFTER the POST's return — this cannot flake
    on system load the way a total-duration bound can, because it compares
    two events on the SAME timeline rather than an absolute duration against
    a fixed constant.
    """
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_SECONDS", 0.02)
    monkeypatch.setattr(cloud_runner, "TRANSCRIPT_FLUSH_BYTES", 10**9)  # never byte-trigger; isolate the timer

    SLOW_POST_SECONDS = 0.4
    LINE_DELAY_SECONDS = 0.01
    N_LINES = 20  # ~0.2s of line-feeding if unblocked; << SLOW_POST_SECONDS

    lines = [
        json.dumps({
            "type": "assistant", "session_id": "sess-slow-post",
            "message": {"content": [{"type": "text", "text": f"l{i}"}]},
        }) + "\n"
        for i in range(N_LINES)
    ]
    lines.append(json.dumps(
        {"type": "result", "session_id": "sess-slow-post", "result": "done", "is_error": False}
    ) + "\n")

    line_consumed_at: list[float] = []

    class _SlowLineStdout:
        def __iter__(self):
            for line in lines:
                time.sleep(LINE_DELAY_SECONDS)
                line_consumed_at.append(time.monotonic())
                yield line

    class _FakeProcSlowLines:
        def __init__(self):
            self.stdout = _SlowLineStdout()
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProcSlowLines())

    first_post_started = threading.Event()
    post_finished_at: list[float] = []
    call_count = [0]
    calls_lock = threading.Lock()

    def fake_api(method, path, body=None):
        if path.endswith("/transcript"):
            with calls_lock:
                call_count[0] += 1
                is_first = call_count[0] == 1
            if is_first:
                first_post_started.set()
                time.sleep(SLOW_POST_SECONDS)  # simulate a slow/struggling canopy-web
                post_finished_at.append(time.monotonic())
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(cloud_runner, "_api", fake_api)

    ok, _text, _sid = cloud_runner.run_claude(
        "hi", "turn-slow-post", lambda batch: None, cwd=tmp_path,
    )

    assert ok is True
    assert first_post_started.is_set(), "the periodic flush never fired a POST to slow down"
    assert post_finished_at, "the slow POST never returned"
    assert line_consumed_at, "no lines were consumed"
    assert line_consumed_at[-1] < post_finished_at[0], (
        "the LAST line was only consumed AFTER the slow POST returned — "
        "the read loop looks blocked behind it (review N2)"
    )


# ── concurrent turn execution ──────────────────────
#
# The claim loop must not block inside run_claude() until `claude -p` exits, or a
# box serving five agents drains their turns one at a time. These tests pin that.


def _reset_turns(cloud_runner):
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT.clear()


def test_start_turn_returns_immediately_while_the_turn_runs(cloud_runner, monkeypatch):
    """THE regression: dispatch must not block. A turn that takes a second to
    finish must not hold the claim loop for that second."""
    _reset_turns(cloud_runner)
    running = threading.Event()
    release = threading.Event()

    def slow_run_claude(*a, **k):
        running.set()
        release.wait(timeout=30)
        return True, "done", ""

    monkeypatch.setattr(cloud_runner, "run_claude", slow_run_claude)
    monkeypatch.setattr(cloud_runner, "_turn_cwd", lambda *a, **k: "/tmp")
    monkeypatch.setattr(cloud_runner, "_start_lease_renewal", lambda *a, **k: threading.Event())
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, None))

    t0 = time.monotonic()
    assert cloud_runner._start_turn("r1", {"id": "turn-aaaa"}) is True
    elapsed = time.monotonic() - t0

    assert elapsed < 15, f"dispatch blocked for {elapsed:.2f}s"
    assert running.wait(timeout=5), "worker never started"
    assert "turn-aaaa" in cloud_runner._in_flight_ids()
    release.set()
    for _ in range(100):
        if not cloud_runner._in_flight_ids():
            break
        time.sleep(0.02)
    assert cloud_runner._in_flight_ids() == [], "turn never cleared from in-flight"


def test_turns_run_concurrently_up_to_the_cap(cloud_runner, monkeypatch):
    _reset_turns(cloud_runner)
    monkeypatch.setattr(cloud_runner, "MAX_CONCURRENT_TURNS", 3)
    release = threading.Event()
    monkeypatch.setattr(cloud_runner, "run_claude",
                        lambda *a, **k: (release.wait(timeout=5), "x", ""))
    monkeypatch.setattr(cloud_runner, "_turn_cwd", lambda *a, **k: "/tmp")
    monkeypatch.setattr(cloud_runner, "_start_lease_renewal", lambda *a, **k: threading.Event())
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, None))

    started = [cloud_runner._start_turn("r1", {"id": f"turn-{i}"}) for i in range(5)]
    assert started == [True, True, True, False, False], "cap not enforced"
    assert len(cloud_runner._in_flight_ids()) == 3
    release.set()


def test_a_crashing_worker_never_takes_down_the_runner(cloud_runner, monkeypatch):
    """A worker thread that raises must clear itself from in-flight, or the cap
    leaks until the runner can never claim again."""
    _reset_turns(cloud_runner)
    monkeypatch.setattr(cloud_runner, "_turn_cwd",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, None))

    assert cloud_runner._start_turn("r1", {"id": "turn-bad"}) is True
    for _ in range(100):
        if not cloud_runner._in_flight_ids():
            break
        time.sleep(0.02)
    assert cloud_runner._in_flight_ids() == [], "crashed worker leaked its slot"


def test_heartbeat_reports_every_in_flight_turn(cloud_runner, monkeypatch):
    """With concurrency, reporting only the newest turn lets the others' leases
    expire mid-run."""
    _reset_turns(cloud_runner)
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT.update({"turn-b": None, "turn-a": None})
    assert cloud_runner._in_flight_ids() == ["turn-a", "turn-b"]


def test_transcript_rows_are_skipped_for_a_non_session_turn(cloud_runner, monkeypatch):
    """An agent or project turn has no canopy Session to stream into."""
    calls = []
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: calls.append(a) or (200, None))
    cloud_runner._ship_transcript_rows("r1", {"id": "t1", "target": "agent:ace"}, "/tmp", "sess")
    assert calls == []


def test_a_missing_transcript_core_never_fails_the_turn(cloud_runner, monkeypatch):
    """The rows are re-derivable from disk, so an unavailable core costs
    freshness, never history — and must not raise into the worker."""
    monkeypatch.setattr(cloud_runner, "_transcript_core", lambda: None)
    monkeypatch.setattr(cloud_runner, "_chat_session_id", lambda turn: "sess-1")
    cloud_runner._ship_transcript_rows("r1", {"id": "t1"}, "/tmp", "sess")  # must not raise


def test_the_rows_name_the_transcript_they_index(cloud_runner, monkeypatch):
    """A confined turn is a fresh Claude session each time: without its id the next
    turn's rows (ordinal 0 again) would land on the last one's and be dropped."""
    calls = []

    class _Core:
        @staticmethod
        def resolve_cli_transcript(cwd, sid, claude_home=None):
            return "/tmp/t.jsonl"

        @staticmethod
        def read_records(path):
            return []

        @staticmethod
        def conversational_messages(records, last, record_offset=0):
            return [{"index": 0}]

        @staticmethod
        def chunk_rows(events):
            return [events]

        @staticmethod
        def stream_event(row):
            return {"kind": "assistant", "index": row["index"], "payload": {}}

    monkeypatch.setattr(cloud_runner, "_transcript_core", lambda: _Core)
    monkeypatch.setattr(cloud_runner, "_chat_session_id", lambda turn: "sess-1")
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: calls.append(a) or (200, None))
    cloud_runner._ship_transcript_rows("r1", {"id": "t1"}, "/tmp", "cli-abc")
    [(_method, _path, body)] = calls
    assert body["transcript_id"] == "cli-abc" and body["session_id"] == "sess-1"


class TestInheritedSessionMarkers:
    """A `claude` this runner spawns must not think it is a CHILD of a Claude
    session that happens to have started the runner.

    A claude spawned from inside a Claude Code session comes
    up in the parent's permission mode (`auto`, self-approving) and reported
    "Transcript saving is off — inherited CLAUDE_CODE_CHILD_SESSION marker".
    The transcript is canopy's durable record, so that turn would have run,
    finished, reported success, and left nothing behind.
    """

    def test_session_markers_are_stripped(self, cloud_runner, monkeypatch):
        for marker in cloud_runner.INHERITED_SESSION_MARKERS:
            monkeypatch.setenv(marker, "inherited")
        env = cloud_runner._agent_env(None)
        for marker in cloud_runner.INHERITED_SESSION_MARKERS:
            assert marker not in env, marker

    def test_the_oauth_token_survives(self, cloud_runner, monkeypatch):
        """The one that must NOT be stripped. `claude` authenticates with it, so
        a blanket CLAUDE_CODE* strip — the obvious-looking version of this fix —
        silently breaks every turn on the box."""
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "secret-token")
        monkeypatch.setenv("CLAUDECODE", "1")
        env = cloud_runner._agent_env(None)
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "secret-token"
        assert "CLAUDECODE" not in env

    def test_ordinary_environment_is_untouched(self, cloud_runner, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin")
        monkeypatch.setenv("CANOPY_TOKEN", "pat")
        env = cloud_runner._agent_env(None)
        assert env["PATH"] == "/usr/bin"
        # Never the box's own canopy credential: a repo turn here may be anyone's.
        assert "CANOPY_TOKEN" not in env

    def test_an_agents_own_env_still_layers_on_top(self, cloud_runner, monkeypatch, tmp_path):
        """Stripping must not disturb the per-agent identity load — that file is
        what makes an agent use its OWN PAT instead of the runner's."""
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setattr(cloud_runner.pathlib.Path, "home", classmethod(lambda cls: tmp_path))
        agent_dir = tmp_path / ".echo"
        agent_dir.mkdir()
        (agent_dir / ".env").write_text("CANOPY_WEB_PAT=agent-pat\n")
        env = cloud_runner._agent_env("echo")
        assert env["CANOPY_WEB_PAT"] == "agent-pat"
        assert "CLAUDECODE" not in env


# --- exposing the in-repo packages (canopy_transcript / canopy_acp) ----------
# They are not `uv pip install --system`'d, which cannot work on this AMI:
# Ubuntu 24.04's system Python is PEP 668 externally-managed (uv refuses) and
# the box has no pip for the fallback. A swallowed failure would leave
# canopy_transcript never importable and every session turn the cloud runner
# executes writing zero durable rows.


def _fake_pkg(tmp_path, name):
    pkg = tmp_path / "packages" / name
    (pkg / name).mkdir(parents=True)
    (pkg / name / "__init__.py").write_text("")
    return pkg


def test_expose_repo_package_puts_the_clone_on_sys_path(cloud_runner, tmp_path, monkeypatch):
    pkg = _fake_pkg(tmp_path, "canopy_transcript")
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))
    cloud_runner._expose_repo_package(tmp_path, "canopy_transcript", "transcript rows")
    assert str(pkg) in cloud_runner.sys.path
    # and it must actually be importable from there — the whole point
    assert (pkg / "canopy_transcript" / "__init__.py").exists()


def test_expose_repo_package_never_shells_out(cloud_runner, tmp_path, monkeypatch):
    # No installer means no PEP 668 to trip over, and no 180s subprocess on a
    # boot path. If this ever regresses to shelling out, this fails loudly.
    _fake_pkg(tmp_path, "canopy_transcript")
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))

    def _boom(*a, **kw):
        raise AssertionError("bootstrap must not shell out to an installer")

    monkeypatch.setattr(cloud_runner.subprocess, "run", _boom)
    cloud_runner._expose_repo_package(tmp_path, "canopy_transcript", "transcript rows")


def test_expose_repo_package_is_idempotent(cloud_runner, tmp_path, monkeypatch):
    # canopy-fetch-env re-runs on every service start; a restart loop must not
    # grow sys.path without bound.
    pkg = _fake_pkg(tmp_path, "canopy_acp")
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))
    for _ in range(3):
        cloud_runner._expose_repo_package(tmp_path, "canopy_acp", "the ACP executor")
    assert cloud_runner.sys.path.count(str(pkg)) == 1


def test_expose_repo_package_missing_from_clone_degrades(cloud_runner, tmp_path, monkeypatch):
    # A partial clone must disable the named feature, not raise on a boot path.
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))
    before = list(cloud_runner.sys.path)
    cloud_runner._expose_repo_package(tmp_path, "canopy_transcript", "transcript rows")
    assert cloud_runner.sys.path == before


def test_expose_repo_package_rejects_a_bare_project_dir(cloud_runner, tmp_path, monkeypatch):
    # packages/<name>/ exists but packages/<name>/<name>/ does not — a checkout
    # that would put an unimportable path on sys.path and fail later, at import,
    # far from the cause.
    (tmp_path / "packages" / "canopy_transcript").mkdir(parents=True)
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))
    before = list(cloud_runner.sys.path)
    cloud_runner._expose_repo_package(tmp_path, "canopy_transcript", "transcript rows")
    assert cloud_runner.sys.path == before


def test_install_transcript_core_finds_canopy_acp_beside_the_runners(
    cloud_runner, tmp_path, monkeypatch
):
    # canopy_acp lives at runner/canopy_acp in the repo, not packages/ — the
    # bootstrap looked in packages/ and disabled the ACP executor on every boot
    # which defeats the contract
    # that flipping RUNNER_EXECUTOR=acp is an env change + restart, no deploy.
    for parent, name in (("packages", "canopy_transcript"), ("runner", "canopy_acp")):
        pkg = tmp_path / parent / name
        (pkg / name).mkdir(parents=True)
        (pkg / name / "__init__.py").write_text("")
    monkeypatch.setattr(cloud_runner.sys, "path", list(cloud_runner.sys.path))
    monkeypatch.setattr(cloud_runner, "_install_acp_adapter", lambda: None)
    cloud_runner._install_transcript_core(tmp_path)
    assert str(tmp_path / "runner" / "canopy_acp") in cloud_runner.sys.path


# ── live session views: /streams + /backfills ───────────────────────────────
# The runner made a session's record durable at TURN END, which serves a
# conversation nobody is watching. Someone watching one saw the reduced
# TurnEvent stream during the turn and the real rows only after it finished.
# These cover the attach/tail/detach cycle that closes that.


class _FakeCore:
    """Stands in for canopy_transcript. Only the surface the runner uses."""

    # A Path, like the real `resolve_cli_transcript` returns — the runner reads
    # `.stem` off it to name the conversation these ordinals belong to.
    TRANSCRIPT = pathlib.Path("/fake/transcript.jsonl")

    def __init__(self, records=None, resolvable=True):
        self.records = records if records is not None else ["r0", "r1"]
        self.resolvable = resolvable
        self.resolved_with = []

    # -- paths --
    def resolve_cli_transcript(self, cwd, session_id, claude_home=None):
        self.resolved_with.append((str(cwd), session_id))
        return self.TRANSCRIPT if self.resolvable else None

    # -- rows --
    def end_index(self, n):
        return 1000 + n

    def conversational_messages(self, records, since, record_offset=0):
        return [
            {"role": "assistant", "index": 10 + i + record_offset, "text": str(r)}
            for i, r in enumerate(records)
        ]

    def row_payload(self, row):
        return {"text": row["text"]}

    def read_records(self, path):
        return self.records

    # The REAL implementations, not stubs. Both are pure and Django-free, and
    # they are precisely the two questions the laptop and the cloud box must
    # answer identically ("what does the server still need" and "how big may one
    # request be") — a hand-written fake here could agree with the test while the
    # box disagreed with the library it actually runs.
    from canopy_transcript import chunk_rows as _chunk_rows
    from canopy_transcript import rows_to_ship as _rows_to_ship

    chunk_rows = staticmethod(_chunk_rows)
    rows_to_ship = staticmethod(_rows_to_ship)
    # The wire shape of a row: real for the same reason — it is the one builder
    # both runners share, so a fake could hide a field one of them drops.
    from canopy_transcript import stream_event as _stream_event
    stream_event = staticmethod(_stream_event)

    class TailReader:
        def __init__(self, path):
            self.path = path
            self._batches = [["a", "b"]]

        def read_new(self):
            return self._batches.pop(0) if self._batches else []


def _wire(mod, monkeypatch, core, api):
    monkeypatch.setattr(mod, "_transcript_core", lambda: core)
    monkeypatch.setattr(mod, "_api", api)
    mod._STREAM_READERS.clear()


def test_stream_sync_attaches_and_ships_rows(cloud_runner, monkeypatch):
    core = _FakeCore()
    posted = []

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "sess-1", "session_key": "cli-9",
                                      "project": "", "last_index": 5}]}
        if method == "POST" and path.endswith("/session-stream"):
            posted.append(body)
            return 200, {"count": len(body["events"])}
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("runner-1")

    assert len(posted) == 1
    assert posted[0]["session_id"] == "sess-1"
    # seq MUST equal the composite transcript ordinal, or WS-derived seq:<n>
    # message ids collide across detaches/restarts.
    assert all(e["seq"] == e["index"] for e in posted[0]["events"])
    # Resolution is (deterministic cwd from the canopy session id, CLI session id
    # from the descriptor) — the cloud analogue of the laptop's project+task.
    cwd, cli = core.resolved_with[0]
    assert cwd.endswith("sessions/sess-1") and cli == "cli-9"


def _ship(cloud_runner, monkeypatch, core, descriptor):
    """Run one stream sync against `descriptor` and return the ordinals shipped.

    `transcript_id` defaults to the fake transcript's stem — "the markers in this
    descriptor are markers into the file the runner is about to read". Overriding
    it is how a caller says the server's rows came from a DIFFERENT conversation."""
    posted = []

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "s", "session_key": "k",
                                      "project": "",
                                      "transcript_id": core.TRANSCRIPT.stem,
                                      **descriptor}]}
        if method == "POST" and path.endswith("/session-stream"):
            posted.append(body)
            return 200, {"count": len(body["events"])}
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    return [e["index"] for b in posted for e in b["events"]]


def test_stream_sync_uses_server_marker_not_a_local_checkpoint(cloud_runner, monkeypatch):
    """Asserts the ROWS SHIPPED, not the argument passed downstream: the
    ship/skip decision moved into canopy_transcript.rows_to_ship so both runners
    share one answer. The fake's records are ordinals 10 and 11."""
    shipped = _ship(cloud_runner, monkeypatch, _FakeCore(),
                    {"first_index": 0, "last_index": 10})
    assert shipped == [11]


def test_stream_sync_with_no_marker_ships_the_whole_history(cloud_runner, monkeypatch):
    """Deliberately replaces "streams forward only". Forward-only on first sight
    is what left the server holding 16% of the fleet's transcript rows; the
    transcript is the durable source, so first sight is when to capture it."""
    shipped = _ship(cloud_runner, monkeypatch, _FakeCore(),
                    {"first_index": None, "last_index": None})
    assert shipped == [10, 11]


def test_stream_sync_ships_history_when_the_server_is_missing_the_head(cloud_runner, monkeypatch):
    """A max alone cannot express "you are missing the beginning", and rows only
    ever append above the high-water mark — so without `first_index` a session
    whose head was never captured could never repair itself."""
    shipped = _ship(cloud_runner, monkeypatch, _FakeCore(),
                    {"first_index": 11, "last_index": 11})
    assert shipped == [10, 11]


def test_stream_sync_discards_markers_from_another_transcript(cloud_runner, monkeypatch):
    """On the cloud box as on a laptop: a marker only licenses
    skipping when it names the file being read. A predecessor's high-water mark
    against a shorter successor suppresses the whole conversation, permanently."""
    shipped = _ship(cloud_runner, monkeypatch, _FakeCore(),
                    {"first_index": 0, "last_index": 9999,
                     "transcript_id": "a-previous-session"})
    assert shipped == [10, 11]


def test_stream_sync_drops_tailers_for_detached_sessions(cloud_runner, monkeypatch):
    core = _FakeCore()
    streams = [{"session_id": "s", "session_key": "k", "last_index": 1}]

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": streams}
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    assert "s" in cloud_runner._STREAM_READERS
    streams.clear()  # viewer detached
    cloud_runner._sync_session_streams("r")
    assert cloud_runner._STREAM_READERS == {}


def test_failed_post_drops_the_reader_so_the_next_tick_recatches(cloud_runner, monkeypatch):
    # No local offset checkpoint: an unshipped batch must not advance `count`,
    # or those rows are lost for good.
    core = _FakeCore()

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "s", "session_key": "k", "last_index": 1}]}
        if path.endswith("/session-stream"):
            return 500, None
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    assert cloud_runner._STREAM_READERS["s"]["reader"] is None
    assert cloud_runner._STREAM_READERS["s"]["count"] == 0


def test_stream_sync_follows_an_adopted_transcript_to_its_new_file(cloud_runner, monkeypatch):
    """An agent turn writes its transcript under the agent's clone; a chat reply
    into that session copies it into the chat's own cwd (_adopt_resume_transcript)
    and from then on appends THERE. Same CLI session id, so the same stem — the
    tailer must notice the PATH moved, or it keeps reading the abandoned copy and
    the viewer sees nothing until the turn-end ship."""
    clone_copy = pathlib.Path("/home/u/.claude/projects/-opt-agents-hal/k.jsonl")
    chat_copy = pathlib.Path("/home/u/.claude/projects/-tmp-sessions-s/k.jsonl")
    core = _FakeCore()
    core.TRANSCRIPT = clone_copy

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "s", "session_key": "k",
                                      "project": "hal", "last_index": None}]}
        return 200, {"count": len((body or {}).get("events") or [])}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    assert cloud_runner._STREAM_READERS["s"]["reader"].path == str(clone_copy)

    core.TRANSCRIPT = chat_copy  # the reply adopted it into its own cwd
    cloud_runner._sync_session_streams("r")
    assert cloud_runner._STREAM_READERS["s"]["reader"].path == str(chat_copy)


def test_stream_sync_skips_an_unresolvable_transcript(cloud_runner, monkeypatch):
    # Turn not spawned yet, or another box owns it — retry next tick, never crash.
    core = _FakeCore(resolvable=False)

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "s", "session_key": "k", "last_index": 1}]}
        raise AssertionError("must not post without a transcript")

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    assert cloud_runner._STREAM_READERS["s"]["reader"] is None


def test_backfill_ships_full_history(cloud_runner, monkeypatch):
    core = _FakeCore(records=["x", "y", "z"])
    posted = []

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/backfills"):
            return 200, {"backfills": [{"session_id": "s", "session_key": "k"}]}
        if method == "POST" and path.endswith("/session-backfill"):
            posted.append(body)
            return 200, {"written": len(body["messages"])}
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._drain_backfills("r")
    assert len(posted) == 1 and len(posted[0]["messages"]) == 3


def test_a_broken_session_does_not_stop_the_others(cloud_runner, monkeypatch):
    # One session's exception must not starve every other watcher on the box.
    core = _FakeCore()
    calls = {"n": 0}
    real_resolve = core.resolve_cli_transcript

    def flaky(cwd, session_id, claude_home=None):
        calls["n"] += 1
        if session_id == "bad":
            raise RuntimeError("boom")
        return real_resolve(cwd, session_id, claude_home=claude_home)

    core.resolve_cli_transcript = flaky
    posted = []

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [
                {"session_id": "s1", "session_key": "bad", "last_index": 1},
                {"session_id": "s2", "session_key": "good", "last_index": 1},
            ]}
        if path.endswith("/session-stream"):
            posted.append(body)
            return 200, {}
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._sync_session_streams("r")
    assert [p["session_id"] for p in posted] == ["s2"]


def test_sync_session_views_can_skip_backfills(cloud_runner, monkeypatch):
    # The fast stream clock must not drag a /backfills GET along with it.
    core = _FakeCore()
    paths = []

    def api(method, path, body=None):
        paths.append(path)
        if path.endswith("/streams"):
            return 200, {"streams": []}
        return 200, {"backfills": []}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._SYNC["supported"] = False  # a server without /sync: the drains
    cloud_runner._sync_session_views("r", with_backfills=False)
    assert not any(p.endswith("/backfills") for p in paths)
    paths.clear()
    cloud_runner._sync_session_views("r")
    assert any(p.endswith("/backfills") for p in paths)


def test_session_views_read_streams_and_backfills_from_sync(cloud_runner, monkeypatch):
    # With /sync in use, its answer is the stream list and carries the backfills:
    # the views make neither GET.
    core = _FakeCore()
    paths = []

    def api(method, path, body=None):
        paths.append(path)
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)
    cloud_runner._SYNC.update(supported=True, version=3, answer={"version": 3, "streams": []})
    cloud_runner._sync_session_views("r")
    assert not any(p.endswith(("/backfills", "/handoffs", "/streams")) for p in paths)


def test_session_views_survive_a_missing_transcript_core(cloud_runner, monkeypatch):
    # canopy_transcript unavailable => named degradation, not an exception on the
    # main loop.
    monkeypatch.setattr(cloud_runner, "_transcript_core", lambda: None)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not call the API without the transcript core")))
    cloud_runner._sync_session_views("r")


def test_a_failed_steady_state_post_does_not_advance_the_offset(cloud_runner, monkeypatch):
    """The row-losing branch. On attach a failure just leaves the reader unset,
    but in steady state `count` is the ONLY record of how far the tailer got —
    advancing it past a batch the server never accepted drops those rows for
    good, and nothing ever re-reads them (TailReader only returns NEW bytes)."""
    core = _FakeCore()
    ok = {"v": True}

    def api(method, path, body=None):
        if method == "GET" and path.endswith("/streams"):
            return 200, {"streams": [{"session_id": "s", "session_key": "k", "last_index": 1}]}
        if path.endswith("/session-stream"):
            return (200, {}) if ok["v"] else (500, None)
        return 200, {}

    _wire(cloud_runner, monkeypatch, core, api)

    # Tick 1: attach succeeds, tailer is live and has consumed 2 records.
    cloud_runner._sync_session_streams("r")
    st = cloud_runner._STREAM_READERS["s"]
    assert st["reader"] is not None and st["count"] == 2

    # Tick 2: a fresh batch arrives and the post fails.
    st["reader"]._batches = [["c", "d"]]
    ok["v"] = False
    cloud_runner._sync_session_streams("r")

    st = cloud_runner._STREAM_READERS["s"]
    assert st["reader"] is None, "a failed post must drop the tailer"
    assert st["count"] == 0, "count must not advance past records the server never took"


# ── the ACP adapter has to actually land on PATH ────────────────────────────
#
# Two faults, both already solved for `tsx`
# in bootstrap_agents.sh's ensure_plugin_runtime a few hundred lines away:
# a bare `npm install -g` cannot work as the service user (EACCES, exit 243),
# and the installer never asked whether the adapter was already there — so with
# one present at /usr/bin/claude-agent-acp it ran the doomed install and logged
# "the ACP executor will fall back to claude -p" on a boot that then ran every
# turn over ACP. A warning naming the wrong outcome sends the next debugger the
# opposite way.

def _acp_install(cloud_runner, monkeypatch, *, executor="acp", on_path=None,
                 has_node=True):
    runs: list = []
    logs: list = []
    which = {"claude-agent-acp": on_path,
             "node": "/usr/bin/node" if has_node else None,
             "npm": "/usr/bin/npm" if has_node else None}
    monkeypatch.setattr(cloud_runner, "RUNNER_EXECUTOR", executor)
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda n: which.get(n))
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logs.append(m))
    monkeypatch.setattr(cloud_runner.subprocess, "run",
                        lambda cmd, **kw: runs.append(cmd))
    cloud_runner._install_acp_adapter()
    return runs, logs


def test_an_adapter_already_on_path_is_left_alone(cloud_runner, monkeypatch):
    runs, logs = _acp_install(cloud_runner, monkeypatch,
                              on_path="/usr/bin/claude-agent-acp")
    assert runs == [], "reinstalled an adapter that was already installed"
    assert not any("fall back" in m for m in logs), (
        f"claimed a fallback that did not happen: {logs}")
    assert any("already present" in m for m in logs), logs


def test_the_install_targets_a_prefix_the_service_user_can_write(cloud_runner, monkeypatch):
    """A bare `npm install -g` is EACCES for the ubuntu service user."""
    runs, _ = _acp_install(cloud_runner, monkeypatch, on_path=None)
    assert len(runs) == 1, runs
    cmd = runs[0]
    assert "--prefix" in cmd, f"bare global install cannot work as this user: {cmd}"
    assert cmd[cmd.index("--prefix") + 1].endswith("/.local"), cmd
    assert cmd[-1].startswith(cloud_runner.ACP_ADAPTER_PACKAGE + "@"), f"unpinned install: {cmd}"


def test_the_synced_clones_pin_is_installed_not_the_one_imported_before_the_sync(
        cloud_runner, monkeypatch, tmp_path):
    import canopy_acp.client as client
    monkeypatch.setattr(client, "ADAPTER_VERSION", "1.0.0")   # imported before the sync
    monkeypatch.setattr(client, "installed_version", lambda _prefix: "1.0.0")
    monkeypatch.setattr(cloud_runner, "RUNNER_SRC_DIR", str(tmp_path))
    synced = tmp_path / "runner" / "canopy_acp" / "canopy_acp" / "client.py"
    synced.parent.mkdir(parents=True)
    synced.write_text('ADAPTER_VERSION = "1.0.1"\n')
    runs, logs = _acp_install(cloud_runner, monkeypatch, on_path="/usr/bin/claude-agent-acp")
    assert [r[-1] for r in runs] == [cloud_runner.ACP_ADAPTER_PACKAGE + "@1.0.1"]
    assert any("upgraded from 1.0.0" in m and "@1.0.1" in m for m in logs), logs


def test_nothing_is_installed_when_the_executor_is_not_acp(cloud_runner, monkeypatch):
    runs, _ = _acp_install(cloud_runner, monkeypatch, executor="cli", on_path=None)
    assert runs == []


def test_a_missing_node_degrades_without_attempting_npm(cloud_runner, monkeypatch):
    runs, logs = _acp_install(cloud_runner, monkeypatch, on_path=None, has_node=False)
    assert runs == []
    assert any("fall back" in m for m in logs), logs


# ── a running turn can be stopped ───────────────────────────────────────────
#
# A send during a running turn is queued as its own next turn rather than
# steered into the live one — canopy-web does not publish
# a `runner.interject` frame at all. `stop_turn` (the Escape equivalent) is the
# one live-turn control that remains.

class _FakeAgent:
    def __init__(self):
        self.cancels = 0
    def cancel(self):
        self.cancels += 1


def test_stop_cancels_the_live_session(cloud_runner):
    a = _FakeAgent()
    cloud_runner._acp_register("turn-4", a)
    try:
        assert cloud_runner.stop_turn("turn-4") is True
        assert a.cancels == 1
        cloud_runner._acp_unregister("turn-4")
        assert cloud_runner.stop_turn("turn-4") is False
    finally:
        cloud_runner._acp_unregister("turn-4")


def test_the_turn_unregisters_before_the_connection_closes(cloud_runner, monkeypatch, tmp_path):
    """Order matters: a stop/cancel arriving in the gap would reach a closed
    connection and raise inside the WS thread."""
    seen = {}

    class Agent:
        session_id = "acp-u"

        def __init__(self, cwd, env, on_update):
            pass

        def start(self):
            pass

        def new_session(self, timeout=None):
            seen["registered"] = cloud_runner._acp_agent_for("turn-u") is self
            return self.session_id

        def prompt(self, _p):
            return SimpleNamespace(result=lambda timeout=None: {"stopReason": "end_turn"})

        def cancel(self):
            pass

        def close(self):
            seen["at_close"] = cloud_runner._acp_agent_for("turn-u")

    class Reducer:
        assistant_text = "ok"
        rate_limit = None

        def apply(self, update):
            return None

        def reset_stream_state(self):
            pass

    monkeypatch.setattr(cloud_runner, "_acp_core",
                        lambda: SimpleNamespace(AcpAgent=Agent, UpdateReducer=Reducer))
    monkeypatch.setattr(cloud_runner, "_agent_env", lambda slug: {})
    ok, _, _ = cloud_runner.run_acp("hi", "turn-u", lambda e: None, cwd=tmp_path)
    assert ok and seen == {"registered": True, "at_close": None}


# ── the doorbell, answered ──────────────────────────────────────────────────
#
# This box had no inbox code at all, so canopy-web's `check_inbox` frame reached
# a runner that could not act on it. Invisible, because the LAPTOPS' 300s timer
# found the same mail minutes later — push looked slow rather than dead. The
# server said so:
#
#   gmail.push.missed x18 — "the 300s poll found mail that push never rang for"
#
# The credentials were never the gap (bootstrap runs step2_gog_config +
# canopy agent prepare per agent, and a live `gog gmail search` succeeds here);
# only the code was.

def test_the_inbox_reader_is_the_laptops_not_a_copy(cloud_runner):
    """DRY, pinned. A second implementation of the (thread, messageCount)
    idempotency key, the own-reply skip and the alarm coalescing would drift the
    way `encode_project_dir` already has — three files and a comment asking
    people to keep them in step."""
    import pathlib as _pl
    src = _pl.Path(cloud_runner.__file__).read_text()
    assert "from canopy_runner import inbox, inbox_due" in src, (
        "the cloud runner must IMPORT the shared reader, not reimplement it")
    # CODE only. The first version of this test scanned the whole file and
    # tripped on its own explanatory comments — a check that fails on prose
    # teaches people to delete the prose.
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.lstrip().startswith("#")
    )
    for reimplemented in ("messageCount", "def check_inbox", "gog gmail search"):
        assert reimplemented not in code, (
            f"{reimplemented!r} looks reimplemented here; it belongs to "
            "canopy_runner.inbox")


def test_the_shared_reader_is_exposed_off_the_clone(cloud_runner):
    import pathlib as _pl
    src = _pl.Path(cloud_runner.__file__).read_text()
    assert '_expose_repo_package(repo_dir, "canopy_runner"' in src


def test_the_mailbox_is_the_instances_from_canopy_not_the_repos(cloud_runner, tmp_path, monkeypatch):
    """The repo is the DEFINITION, shared by every instance, so
    its config/agent.json names one address for all of them. The instance's own
    mailbox (Agent.email) comes from canopy; the gog client from the clone."""
    for slug, email, client in (("ace", "ace@dimagi-ai.com", "canopy"),
                                ("ace-staging", "ace@dimagi-ai.com", "canopy"),
                                ("hal", "hal@dimagi-ai.com", "")):
        d = tmp_path / slug / "config"
        d.mkdir(parents=True)
        (d / "agent.json").write_text(f'{{"email": "{email}", "gog_client": "{client}"}}')
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(cloud_runner, "AGENT_SLUGS", "ace,ace-staging,hal,missing")
    monkeypatch.setattr(cloud_runner, "_INSTANCE_MAILBOX", {})
    canopy = {"ace": "ace@dimagi-ai.com", "ace-staging": "", "hal": "hal@dimagi-ai.com",
              "missing": "missing@dimagi-ai.com"}
    monkeypatch.setattr(cloud_runner, "_api", lambda m, path, b=None, **k:
                        (200, {"email": canopy[path.strip("/")]}))
    logged = []
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logged.append(m))

    boxes = cloud_runner._agent_mailboxes()

    assert boxes == {
        "ace": {"account": "ace@dimagi-ai.com", "client": "canopy"},
        # No client declared: the fleet's shared client, as bootstrap now names
        # it — never a client named after the agent, which exists for nobody.
        "hal": {"account": "hal@dimagi-ai.com", "client": "canopy"},
    }, ("a second instance with no mailbox of its own must NOT inherit the repo's, "
        "and an agent with no clone yet has nothing to read with")


def test_canopys_record_wins_over_the_repo_and_the_difference_is_said(cloud_runner, tmp_path,
                                                                       monkeypatch):
    d = tmp_path / "ace" / "config"
    d.mkdir(parents=True)
    (d / "agent.json").write_text('{"email": "ace@dimagi-ai.com", "gog_client": "canopy"}')
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(cloud_runner, "AGENT_SLUGS", "ace")
    monkeypatch.setattr(cloud_runner, "_INSTANCE_MAILBOX", {})
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, {"email": "ace2@dimagi-ai.com"}))
    logged = []
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logged.append(m))
    assert cloud_runner._agent_mailboxes()["ace"]["account"] == "ace2@dimagi-ai.com"
    assert any("polling ace2@dimagi-ai.com" in m for m in logged)


def test_a_failed_lookup_keeps_the_last_known_mailbox(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_INSTANCE_MAILBOX", {"ace": (0.0, "ace@dimagi-ai.com")})
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (0, None))
    assert cloud_runner._instance_mailbox("ace") == "ace@dimagi-ai.com"


def test_a_doorbell_frame_marks_the_mailbox_due(cloud_runner, monkeypatch):
    """Marks due only — the gog subprocess belongs on the poll thread, or it
    blocks the socket keeping this runner alive."""
    rung = []
    fake_due = type("D", (), {"ring": staticmethod(lambda m: rung.append(m))})
    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (object(), fake_due))
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    core = cloud_runner._inbox_core()
    core[1].ring("ace@dimagi-ai.com")
    assert rung == ["ace@dimagi-ai.com"]


def test_a_broken_mailbox_is_stamped_so_it_is_not_retried_every_tick(cloud_runner, monkeypatch):
    calls = []

    class _Inbox:
        @staticmethod
        def search_threads(account, client, max_threads=15): return []   # the client probe
        @staticmethod
        def check_inbox(client, slug, **kw):
            calls.append(slug)
            raise RuntimeError("auth is dead")

    class _Due:
        @staticmethod
        def take_pending(): return set()
        @staticmethod
        def due(boxes, stamps, **kw): return [s for s in boxes if s not in stamps]
        @staticmethod
        def discovered_by(slug, rung): return "poll"

    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (_Inbox, _Due))
    monkeypatch.setattr(cloud_runner, "_agent_mailboxes",
                        lambda: {"ace": {"account": "a@b.c", "client": "canopy"}})
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    cloud_runner._INBOX_STAMPS.clear()
    cloud_runner._drain_inbox("runner-1")
    cloud_runner._drain_inbox("runner-1")
    assert calls == ["ace"], "a failing mailbox must not be retried on every tick"
    cloud_runner._INBOX_STAMPS.clear()


def test_a_missing_reader_disables_mail_without_taking_the_loop_down(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: None)
    cloud_runner._drain_inbox("runner-1")   # must not raise


# ── the client is the token's, not the config's ──────────────
#
# Every agent declares `gog_client: canopy`, but a token is minted FOR a client
# and only that client can use it. On the live box echo's token sits under
# `echo`, so a reader that presents the declaration logged `No auth for gmail
# echo@dimagi-ai.com` 59 times in five hours — for the one mailbox whose default
# runner list actually rings this box. bootstrap_agents.sh already says "pick
# the client whose token AUTHENTICATES". The reader asks the token.

def _gog_home(tmp_path, monkeypatch, *, account_clients=None, credentials=()):
    home = tmp_path / "gogcli"
    home.mkdir()
    if account_clients is not None:
        (home / "config.json").write_text(json.dumps({"account_clients": account_clients}))
    for c in credentials:
        (home / f"credentials-{c}.json").write_text("{}")
    monkeypatch.setenv("GOG_HOME", str(home))
    return home


def test_candidate_clients_declared_then_gogs_map_then_credential_files(cloud_runner, tmp_path, monkeypatch):
    _gog_home(tmp_path, monkeypatch,
              account_clients={"echo@dimagi-ai.com": "echo"},
              credentials=("ace", "canopy", "echo"))
    assert cloud_runner._candidate_gog_clients("echo@dimagi-ai.com", "canopy") == [
        "canopy", "echo", "ace"], "declared first, gog's own map second, then every credential file, deduped"
    assert cloud_runner._candidate_gog_clients("x@y.z", "") == ["canopy", "ace", "echo"], \
        "an empty declaration must not become a candidate (an empty --client points gog at the wrong app " \
        "silently); the fleet client the box holds comes first"


def test_the_reader_presents_the_client_whose_token_authenticates(cloud_runner, tmp_path, monkeypatch):
    _gog_home(tmp_path, monkeypatch, account_clients={"echo@dimagi-ai.com": "echo"})
    logs = []
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logs.append(m))
    probed = []

    def probe(account, client):
        probed.append((account, client))
        if client != "echo":
            raise RuntimeError(f"No auth for gmail {account}.")

    cloud_runner._GOG_CLIENT_LIVE.clear()
    out = cloud_runner._resolve_mailbox_clients(
        {"echo": {"account": "echo@dimagi-ai.com", "client": "canopy"}}, probe)
    assert out == {"echo": {"account": "echo@dimagi-ai.com", "client": "echo"}}
    assert probed == [("echo@dimagi-ai.com", "canopy"), ("echo@dimagi-ai.com", "echo")], \
        "the declared client is tried FIRST — when it works (ace/ada/eva/hal) there is exactly one call"
    assert any("lives under client 'echo'" in m and "declares 'canopy'" in m for m in logs), \
        "a disagreement between token and declaration is said out loud, naming both"


def test_a_working_declaration_costs_one_probe_and_is_then_cached(cloud_runner, tmp_path, monkeypatch):
    _gog_home(tmp_path, monkeypatch)
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    probed = []
    boxes = {"hal": {"account": "hal@dimagi-ai.com", "client": "canopy"}}
    cloud_runner._GOG_CLIENT_LIVE.clear()
    cloud_runner._resolve_mailbox_clients(boxes, lambda a, c: probed.append(c))
    cloud_runner._resolve_mailbox_clients(boxes, lambda a, c: probed.append(c))
    assert probed == ["canopy"], "proved once per process, not once per tick"


def test_a_mailbox_no_client_can_open_is_dropped_and_names_what_was_tried(cloud_runner, tmp_path, monkeypatch):
    _gog_home(tmp_path, monkeypatch, credentials=("canopy", "echo"))
    logs = []
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: logs.append(m))

    def probe(account, client):
        raise RuntimeError("No auth")

    cloud_runner._GOG_CLIENT_LIVE.clear()
    out = cloud_runner._resolve_mailbox_clients(
        {"echo": {"account": "echo@dimagi-ai.com", "client": "canopy"}}, probe)
    assert out == {}
    assert any("no gog client can read echo@dimagi-ai.com (tried: canopy, echo)" in m for m in logs)


def test_a_no_auth_failure_evicts_the_cached_client_so_a_rotated_token_is_reprobed(cloud_runner, monkeypatch):
    class _Inbox:
        @staticmethod
        def search_threads(account, client, max_threads=15): return []
        @staticmethod
        def check_inbox(client, slug, **kw):
            raise RuntimeError("No auth for gmail echo@dimagi-ai.com.")

    class _Due:
        @staticmethod
        def take_pending(): return set()
        @staticmethod
        def due(boxes, stamps, **kw): return [s for s in boxes if s not in stamps]
        @staticmethod
        def discovered_by(slug, rung): return "poll"

    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (_Inbox, _Due))
    monkeypatch.setattr(cloud_runner, "_agent_mailboxes",
                        lambda: {"echo": {"account": "echo@dimagi-ai.com", "client": "canopy"}})
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    cloud_runner._INBOX_STAMPS.clear()
    cloud_runner._GOG_CLIENT_LIVE.clear()
    cloud_runner._drain_inbox("runner-1")
    assert "echo@dimagi-ai.com" not in cloud_runner._GOG_CLIENT_LIVE, \
        "the token that just failed must not be presented from the cache next tick"
    assert "echo" in cloud_runner._INBOX_STAMPS, "still stamped — no every-tick retry"
    cloud_runner._INBOX_STAMPS.clear()


def test_a_token_refused_in_other_words_stops_being_reported_readable(cloud_runner, monkeypatch):
    """Google's `invalid_grant` never says "No auth": the next check proves the client again and says it cannot read."""
    revoked = []

    class _Inbox:
        @staticmethod
        def search_threads(account, client, max_threads=15):
            if revoked:
                raise RuntimeError('oauth2: "invalid_grant" "Token has been expired or revoked."')
            return []

        @staticmethod
        def check_inbox(client, slug, **kw):
            revoked.append(slug)
            return _Inbox.search_threads("", "")

    class _Due:
        @staticmethod
        def take_pending(): return set()
        @staticmethod
        def due(boxes, stamps, **kw): return [s for s in boxes if s not in stamps]
        @staticmethod
        def discovered_by(slug, rung): return "poll"

    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (_Inbox, _Due))
    monkeypatch.setattr(cloud_runner, "_agent_mailboxes",
                        lambda: {"echo": {"account": "echo@dimagi-ai.com", "client": "canopy"}})
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    for state in ("_INBOX_STAMPS", "_GOG_CLIENT_LIVE", "_MAILBOX_READABLE"):
        monkeypatch.setattr(cloud_runner, state, {})
    cloud_runner._drain_inbox("runner-1")
    assert cloud_runner.mailboxes_readable() == ["echo@dimagi-ai.com"], "one failed read is not yet an answer"
    cloud_runner._INBOX_STAMPS.clear()          # the next poll
    cloud_runner._drain_inbox("runner-1")
    assert cloud_runner.mailboxes_readable() == []


def test_the_drain_probes_only_mailboxes_that_are_due(cloud_runner, monkeypatch):
    probed, checked = [], []

    class _Inbox:
        @staticmethod
        def search_threads(account, client, max_threads=15):
            probed.append((account, client)); return []
        @staticmethod
        def check_inbox(client, slug, **kw):
            checked.append((slug, kw["gog_client"])); return {"new": []}

    class _Due:
        @staticmethod
        def take_pending(): return set()
        @staticmethod
        def due(boxes, stamps, **kw): return [s for s in boxes if s not in stamps]
        @staticmethod
        def discovered_by(slug, rung): return "poll"

    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (_Inbox, _Due))
    monkeypatch.setattr(cloud_runner, "_agent_mailboxes", lambda: {
        "ace": {"account": "ace@dimagi-ai.com", "client": "canopy"},
        "hal": {"account": "hal@dimagi-ai.com", "client": "canopy"},
    })
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    cloud_runner._INBOX_STAMPS.clear()
    cloud_runner._GOG_CLIENT_LIVE.clear()
    cloud_runner._INBOX_STAMPS["hal"] = 10**12   # not due
    cloud_runner._drain_inbox("runner-1")
    assert probed == [("ace@dimagi-ai.com", "canopy")], "a mailbox that is not due costs no gog call"
    assert checked == [("ace", "canopy")]
    cloud_runner._INBOX_STAMPS.clear()


def test_run_claude_announces_the_session_once_from_its_init_line(cloud_runner, monkeypatch, tmp_path):
    """The live stream tail can only follow a turn whose session is recorded, so
    `claude -p` announces it from the init line — not at the end of the turn —
    and once, though every later line repeats the same id."""
    lines = _stream_json_lines("real-cli-session-2", "hello")
    monkeypatch.setattr(cloud_runner.subprocess, "Popen", lambda *a, **k: _FakeProc(lines))
    monkeypatch.setattr(cloud_runner, "_api", lambda m, p, b=None: (200, {}))
    announced = []
    cloud_runner._SESSION_HOOKS["turn-ann"] = announced.append
    try:
        cloud_runner.run_claude("hi", "turn-ann", lambda batch: None, cwd=tmp_path)
    finally:
        cloud_runner._SESSION_HOOKS.pop("turn-ann", None)
    assert announced == ["real-cli-session-2"]


def test_the_heartbeat_reports_the_mailboxes_the_probe_could_read(cloud_runner, tmp_path, monkeypatch):
    """The doorbell rings only runners that can read the rung mailbox, so the cloud box reports what `_resolve_mailbox_clients`
    proved — and nothing at all (unknown) before it has looked."""
    _gog_home(tmp_path, monkeypatch)
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    monkeypatch.setattr(cloud_runner, "health_report", lambda: {})
    cloud_runner._GOG_CLIENT_LIVE.clear()
    cloud_runner._MAILBOX_READABLE.clear()
    assert "mailboxes_readable" not in cloud_runner._heartbeat_body([])

    def probe(account, client):
        if account.startswith("echo"):
            raise RuntimeError("No auth")

    cloud_runner._resolve_mailbox_clients({
        "hal": {"account": "Hal@dimagi-ai.com", "client": "canopy"},
        "echo": {"account": "echo@dimagi-ai.com", "client": "canopy"},
    }, probe)
    assert cloud_runner._heartbeat_body([])["mailboxes_readable"] == ["hal@dimagi-ai.com"]


@pytest.mark.parametrize("says,named", [
    ("No auth for gmail", True), ('oauth2: "invalid_grant" "Token has been expired or revoked."', True),
    ("dial tcp: no such host", False), ("gog gmail search timed out", False)])
def test_the_heartbeat_names_a_mailbox_whose_sign_in_was_refused_until_it_reads(cloud_runner, tmp_path, monkeypatch, says, named):
    """canopy-web gives a box no email of a mailbox it names here; one it merely failed to reach it does not name."""
    _gog_home(tmp_path, monkeypatch)
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    monkeypatch.setattr(cloud_runner, "health_report", lambda: {})
    for state in ("_GOG_CLIENT_LIVE", "_MAILBOX_READABLE", "_MAILBOX_REFUSED"):
        monkeypatch.setattr(cloud_runner, state, {})
    boxes = {"hal": {"account": "Hal@dimagi-ai.com", "client": "canopy"}}

    def probe(account, client):
        raise RuntimeError(says)

    said = lambda: cloud_runner._heartbeat_body([]).get("mailboxes_unreadable")  # noqa: E731
    cloud_runner._resolve_mailbox_clients(boxes, probe)
    assert said() == (["hal@dimagi-ai.com"] if named else None)
    refused = dict(cloud_runner._MAILBOX_REFUSED)
    cloud_runner._MAILBOX_REFUSED.update({a: at - 3 * cloud_runner.INBOX_POLL_SECONDS - 1 for a, at in refused.items()})
    assert said() is None, "not looked at for three polls: nothing is known"
    cloud_runner._MAILBOX_REFUSED.update(refused)
    cloud_runner._resolve_mailbox_clients(boxes, lambda account, client: None)
    assert said() is None



def test_a_browser_minted_mailbox_is_read_under_canopy_web(cloud_runner, tmp_path, monkeypatch):
    """canopy-web's "Connect Google mailbox" button can only mint under
    `canopy-web`, while every agent declares `canopy`. Both are the fleet's one app,
    so the reader tries the other fleet client next — before gog's map or any
    per-agent client — and uses it."""
    _gog_home(tmp_path, monkeypatch, credentials=("canopy", "canopy-web", "echo"))
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    probed = []

    def probe(account, client):
        probed.append(client)
        if client != "canopy-web":
            raise RuntimeError(f"No auth for gmail {account}.")

    cloud_runner._GOG_CLIENT_LIVE.clear()
    out = cloud_runner._resolve_mailbox_clients(
        {"ace": {"account": "ace@dimagi-ai.com", "client": "canopy"}}, probe)
    assert out == {"ace": {"account": "ace@dimagi-ai.com", "client": "canopy-web"}}
    assert probed == ["canopy", "canopy-web"]


def test_every_turn_is_marked_one_shot(cloud_runner):
    """canopy's one_shot_turn_guard keys on this; a cloud turn can't be resumed."""
    assert cloud_runner.ONE_SHOT_TURN_ENV["CANOPY_ONE_SHOT_TURN"] == "1"
    import inspect
    src = inspect.getsource(cloud_runner._run_turn)
    # Both the confined and the full branch carry it: no cloud turn is resumable.
    assert src.count("**ONE_SHOT_TURN_ENV") == 2


def test_claude_code_never_backgrounds_on_a_one_shot_turn(cloud_runner):
    """Claude Code moves a foreground command past its Bash timeout to the background
    on its own, and hints at run_in_background/Monitor; on a one-shot turn nothing
    would wake the session. The env var it honours is on every turn."""
    assert cloud_runner.ONE_SHOT_TURN_ENV["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_a_command_with_no_timeout_of_its_own_outlives_an_ordinary_test_run(cloud_runner):
    """Killed at Claude Code's two minutes with no background to move to, it was only run again."""
    assert cloud_runner.ONE_SHOT_TURN_ENV["BASH_DEFAULT_TIMEOUT_MS"] == "270000"


def test_a_turns_tool_servers_get_time_to_start_on_a_busy_machine(cloud_runner):
    """At Claude Code's own 30 s, several chats starting at once on a machine lost the tools
    of the servers that were still starting. Both kinds of turn carry it
    (test_every_turn_is_marked_one_shot counts the two uses)."""
    assert int(cloud_runner.ONE_SHOT_TURN_ENV["MCP_TIMEOUT"]) >= 90_000


def test_the_background_switch_reaches_a_confined_turn(cloud_runner, monkeypatch):
    """A caller's turn is an allowlist env; the per-turn extras still pass through."""
    monkeypatch.setattr(cloud_runner, "_child_safe_env", lambda: {"PATH": "/usr/bin"})
    env = cloud_runner._confined_env("ace", {"tools": [], "bash": []},
                                     dict(cloud_runner.ONE_SHOT_TURN_ENV))
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert env["CANOPY_ONE_SHOT_TURN"] == "1"


# ── memory headroom ───────
# A t3.medium has 3.8 GB and no swap; one turn's ACP adapter alone reached
# 600-700 MB. Four concurrent turns plus a test suite exhausted the box twice in
# a day, and every OOM kill took the whole runner down with it.

_MEMINFO = "MemTotal:        3923968 kB\nMemFree:          666624 kB\nMemAvailable:    {avail} kB\n"


def test_the_default_ceiling_follows_the_boxs_memory(cloud_runner):
    """Only a guard against a runaway: more than its memory holds (`claim_gate`)."""
    assert cloud_runner._default_max_concurrent(_MEMINFO.format(avail=2_000_000)) == 7
    eight_gb = "MemTotal:        8000000 kB\nMemAvailable:    6000000 kB\n"
    assert cloud_runner._default_max_concurrent(eight_gb) == 15
    tiny = "MemTotal:        1000000 kB\nMemAvailable:     500000 kB\n"
    assert cloud_runner._default_max_concurrent(tiny) == 1
    assert cloud_runner._default_max_concurrent("") == 4  # unreadable: nothing else holds it back


def test_no_claim_while_memory_is_short(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: _MEMINFO.format(avail=600_000))
    assert cloud_runner._memory_headroom_ok() is False
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: _MEMINFO.format(avail=2_200_000))
    assert cloud_runner._memory_headroom_ok() is True
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: "")
    assert cloud_runner._memory_headroom_ok() is True  # unknown never blocks


def test_the_ws_claim_is_skipped_without_headroom(cloud_runner, monkeypatch):
    _reset_turns(cloud_runner)
    monkeypatch.setattr(cloud_runner, "_memory_headroom_ok", lambda: False)
    sent = []
    monkeypatch.setattr(cloud_runner, "_ws_request", lambda *a, **k: sent.append(a) or {})
    assert cloud_runner._claim_and_run_once(object(), "r1") is False
    assert sent == [], "claimed a turn with no memory to run it in"


def test_a_refused_token_stops_claiming_until_canopy_accepts_it_again(cloud_runner, monkeypatch):
    """If a box's PAT is revoked, its open socket still claims, and every turn it
    takes is lost because events, transcript and finish all get 401. A 401 on ANY call stops claiming; the next accepted call resumes it."""
    import io
    import urllib.error

    _reset_turns(cloud_runner)
    monkeypatch.setattr(cloud_runner, "BASE_URL", "https://canopy.test")
    monkeypatch.setattr(cloud_runner, "_memory_headroom_ok", lambda: True)
    sent = []
    monkeypatch.setattr(cloud_runner, "_ws_request", lambda *a, **k: sent.append(a) or {})

    def refused(req, timeout=None):
        raise urllib.error.HTTPError(req.get_full_url(), 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(cloud_runner.urllib.request, "urlopen", refused)
    assert cloud_runner._api("GET", "/runners/r1/streams")[0] == 401
    assert cloud_runner._claim_and_run_once(object(), "r1") is False
    assert sent == [], "claimed a turn it could never report back on"

    class _Ok(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cloud_runner.urllib.request, "urlopen", lambda req, timeout=None: _Ok(b"{}"))
    assert cloud_runner._api("GET", "/runners/r1/streams")[0] == 200
    cloud_runner._claim_and_run_once(object(), "r1")
    assert sent, "a token canopy accepts again must resume claiming"


# ── keyless: the box signs in with its device key ───────────────────────────

def _keyless(cloud_runner, monkeypatch, *, exchange):
    monkeypatch.delenv("CANOPY_DEVICE_KEY", raising=False)  # conftest turns it off
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r1")
    monkeypatch.setattr(cloud_runner, "TOKEN", "owner-pat")
    monkeypatch.setattr(cloud_runner, "_RUNNER_TOKEN",
                        {"raw": "", "exp": 0.0, "failed_at": 0.0, "announced": False})
    calls = []

    def fake(rid):
        calls.append(rid)
        if exchange:
            cloud_runner._RUNNER_TOKEN.update(raw=f"crt_{len(calls)}", exp=time.time() + 3600)
        return exchange

    monkeypatch.setattr(cloud_runner, "_exchange_device_proof", fake)
    return calls


def test_the_box_uses_its_own_token_not_the_pat(cloud_runner, monkeypatch):
    calls = _keyless(cloud_runner, monkeypatch, exchange=True)
    assert cloud_runner._bearer() == "crt_1"
    assert cloud_runner._bearer() == "crt_1", "re-exchanged a token that is still fresh"
    assert calls == ["r1"]


def test_it_renews_before_the_hour_runs_out(cloud_runner, monkeypatch):
    calls = _keyless(cloud_runner, monkeypatch, exchange=True)
    cloud_runner._bearer()
    cloud_runner._RUNNER_TOKEN["exp"] = time.time() + 120  # inside the renew window
    assert cloud_runner._bearer() == "crt_2"
    assert len(calls) == 2


def test_an_unapproved_key_falls_back_to_the_pat_and_does_not_hammer(cloud_runner, monkeypatch):
    calls = _keyless(cloud_runner, monkeypatch, exchange=False)
    assert cloud_runner._bearer() == "owner-pat"
    assert cloud_runner._bearer() == "owner-pat"
    assert len(calls) == 1, "retried the exchange inside the back-off"


def test_a_401_on_a_runner_token_gets_a_fresh_one_and_retries_once(cloud_runner, monkeypatch):
    import io
    import urllib.error

    _keyless(cloud_runner, monkeypatch, exchange=True)
    monkeypatch.setattr(cloud_runner, "BASE_URL", "https://canopy.test")
    seen = []

    class _Ok(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(req, timeout=None):
        seen.append(req.get_header("Authorization"))
        if len(seen) == 1:
            raise urllib.error.HTTPError(req.get_full_url(), 401, "x", {}, io.BytesIO(b"{}"))
        return _Ok(b"{}")

    monkeypatch.setattr(cloud_runner.urllib.request, "urlopen", urlopen)
    assert cloud_runner._api("GET", "/runners/r1/streams")[0] == 200
    assert seen == ["Bearer crt_1", "Bearer crt_2"]
    assert not cloud_runner._token_refused()


def test_an_agent_turn_never_gets_the_box_credential(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setenv("CANOPY_TOKEN", "owner-pat")
    monkeypatch.setattr(cloud_runner.pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".echo").mkdir()
    (tmp_path / ".echo" / ".env").write_text("CANOPY_WEB_PAT=agent-pat\n")
    env = cloud_runner._agent_env("echo")
    assert "CANOPY_TOKEN" not in env
    assert env["CANOPY_WEB_PAT"] == "agent-pat"


def test_the_exchange_sends_only_the_device_proof(cloud_runner, monkeypatch):
    """The contract canopy-web's POST /api/runner-sessions/ builds against:
    the runner id in the body, the instance-role proof for THIS url, no bearer."""
    import io

    monkeypatch.setattr(cloud_runner, "BASE_URL", "https://canopy.test")
    monkeypatch.setattr(cloud_runner, "_RUNNER_TOKEN",
                        {"raw": "", "exp": 0.0, "failed_at": 0.0, "announced": False})
    proved = []
    monkeypatch.setattr(cloud_runner, "_aws_proof_headers",
                        lambda url: proved.append(url) or {"X-Canopy-Aws-Proof": "p"})
    sent = {}

    class _Ok(io.BytesIO):
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(req, timeout=None):
        sent.update(url=req.get_full_url(), body=json.loads(req.data),
                    auth=req.get_header("Authorization"), proof=req.get_header("X-canopy-aws-proof"))
        return _Ok(json.dumps({"access_token": "crt_x", "runner": "r1",
                               "expires_at": "2099-01-01T00:00:00Z"}).encode())

    monkeypatch.setattr(cloud_runner.urllib.request, "urlopen", urlopen)
    assert cloud_runner._exchange_device_proof("r1") is True
    assert proved == ["https://canopy.test/api/runner-sessions/"]
    assert sent == {"url": "https://canopy.test/api/runner-sessions/", "body": {"runner": "r1"},
                    "auth": None, "proof": "p"}
    assert cloud_runner._RUNNER_TOKEN["raw"] == "crt_x"


# ── the agent bootstrap runs as this box, on a token canopy-web accepts ───────
# A bootstrap that runs inside a refusal of the box's token fails every agent's
# prepare at once. (That it hands prepare the box's token, not
# runner.env's PAT, is test_agents_prepared_by_canopy.py's.)

def test_a_token_too_close_to_expiry_for_the_bootstrap_is_renewed_first(cloud_runner, monkeypatch):
    calls = _keyless(cloud_runner, monkeypatch, exchange=True)
    cloud_runner._bearer()
    cloud_runner._RUNNER_TOKEN["exp"] = time.time() + 700  # fine for a call, not for 15 min
    assert cloud_runner._bearer() == "crt_1"
    assert cloud_runner._bearer(min_life=cloud_runner.BOOTSTRAP_TIMEOUT_SECONDS) == "crt_2"
    assert len(calls) == 2


def _bootstrap_world(cloud_runner, monkeypatch, accepted):
    """`accepted`: what each successive token probe answers."""
    answers = list(accepted)
    runs = []
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r1")
    monkeypatch.setattr(cloud_runner, "_signed_in", lambda: answers.pop(0) if answers else True)
    monkeypatch.setattr(cloud_runner, "_run_bootstrap", lambda: runs.append(1))
    monkeypatch.setattr(cloud_runner, "_github_readiness", lambda: None)
    monkeypatch.setattr(cloud_runner, "_install_repo_worktree_shim", lambda: None)
    monkeypatch.setattr(cloud_runner, "_guard_shared_clone", lambda p: None)
    monkeypatch.setattr(cloud_runner.time, "sleep", lambda s: None)
    return runs, answers


def test_the_bootstrap_waits_for_an_accepted_token(cloud_runner, monkeypatch):
    runs, answers = _bootstrap_world(cloud_runner, monkeypatch,
                                     [False, False, True, True])
    cloud_runner.bootstrap_agent_fleet()
    assert runs == [1] and answers == [], "ran prepare before canopy-web took the token"


def test_a_refusal_during_the_bootstrap_runs_it_again_once_accepted(cloud_runner, monkeypatch):
    # accepted before; refused right after (the pass ran inside the refusal); then back.
    runs, answers = _bootstrap_world(cloud_runner, monkeypatch, [True, False, False, True])
    cloud_runner.bootstrap_agent_fleet()
    assert runs == [1, 1]
    assert answers == []


def test_a_refusal_that_never_ends_does_not_hold_the_box_forever(cloud_runner, monkeypatch):
    runs, _ = _bootstrap_world(cloud_runner, monkeypatch, [False] * 10_000)
    clock = iter(range(0, 10**9, 60))
    monkeypatch.setattr(cloud_runner.time, "monotonic", lambda: next(clock))
    cloud_runner.bootstrap_agent_fleet()
    assert runs == [1], "a bootstrap that cannot authenticate still runs once, as before"


def test_signed_in_reads_a_refusal_not_a_blip(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r1")
    for status, want in ((200, True), (401, False), (403, False), (502, True), (0, True)):
        monkeypatch.setattr(cloud_runner, "_api", lambda *a, _s=status, **k: (_s, None))
        assert cloud_runner._signed_in() is want, status




# ── its own errors ──────────────────────────────────────────────────────────


def test_a_failure_it_logs_and_survives_is_reported_without_its_words(cloud_runner, monkeypatch):
    from canopy_sdk import errors
    sent = []
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(cloud_runner, "_api", lambda method, path, body, **kw: (
        sent.append((method, path, body)), (200, {}))[1])
    monkeypatch.setattr(cloud_runner, "_count_error", cloud_runner._count_error)      # put back afterwards
    try:
        cloud_runner._report_errors("r-1")
        for exc in (KeyError("pat@example.org"), OSError("the network"), cloud_runner.ForkError("no such session")):
            try:
                raise exc
            except Exception as caught:
                cloud_runner._log(f"warn: it failed: {caught}")
        cloud_runner._log("nothing is wrong here")
        assert errors._installed.send()
    finally:
        errors.uninstall()
    [(method, path, body)] = sent
    assert (method, path) == ("POST", "/runners/r-1/errors") and "source" not in body
    assert [p["type"] for p in body["problems"]] == ["KeyError"] and "pat@" not in str(body)


@pytest.mark.parametrize("error, counted", [
    ({"code": -32003, "message": "You've hit your weekly limit", "data": {"errorKind": "rate_limit"}}, []),
    ({"code": -32603, "message": "Internal error", "data": {"errorKind": "billing_error"}}, []),
    ({"code": -32000, "message": "Authentication required"}, []),
    ({"code": -32603, "message": "Internal error: The Claude Agent process exited unexpectedly."}, ["RuntimeError"]),
    ({"code": -32602, "message": "Invalid params", "data": {"errorKind": ["rate_limit"]}}, ["RuntimeError"]),
])
def test_a_refused_claude_login_is_not_the_runners_error_and_a_turn_that_broke_is(
        cloud_runner, monkeypatch, tmp_path, error, counted):
    """From the adapter's own answer, through the shared turn loop and both lines the runner logs about it."""
    from canopy_acp import Pending, TurnError, UpdateReducer, drive_turn
    from canopy_acp.client import AcpConnection
    from canopy_sdk import errors
    sent = []
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(cloud_runner, "_api", lambda method, path, body, **kw: (sent.append(body), (200, {}))[1])
    monkeypatch.setattr(cloud_runner, "_count_error", cloud_runner._count_error)      # put back afterwards

    class Agent:
        session_id = "s-1"

        def start(self):
            return {}

        def new_session(self, timeout=None):
            return self.session_id

        def prompt(self, _text) -> Pending:
            conn = AcpConnection(write_to=None, read_from=None)
            waiter = conn.expect(1)
            conn._settle(1, {"id": 1, "error": error})
            return waiter

        def exit_report(self):
            return ""

        def stderr_tail(self):
            return ""

        def close(self):
            pass

    try:
        cloud_runner._report_errors("r-1")
        try:
            drive_turn("go", make_agent=lambda **kw: Agent(), reducer=UpdateReducer(), emit=lambda e: None,
                       cwd=tmp_path, release_wait=0, log=cloud_runner._log)
        except TurnError as exc:
            assert exc.detail.startswith(error["message"])
            cloud_runner._log(f"turn t-1: ACP executor failed: {exc.detail}")
        else:
            pytest.fail("the turn did not fail")
        errors._installed.send()
    finally:
        errors.uninstall()
    assert [p["type"] for body in sent for p in body["problems"]] == counted


@pytest.mark.parametrize("code, out, err, counted", [
    (1, "", "Error: could not reach canopy-web for eva's credentials", []),
    (3, "", "", []),
    (1, "", "Traceback (most recent call last):\n  KeyError: 'values'", ["RuntimeError"]),
    (0, "{}", "", ["RuntimeError"]),
])
def test_a_canopy_cli_that_says_no_is_not_the_runners_error_and_one_that_breaks_is(
        cloud_runner, monkeypatch, code, out, err, counted):
    from canopy_sdk import errors
    sent = []
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(cloud_runner, "_api", lambda method, path, body, **kw: (sent.append(body), (200, {}))[1])
    monkeypatch.setattr(cloud_runner, "_count_error", cloud_runner._count_error)      # put back afterwards
    monkeypatch.setattr(cloud_runner, "_bearer", lambda min_life=0: "")
    monkeypatch.setattr(cloud_runner, "_TURN_VALUES", {})
    monkeypatch.setattr(cloud_runner, "_TURN_ENV_ERRORS", {})
    try:
        cloud_runner._report_errors("r-1")
        monkeypatch.setattr(cloud_runner.subprocess, "run",
                            lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, err))
        assert cloud_runner._turn_values("eva") is None
        assert cloud_runner._TURN_ENV_ERRORS["eva"] == (" ".join(err.split()) or f"exit {code}")
        errors._installed.send()
    finally:
        errors.uninstall()
    assert [p["type"] for body in sent for p in body["problems"]] == counted


def test_a_runner_that_starts_on_the_clone_before_reports_once_its_clone_is_current(cloud_runner, monkeypatch, tmp_path):
    """Its first start after an update, and a new box's: the packages arrive with the sync, not before it."""
    from canopy_sdk import errors
    packages = tmp_path / "clone"
    (packages / "canopy_runner").mkdir(parents=True)
    (packages / "canopy_runner" / "__init__.py").write_text("")
    for name in [n for n in sys.modules if n.split(".")[0] == "canopy_runner"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(packages))
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r-1")
    monkeypatch.setattr(cloud_runner, "ensure_updater_clone", lambda: None)
    monkeypatch.setattr(cloud_runner, "RUNNER_SRC_DIR", str(tmp_path / "none"))
    real = pathlib.Path(__file__).resolve().parents[2] / "canopy_runner" / "canopy_runner" / "error_report.py"

    def sync():
        (packages / "canopy_runner" / "error_report.py").write_text(real.read_text())
        return True
    monkeypatch.setattr(cloud_runner, "sync_runner_src", sync)
    try:
        cloud_runner._report_errors("r-1")
        assert errors._installed is None
        cloud_runner._run_bootstrap()
        reporter = errors._installed
        assert reporter is not None
        cloud_runner._report_errors("r-1")
        assert errors._installed is reporter      # once: what it has counted is kept
    finally:
        errors.uninstall()
        for name in [n for n in sys.modules if n.split(".")[0] == "canopy_runner"]:
            monkeypatch.delitem(sys.modules, name)


def test_an_updated_runner_does_not_report_with_the_version_before(cloud_runner, monkeypatch, tmp_path):
    """The clone moves after the daemon starts. The reporter it holds until then leaves out what the version before did."""
    from canopy_sdk import errors
    clone = tmp_path / "clone"
    package = clone / "canopy_runner"
    package.mkdir(parents=True)
    real = pathlib.Path(__file__).resolve().parents[2] / "canopy_runner" / "canopy_runner" / "error_report.py"

    def git(*args):
        return subprocess.run(["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(source):
        (package / "error_report.py").write_text(source)
        git("add", "-A")
        git("commit", "-q", "-m", "a version")
        return git("rev-parse", "HEAD")
    git("init", "-q")
    (package / "__init__.py").write_text("")
    before = commit(real.read_text().replace("NOT_OURS = (OSError, ", "NOT_OURS = ("))
    current = commit(real.read_text())
    assert before != current
    git("checkout", "-q", "--detach", before)
    for name in [n for n in sys.modules if n.split(".")[0] == "canopy_runner"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(clone))
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r-1")
    monkeypatch.setattr(cloud_runner, "RUNNER_SRC_DIR", str(clone))
    monkeypatch.setattr(cloud_runner, "ensure_updater_clone", lambda: None)
    monkeypatch.setattr(cloud_runner, "build_info", lambda **kw: {"sha": current, "committed_at": 1})
    monkeypatch.setattr(cloud_runner, "sync_runner_src", lambda: bool(git("checkout", "-q", "--detach", current)) or True)
    monkeypatch.setattr(cloud_runner, "_count_error", cloud_runner._count_error)      # put back afterwards
    try:
        cloud_runner._report_errors("r-1")
        assert errors._installed is None
        cloud_runner._run_bootstrap()
        assert errors._installed._expected(OSError("no network"))
    finally:
        errors.uninstall()
        for name in [n for n in sys.modules if n.split(".")[0] == "canopy_runner"]:
            monkeypatch.delitem(sys.modules, name)


def test_a_clone_without_the_sdk_costs_the_reports_and_nothing_else(cloud_runner, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "canopy_sdk", None)
    cloud_runner._report_errors("r-1")
    assert "error reports: off" in capsys.readouterr().out
