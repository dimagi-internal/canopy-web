import json
from pathlib import Path

from canopy_transcript import repo_for_cwd, scan_usage


def _write(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def _assistant(mid, day, out, *, model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": f"{day}T10:00:00Z",
            "message": {"id": mid, "model": model, "content": [{"type": "text", "text": "x"}],
                        "usage": {"input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 1000}}}


def test_a_session_in_a_known_repo_is_reported_per_day_and_never_twice(tmp_path):
    home = tmp_path
    projects = home / ".claude" / "projects"
    cwd = str(home / "emdash" / "worktrees" / "canopy-web" / "emdash" / "fix-abcde")
    _write(projects / "a" / "11111111-aaaa.jsonl", [
        {"type": "user", "cwd": cwd, "timestamp": "2026-10-01T09:00:00Z", "message": {"content": "Fix   the login bug"}},
        _assistant("m1", "2026-10-01", 10), _assistant("m1", "2026-10-01", 10),  # one call, two blocks
        _assistant("m2", "2026-10-02", 5),
    ])
    _write(projects / "b" / "22222222-bbbb.jsonl", [
        {"type": "user", "cwd": str(home / "personal" / "taxes"), "message": {"content": "private"}},
        _assistant("m3", "2026-10-01", 99),
    ])
    reports, seen = scan_usage(projects, home=home, repos={"canopy-web", "hal"})
    assert [r["claude_session"] for r in reports] == ["11111111-aaaa"]  # nothing outside known repos
    r = reports[0]
    assert (r["repo"], r["first_at"][:10]) == ("canopy-web", "2026-10-01")
    assert "title" not in r  # no words: not even the first prompt
    assert [(d["day"], d["output_tokens"], d["cache_read_tokens"], d["messages"]) for d in r["days"]] == [
        ("2026-10-01", 10, 1000, 1), ("2026-10-02", 5, 1000, 1)]
    assert scan_usage(projects, home=home, repos={"canopy-web"}, seen=seen)[0] == []  # unchanged: not re-read


def test_repo_for_cwd_reads_agent_checkouts_and_clones(tmp_path):
    repos = {"hal", "canopy-web"}
    assert repo_for_cwd(str(tmp_path / "emdash-projects" / "hal"), home=tmp_path, repos=repos) == "hal"
    assert repo_for_cwd("/opt/agents/hal", home=tmp_path, repos=repos) == "hal"
    assert repo_for_cwd("/code/canopy-web/packages/x", home=tmp_path, repos=repos) == "canopy-web"
    assert repo_for_cwd("/code/other", home=tmp_path, repos=repos) == ""


def test_send_report_remembers_only_what_was_taken(tmp_path):
    from canopy_transcript import send_usage_report

    projects = tmp_path / ".claude" / "projects"
    _write(projects / "a" / "s1.jsonl", [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}},
                                         _assistant("m1", "2026-10-01", 3)])
    sent = []

    def refuse(chunk):
        raise RuntimeError("down")

    try:
        send_usage_report(refuse, home=tmp_path, repos=["hal"])
    except RuntimeError:
        pass
    assert send_usage_report(lambda c: sent.append(len(c)), home=tmp_path, repos=["hal"]) == 1
    assert send_usage_report(lambda c: sent.append(len(c)), home=tmp_path, repos=["hal"]) == 0
    assert sent == [1]  # a failed post is sent again; a taken one never


def test_a_claude_session_key_names_its_transcript(tmp_path):
    from canopy_transcript import transcript_for_key

    projects = tmp_path / "projects"
    _write(projects / "-x-hal" / "abc-123.jsonl", [{"type": "user"}])
    assert transcript_for_key("claude:abc-123", claude_home=projects) == projects / "-x-hal" / "abc-123.jsonl"
    assert transcript_for_key("emdash-task", claude_home=projects) is None
    assert transcript_for_key("claude:../etc", claude_home=projects) is None


def test_a_sessions_subagents_count_as_its_own_spend(tmp_path):
    projects = tmp_path / ".claude" / "projects"
    main = projects / "-x-hal" / "s1.jsonl"
    _write(main, [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}},
                  _assistant("m1", "2026-10-01", 10)])
    _write(projects / "-x-hal" / "s1" / "subagents" / "agent-a.jsonl", [_assistant("m2", "2026-10-01", 30)])
    reports, seen = scan_usage(projects, home=tmp_path, repos={"hal"})
    assert [r["claude_session"] for r in reports] == ["s1"]  # one session, not two
    assert [(d["output_tokens"], d["messages"]) for d in reports[0]["days"]] == [(40, 2)]
    assert scan_usage(projects, home=tmp_path, repos={"hal"}, seen=seen)[0] == []
    # A new subagent re-sends the WHOLE session (the server replaces what it held).
    _write(projects / "-x-hal" / "s1" / "subagents" / "agent-b.jsonl", [_assistant("m3", "2026-10-02", 5)])
    reports, _ = scan_usage(projects, home=tmp_path, repos={"hal"}, seen=seen)
    assert [(d["day"], d["output_tokens"]) for d in reports[0]["days"]] == [("2026-10-01", 40), ("2026-10-02", 5)]


