"""A transcript is read from its own project's folder, and only as a plain file."""
from __future__ import annotations

import json
import os

import pytest

from canopy_transcript import TailReader, files, read_records, read_tail_records, resolve_cli_transcript, scan_usage
from canopy_transcript.subagents import summarize_subagents
from canopy_transcript.usage_limit import capped_before_any_reply

pytestmark = pytest.mark.skipif(not files._BY_STEPS, reason="no openat here")
REC = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "cwd": "/w/repo", "message": {
    "id": "m", "model": "x", "usage": {"input_tokens": 1, "output_tokens": 1}, "content": []}}


@pytest.fixture
def home(tmp_path):
    """projects/-w-repo is a link to where the folder really is, as on a cloud box."""
    real = tmp_path / "root-side"
    real.mkdir()
    outside = tmp_path / "outside" / "subagents"
    outside.mkdir(parents=True)
    for f in (real / "s1.jsonl", outside.parent / "secret.jsonl", outside / "agent-a.jsonl"):
        f.write_text(json.dumps(REC) + "\n")
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "-w-repo").symlink_to(real)
    return tmp_path


def test_the_way_to_the_folder_may_be_a_link_and_nothing_in_it(home):
    folder = home / "projects" / "-w-repo"
    assert read_records(folder / "s1.jsonl") == read_tail_records(folder / "s1.jsonl") == [REC]
    link = folder / "s2.jsonl"
    link.symlink_to(home / "outside" / "secret.jsonl")
    assert read_records(link) == read_tail_records(link) == TailReader(link).read_new() == []
    assert capped_before_any_reply(link) is False
    assert resolve_cli_transcript("/w/repo", "s1", claude_home=home / "projects") == folder / "s1.jsonl"
    assert resolve_cli_transcript("/w/repo", "s2", claude_home=home / "projects") is None
    reports, _seen = scan_usage(home / "projects", home=home, repos={"repo"})
    assert [r["claude_session"] for r in reports] == ["s1"]


def test_a_subagents_folder_that_is_a_link_is_not_read(home):
    folder = home / "projects" / "-w-repo"
    (folder / "s1").symlink_to(home / "outside")
    assert summarize_subagents(folder / "s1.jsonl") == []
    assert read_records(folder / "s1" / "subagents" / "agent-a.jsonl") == []
    (folder / "s1").unlink()
    (home / "outside").rename(folder / "s1")
    assert [s["agent_id"] for s in summarize_subagents(folder / "s1.jsonl")] == ["a"]


def test_a_file_swapped_for_a_link_between_reads_is_not_followed(home):
    path = home / "projects" / "-w-repo" / "s1.jsonl"
    reader = TailReader(path)
    assert reader.read_new() == [REC]
    path.unlink()
    big = home / "outside" / "secret.jsonl"
    big.write_text(big.read_text() * 3)
    path.symlink_to(big)
    assert reader.read_new() == []


def test_a_pipe_is_refused_and_not_waited_on(home):
    path = home / "projects" / "-w-repo" / "p.jsonl"
    os.mkfifo(path)
    assert read_records(path) == []


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\x85"])
def test_every_reader_counts_a_record_holding_a_unicode_line_break_once(tmp_path, mark):
    """The readers number rows by record, so one that counts differently stores them twice."""
    path = tmp_path / "s.jsonl"
    recs = [{"n": 0}, {"n": 1, "text": f"a{mark}b"}, {"n": 2}]
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    assert read_records(path) == read_tail_records(path) == TailReader(path).read_new() == recs
