"""`transcript_read.last_reply_of` / `person_spoke_last` read a runner's tail from its end and stop at
the answer. They must say what reading the whole of it says."""
from __future__ import annotations

import random
from types import SimpleNamespace

from django.utils import timezone

from apps.canopy_sessions import transcript_read
from apps.canopy_sessions.models import Message

ENTRIES = (
    {"role": "user", "text": "please look at the build"},
    {"role": "user", "text": "  "},
    {"role": "user", "text": "<system-reminder>noise</system-reminder>"},
    {"role": "user", "text": "typed by a program", "record": {"isMeta": True}},
    {"role": "assistant", "text": "on it"},
    {"role": "assistant", "text": " done, it is green \n"},
    {"role": "assistant", "text": ""},
    {"role": "tool_use", "text": "Bash"},
    {"role": "tool_result", "text": "ok"},
    {"text": "no role is the agent's"},
    "not a row",
)


def _whole(session, binding):
    """The answer read off every row of the tail, oldest first."""
    tail = transcript_read.tail_as_messages(session, binding)
    if not tail:
        return (session._last_reply.strip(), session._last_speaker == "assistant"), session._last_speaker == "user"
    spoken = [m for m in tail if m.role in ("user", "assistant") and m.plaintext.strip()
              and not transcript_read._tail_injected(m)]
    said = [m.plaintext.strip() for m in spoken if m.role == Message.ASSISTANT]
    last = spoken[-1].role if spoken else None
    return (said[-1] if said else "", last == "assistant"), last == "user"


def test_reading_from_the_end_gives_the_answer_of_reading_it_all():
    rng, seen = random.Random(7), set()
    for n in range(600):
        binding = SimpleNamespace(tail=[rng.choice(ENTRIES) for _ in range(rng.randrange(7))],
                                  last_interacted_at=timezone.now())
        session = SimpleNamespace(created_at=timezone.now(), _last_reply=" stored ",
                                  _last_speaker=rng.choice(("user", "assistant")))
        got = (transcript_read.last_reply_of(session, binding), transcript_read.person_spoke_last(session, binding))
        assert got == _whole(session, binding), binding.tail
        seen.add(got)
    assert len(seen) >= 6, seen  # the mix reached every kind of answer


def test_a_tail_keeps_its_order_and_its_places():
    binding = SimpleNamespace(tail=[{"role": "user", "text": "a"}, "not a row", {"role": "assistant", "text": "b"}],
                              last_interacted_at=timezone.now())
    rows = transcript_read.tail_as_messages(SimpleNamespace(created_at=timezone.now()), binding)
    assert [(m.turn_index, m.plaintext) for m in rows] == [(-3, "a"), (-1, "b")]
    assert transcript_read.tail_as_messages(None, None) == []


def test_the_last_words_stop_the_read(monkeypatch):
    judged = []
    monkeypatch.setattr(transcript_read, "_tail_injected", lambda m: judged.append(m) or False)
    binding = SimpleNamespace(last_interacted_at=timezone.now(), tail=[
        *({"role": "user", "text": f"q{i}"} for i in range(50)), {"role": "assistant", "text": "the end"}])
    session = SimpleNamespace(created_at=timezone.now())
    assert transcript_read.last_reply_of(session, binding) == ("the end", True)
    assert len(judged) == 1
