"""A session that goes back to a transcript file it already holds stores nothing twice.

Two conversations under one task can make a runner name now one file, now the other,
and it ships the whole file each time. What is held keeps its place; only what the
file gained lands above. A session that already holds a file twice is read once
(`transcript_read.repeated_rows`)."""
from __future__ import annotations

import pytest
from canopy_transcript import BLOCK_STRIDE
from django.contrib.auth.models import User

from apps.canopy_sessions import transcript_ingest, transcript_read
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.harness.models import Runner
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture()
def session():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    runner = Runner.objects.create(name="mbp", kind=Runner.EMDASH, owner=user, host="mbp.local", capabilities={})
    session = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="bednet", project="ace")
    RunnerBinding.objects.create(session=session, runner=runner, session_key="bednet", host="mbp.local")
    return session


def _file(name, records):
    """A transcript file: a line, then a tool call and its result, over and over."""
    out = []
    for n in range(records):
        kind = ("user", "tool_use", "tool_result")[n % 3]
        content = {"tool_use": {"id": f"{name}-{n}", "name": "Bash", "input": {}},
                   "tool_result": {"tool_use_id": f"{name}-{n - 1}"}}.get(kind, {})
        out.append({"index": n * BLOCK_STRIDE, "role": kind, "text": f"{name} {n}", "content": content})
    return out


def _ship(session, name, records, chunk=1000):
    rows = _file(name, records)
    return sum(transcript_ingest.record_transcript(session, rows[i:i + chunk], transcript_id=name).created
               for i in range(0, len(rows), chunk))


def _texts(session):
    return list(Message.objects.filter(session=session).order_by("turn_index").values_list("plaintext", flat=True))


def _binding(session):
    return RunnerBinding.objects.get(session=session)


def test_going_back_and_forth_stores_each_row_once(session):
    for _ in range(4):
        _ship(session, "a", 6)
        _ship(session, "b", 3)
    assert _texts(session) == [f"a {n}" for n in range(6)] + [f"b {n}" for n in range(3)]
    # Two quiet files do not grow the record either.
    assert all(len(e["segments"]) <= 2 for e in _binding(session).transcript_epochs.values())


@pytest.mark.parametrize("chunk", [1, 4, 1000])
def test_what_the_file_gained_lands_above_what_came_between(session, chunk):
    _ship(session, "a", 6)
    _ship(session, "b", 3)
    assert _ship(session, "a", 8, chunk) == 2
    assert _ship(session, "b", 4, chunk) == 1
    assert _ship(session, "a", 9, chunk) == 1
    assert _texts(session) == [*(f"a {n}" for n in range(6)), "b 0", "b 1", "b 2", "a 6", "a 7", "b 3", "a 8"]


def test_rows_after_the_return_follow_on_as_they_stream(session):
    _ship(session, "a", 6)
    _ship(session, "b", 3)
    _ship(session, "a", 6)
    streamed = transcript_ingest.record_transcript(session, _file("a", 7)[6:], transcript_id="a")
    assert streamed.created == 1 and _texts(session)[-1] == "a 6"
    # What the runner is told it may resume from is in the file's own ordinals.
    assert streamed.rows[0].turn_index - _binding(session).index_offset == 6 * BLOCK_STRIDE


def test_a_history_dropped_by_a_reset_comes_back_in_its_place(session):
    _ship(session, "a", 6)
    _ship(session, "b", 3)
    _ship(session, "a", 8)
    Message.objects.filter(session=session).delete()
    _ship(session, "a", 8)
    _ship(session, "b", 3)
    assert sorted(_texts(session)) == sorted([*(f"a {n}" for n in range(8)), *(f"b {n}" for n in range(3))])


def test_a_move_to_another_box_and_back_does_not_store_the_file_again(session):
    _ship(session, "a", 6)
    binding = _binding(session)
    transcript_ingest._open_epoch(binding, session)     # what a transfer does: a fresh conversation, no id yet
    binding.transcript_id = ""
    binding.save()
    _ship(session, "b", 3)
    assert _ship(session, "a", 7) == 1
    assert _texts(session)[-1] == "a 6"


def _store_twice(session):
    """Rows as a session holds them that stored file `a` again above file `b`."""
    _ship(session, "a", 9)
    _ship(session, "b", 3)
    RunnerBinding.objects.filter(session=session).update(transcript_epochs={})
    _ship(session, "a", 10)


def test_a_file_already_held_twice_is_read_once(session):
    _store_twice(session)
    assert len(_texts(session)) == 9 + 3 + 10
    got = transcript_read.read(session, skip_repeats=True)
    assert [m["text"] for m in got.messages] == [
        *(f"a {n}" for n in range(9)), *(f"b {n}" for n in range(3)), "a 9"]
    # Asked for plainly, every stored row is shown.
    assert len(transcript_read.read(session).messages) == 22


def test_a_new_file_that_opens_with_the_old_history_is_read_once(session):
    """The file has a new name, so ingest cannot know it: its rows are stored, and read once."""
    _ship(session, "a", 9)
    transcript_ingest.record_transcript(session, _file("a", 12), transcript_id="c")
    assert len(_texts(session)) == 21
    got = transcript_read.read(session, skip_repeats=True)
    assert [m["text"] for m in got.messages] == [f"a {n}" for n in range(12)]


def test_two_files_with_one_history_that_took_turns_are_read_once(session):
    """Each file opens with the same calls and ends its own way, in words only."""
    def ending(name, at):
        return [{"index": (at + n) * BLOCK_STRIDE, "role": "assistant", "text": f"{name} ends {n}"} for n in range(4)]

    files = {"a": _file("h", 9) + ending("a", 9), "b": _file("h", 6) + ending("b", 6)}
    for _ in range(3):
        for name, rows in files.items():
            RunnerBinding.objects.filter(session=session).update(transcript_epochs={})
            transcript_ingest.record_transcript(session, rows, transcript_id=name)
    assert len(_texts(session)) == 3 * (13 + 10)
    got = transcript_read.read(session, skip_repeats=True)
    assert [m["text"] for m in got.messages] == [
        *(f"h {n}" for n in range(9)), *(f"a ends {n}" for n in range(4)), *(f"b ends {n}" for n in range(4))]


def test_a_file_that_repeats_its_own_records_is_read_once(session):
    rows = _file("a", 9)
    again = [{**r, "index": r["index"] + 9 * BLOCK_STRIDE} for r in rows]
    transcript_ingest.record_transcript(session, rows + again, transcript_id="a")
    assert _binding(session).index_offset == 0 and len(_texts(session)) == 18
    got = transcript_read.read(session, skip_repeats=True)
    assert [m["text"] for m in got.messages] == [f"a {n}" for n in range(9)]


def test_a_read_that_ends_in_copies_got_past_them(session):
    _store_twice(session)
    Message.objects.filter(session=session, plaintext="a 9").delete()
    last = Message.objects.filter(session=session).order_by("-turn_index").first().turn_index
    got = transcript_read.read(session, skip_repeats=True)
    assert got.messages[-1]["text"] == "b 2" and not got.truncated and got.through == last


def test_the_same_words_said_again_are_not_a_copy(session):
    _ship(session, "a", 6)
    rows = [{"index": 0, "role": "user", "text": "a 0"}, {"index": BLOCK_STRIDE, "role": "assistant", "text": "a 1"}]
    transcript_ingest.record_transcript(session, rows, transcript_id="b")
    assert transcript_read.repeated_rows(session) == set()