def test_every_session_canopy_runs_on_a_cloud_box_is_reported(tmp_path):
    """A cloud session's folder is named after the session (`<work>/sessions/<id>`,
    `<work>/agents/hal-1a2b3c4d`), never after a repo: matching on repo names alone
    reported none of them, and learning runs read as free."""
    projects, work = tmp_path / ".claude" / "projects", tmp_path / "work"
    for name, cwd in (("chat", work / "sessions" / "23d163be"), ("turn", work / "agents" / "hal-1a2b3c4d"),
                      ("private", tmp_path / "personal"), ("near", tmp_path / "work-notes" / "x")):
        _write(projects / name / f"{name}.jsonl", [{"type": "user", "cwd": str(cwd), "message": {"content": "go"}},
                                                   _assistant("m1", "2026-10-01", 3)])
    reports, _ = scan_usage(projects, home=tmp_path, repos={"hal"}, work=work)
    assert {(r["claude_session"], r["repo"]) for r in reports} == {("chat", ""), ("turn", "")}


def test_a_box_that_skipped_its_sessions_reports_them_once_it_knows_its_folder(tmp_path):
    from canopy_transcript import send_usage_report

    work = tmp_path / "work"
    _write(tmp_path / ".claude" / "projects" / "a" / "s1.jsonl", [
        {"type": "user", "cwd": str(work / "sessions" / "x"), "message": {"content": "go"}},
        _assistant("m1", "2026-10-01", 3)])

    def send(**kw):
        return send_usage_report(lambda c: None, home=tmp_path, repos=["hal"], **kw)

    assert send() == 0  # the old report: skipped, and remembered as seen
    assert send(work=work) == 1
    assert send(work=work) == 0


def test_a_scan_out_of_time_leaves_the_rest_for_the_next(tmp_path):
    projects = tmp_path / ".claude" / "projects"
    _write(projects / "a" / "s1.jsonl", [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}},
                                         _assistant("m1", "2026-10-01", 3)])
    reports, seen = scan_usage(projects, home=tmp_path, repos={"hal"}, seconds=-1)
    assert (reports, seen) == ([], {})
    assert len(scan_usage(projects, home=tmp_path, repos={"hal"}, seen=seen)[0]) == 1


