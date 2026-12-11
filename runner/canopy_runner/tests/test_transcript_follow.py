"""The delivery verifier follows a session to a new transcript file, and counts only
what the new file got after the send."""

import datetime as dt
import json

from canopy_runner import transcript_follow
from canopy_runner.transcript_follow import FollowingReader

PROMPT = "/ace:turn --thread 1a262170085c09b0"


def _stamp(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _prompt(text: str, at: float) -> str:
    return json.dumps({"type": "user", "timestamp": _stamp(at),
                       "message": {"role": "user", "content": text}}) + "\n"


def _reader(first, where, now=1000.0, monkeypatch=None):
    monkeypatch.setattr(transcript_follow, "RERESOLVE_EVERY_S", 0.0)
    return FollowingReader(first, lambda: where["path"], clock=lambda: now)


def test_it_reads_the_watched_file_from_the_send_on(tmp_path, monkeypatch):
    first = tmp_path / "a.jsonl"
    first.write_text(_prompt("an earlier prompt", 900.0))
    reader = _reader(first, {"path": first}, monkeypatch=monkeypatch)
    with open(first, "a") as f:
        f.write(_prompt(PROMPT, 1001.0))
    assert [r["message"]["content"] for r in reader.read_new()] == [PROMPT]
    assert reader.followed == []


def test_it_follows_the_session_to_a_new_transcript(tmp_path, monkeypatch):
    first, moved = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_text("")
    where = {"path": first}
    reader = _reader(first, where, monkeypatch=monkeypatch)
    moved.write_text(_prompt(PROMPT, 1002.0))
    where["path"] = moved
    assert [r["message"]["content"] for r in reader.read_new()] == [PROMPT]
    assert reader.followed == [str(moved.resolve())]
    assert reader.path == str(first), "evidence still names the file watched at the send"


def test_an_identical_prompt_from_before_the_send_never_counts(tmp_path, monkeypatch):
    """Every turn on a thread types the same command; the new file's older copy of
    it is not this message."""
    first, moved = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_text("")
    moved.write_text(_prompt(PROMPT, 990.0)
                     + json.dumps({"type": "user", "message": {"content": PROMPT}}) + "\n")
    reader = _reader(first, {"path": moved}, monkeypatch=monkeypatch)
    assert reader.read_new() == []


def test_a_failed_lookup_keeps_watching_the_first_file(tmp_path, monkeypatch):
    first = tmp_path / "a.jsonl"
    first.write_text("")
    monkeypatch.setattr(transcript_follow, "RERESOLVE_EVERY_S", 0.0)

    def boom():
        raise RuntimeError("emdash db locked")
    reader = FollowingReader(first, boom, clock=lambda: 1000.0)
    with open(first, "a") as f:
        f.write(_prompt(PROMPT, 1001.0))
    assert len(reader.read_new()) == 1
