"""Prose between tool calls arrives as a `thinking` block signed "narration"."""
import base64

import canopy_transcript as ct
from canopy_transcript import conversational_messages, is_narration, spoken_text


def _field(number: int, body: bytes) -> bytes:
    assert len(body) < 128
    return bytes([number << 3 | 2, len(body)]) + body


def signature(kind: str) -> str:
    # A varint field first: the reader has to step over what it does not want.
    header = b"\x08\x0c" + _field(8, kind.encode())
    return base64.b64encode(_field(2, _field(1, header)) + b"\x18\x01").decode()


def narration(text):
    return {"type": "thinking", "thinking": text, "signature": signature("narration")}


def reasoning(text):
    return {"type": "thinking", "thinking": text, "signature": signature("thinking")}


def _asst(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks), "stop_reason": "tool_use"}}


def test_narration_is_told_from_reasoning():
    assert is_narration(narration("Running the tests now."))
    assert not is_narration(reasoning("Maybe I should..."))
    assert spoken_text(narration("Running the tests now.")) == "Running the tests now."
    assert spoken_text(reasoning("Maybe I should...")) == ""
    assert spoken_text({"type": "text", "text": "hi"}) == "hi"


def test_an_unreadable_signature_is_reasoning():
    """Fail closed: reasoning is never shown because a signature could not be read."""
    for sig in (None, "", "x", "!!!!", "é", 7, "EgIK", base64.b64encode(b"\xff" * 40).decode(),
                base64.b64encode(b"narration").decode()):
        assert spoken_text({"type": "thinking", "thinking": "private", "signature": sig}) == ""
    assert spoken_text({"type": "redacted_thinking", "data": "x"}) == ""


def test_narration_becomes_an_assistant_row_and_reasoning_does_not():
    recs = [_asst(reasoning("private")), _asst(narration("Looking at the log.")),
            _asst({"type": "tool_use", "id": "t", "name": "Bash", "input": {}})]
    rows = conversational_messages(recs, -1)
    assert [(r["index"], r["role"], r["text"]) for r in rows] == [
        (ct.compose_index(1), "assistant", "Looking at the log."), (ct.compose_index(2), "tool_use", "")]
    assert ct.assistant_text([reasoning("private"), narration("Looking.")]) == "Looking."


def test_a_user_record_never_speaks_through_a_thinking_block():
    rec = {"type": "user", "message": {"content": [narration("not mine")]}}
    assert conversational_messages([rec], -1) == []