def test_a_session_canopy_did_not_know_is_sent_again_for_a_day(tmp_path):
    """Its record can arrive after the box's report. A finished transcript never changes, so remembering
    it as sent lost its tokens for good."""
    import os
    import time

    from canopy_transcript import send_usage_report

    path = tmp_path / ".claude" / "projects" / "a" / "s1.jsonl"
    _write(path, [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}}, _assistant("m1", "2026-10-01", 3)])

    def send(answer):
        return send_usage_report(lambda c: answer, home=tmp_path, repos=["hal"], work=tmp_path / "work")

    assert send({"unknown": ["s1"]}) == 1
    assert send({"unknown": []}) == 1  # known by now
    assert send({"unknown": []}) == 0
    old = time.time() - 2 * 24 * 3600
    os.utime(path, (old, old))
    assert send({"unknown": ["s1"]}) == 1
    assert send({"unknown": ["s1"]}) == 0  # canopy will never have it


def test_a_transcript_that_cannot_be_read_now_is_read_later(tmp_path, monkeypatch):
    from canopy_transcript import usage_scan

    projects = tmp_path / ".claude" / "projects"
    _write(projects / "a" / "s1.jsonl", [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}},
                                         _assistant("m1", "2026-10-01", 3)])

    def refused(path):
        raise PermissionError(path)

    with monkeypatch.context() as m:
        m.setattr(usage_scan, "open_plain", refused)
        reports, seen = scan_usage(projects, home=tmp_path, repos={"hal"})
    assert (reports, seen) == ([], {})
    assert len(scan_usage(projects, home=tmp_path, repos={"hal"}, seen=seen)[0]) == 1


def test_a_report_splits_the_spend_by_prompt_model_and_what_sets_the_price(tmp_path):
    projects = tmp_path / ".claude" / "projects"

    def prompt(at, content="go"):
        return {"type": "user", "cwd": "/x/hal", "timestamp": f"2026-10-01T{at}Z", "message": {"content": content}}

    def call(mid, at, *, model="claude-opus-5-6", read=0, **usage):
        return {"type": "assistant", "timestamp": f"2026-10-01T{at}Z", "message": {
            "id": mid, "model": model, "usage": {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": read,
                                                 **usage}}}

    writes = {"cache_creation_input_tokens": 50, "cache_creation": {"ephemeral_1h_input_tokens": 40},
              "server_tool_use": {"web_search_requests": 1}}
    _write(projects / "a" / "s1.jsonl", [
        prompt("09:00:00"), call("m1", "09:00:05", **writes),
        prompt("09:00:06", [{"type": "tool_result", "content": "x"}]),  # a tool's answer starts nothing
        call("m2", "09:00:07"),
        prompt("10:00:00"), call("m3", "10:00:05", read=200_000), call("m4", "10:00:06", speed="fast"),
    ])
    _write(projects / "a" / "s1" / "subagents" / "agent-1.jsonl", [
        prompt("09:00:08"), prompt("10:00:06"),  # a notice inside it later does not make it the next prompt's
        call("s1", "09:00:09", model="claude-haiku-5-5"),
        call("s2", "10:00:07", model="claude-haiku-5-5")])  # still working after the next prompt
    report = scan_usage(projects, home=tmp_path, repos={"hal"})[0][0]
    assert [(s["at"][11:19], s["model"], s["messages"], bool(s.get("long_prompt")), bool(s.get("fast")))
            for s in report["segments"]] == [
        ("09:00:05", "claude-opus-5-6", 2, False, False), ("09:00:09", "claude-haiku-5-5", 2, False, False),
        ("10:00:05", "claude-opus-5-6", 1, True, False), ("10:00:06", "claude-opus-5-6", 1, False, True)]
    first = report["segments"][0]
    assert (first["cache_creation_tokens"], first["cache_1h_tokens"], first["web_searches"]) == (50, 40, 1)
    assert [s.get("asked_at", "")[11:19] for s in report["segments"]] == ["", "09:00:08", "", ""]
    for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "messages"):
        assert sum(s.get(k, 0) for s in report["segments"]) == sum(d[k] for d in report["days"])


