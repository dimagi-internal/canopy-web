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