def test_a_box_that_reported_by_older_rules_reports_again(tmp_path):
    from canopy_transcript import send_usage_report

    projects = tmp_path / ".claude" / "projects"
    path = projects / "a" / "s1.jsonl"
    _write(path, [{"type": "user", "cwd": "/x/hal", "message": {"content": "go"}}, _assistant("m1", "2026-10-01", 3)])
    st = path.stat()
    (tmp_path / ".canopy").mkdir()
    (tmp_path / ".canopy" / "usage-seen.json").write_text(json.dumps({str(path): [st.st_mtime, st.st_size]}))
    assert send_usage_report(lambda c: None, home=tmp_path, repos=["hal"]) == 1
    assert send_usage_report(lambda c: None, home=tmp_path, repos=["hal"]) == 0


def test_reports_are_split_so_no_body_is_too_large(monkeypatch):
    from canopy_transcript import usage_scan

    monkeypatch.setattr(usage_scan, "REPORT_SEGMENTS", 5)
    sessions = [{"claude_session": n, "segments": [{}] * k} for n, k in (("a", 3), ("b", 3), ("c", 9), ("d", 1))]
    assert [[s["claude_session"] for s in c] for c in usage_scan._chunks(sessions)] == [["a"], ["b"], ["c"], ["d"]]


def test_a_message_sent_while_it_worked_is_a_prompt_and_a_huge_session_still_reports_all(tmp_path, monkeypatch):
    from canopy_transcript import usage_scan

    projects = tmp_path / ".claude" / "projects"
    records = [{"type": "user", "cwd": "/x/hal", "timestamp": "2026-10-01T09:00:00Z", "message": {"content": "go"}}]
    for n in range(1, 9):
        records += [{"type": "attachment", "timestamp": f"2026-10-01T09:0{n}:00Z",
                     "attachment": {"type": "queued_command", "prompt": "and this"}},
                    {**_assistant(f"m{n}", "2026-10-01", n), "timestamp": f"2026-10-01T09:0{n}:30Z"}]
    _write(projects / "a" / "s1.jsonl", records)
    assert len(scan_usage(projects, home=tmp_path, repos={"hal"})[0][0]["segments"]) == 8
    monkeypatch.setattr(usage_scan, "MAX_SEGMENTS", 3)
    segments = scan_usage(projects, home=tmp_path, repos={"hal"})[0][0]["segments"]
    assert len(segments) <= 3 and sum(s["output_tokens"] for s in segments) == 36
    assert all(s["merged"] for s in segments)
    monkeypatch.setattr(usage_scan, "MAX_SEGMENTS", 0)  # it cannot be made to fit: the days still say it
    report = scan_usage(projects, home=tmp_path, repos={"hal"})[0][0]
    assert report["segments"] == [] and report["days"][0]["output_tokens"] == 36


def test_copies_of_one_session_are_one_report(tmp_path):
    """A chat that goes on from an agent's turn runs on a copy of its transcript, in another folder."""
    import os

    projects = tmp_path / ".claude" / "projects"
    first = [{"type": "user", "cwd": "/x/hal", "timestamp": "2026-10-01T09:00:00Z", "message": {"content": "go"}},
             _assistant("m1", "2026-10-01", 3)]
    _write(projects / "a" / "s1.jsonl", first)
    _write(projects / "a" / "s1" / "subagents" / "agent-1.jsonl", [_assistant("s1", "2026-10-01", 40)])
    _write(projects / "b" / "s1.jsonl", [*first, _assistant("m2", "2026-10-02", 5)])
    os.utime(projects / "a" / "s1.jsonl", (1, 1))
    reports, seen = scan_usage(projects, home=tmp_path, repos={"hal"})
    assert [[(d["day"], d["output_tokens"]) for d in r["days"]] for r in reports] == [
        [("2026-10-01", 43), ("2026-10-02", 5)]]
    assert scan_usage(projects, home=tmp_path, repos={"hal"}, seen=seen)[0] == []
