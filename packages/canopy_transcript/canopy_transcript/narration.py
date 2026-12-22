"""The agent's words, whichever block type carries them.

From Opus 5.6 on, the prose Claude writes BETWEEN tool calls arrives not as a `text`
block but as a `thinking` block whose signature says "narration". Claude Code's own
terminal draws it as the reply, and so does claude-agent-acp from 0.119. A reader that
takes `text` blocks only silently loses every progress note of the turn.

The model's reasoning is a `thinking` block too, signed "thinking": it is NOT the
agent's words and never comes back from here. A block that cannot be read is reasoning.
"""
from __future__ import annotations

import base64
import binascii

#: Signature -> outer message field 2 -> its header, field 1 -> the block's kind, field 8.
#: The same path claude-agent-acp's dist/narration.js reads.
_KIND_PATH = (2, 1, 8)


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while pos < len(data):
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            break
    return value, pos


def _bytes_field(data: bytes, field: int) -> bytes:
    """The first length-delimited `field` of a protobuf message, b"" when absent."""
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        wire = key & 7
        if wire == 0:
            _, pos = _varint(data, pos)
        elif wire == 2:
            length, pos = _varint(data, pos)
            if key >> 3 == field:
                return data[pos:pos + length]
            pos += length
        else:
            return b""
    return b""


def is_narration(block) -> bool:
    """Whether a content block is prose for the reader sent as a `thinking` block."""
    if not isinstance(block, dict) or block.get("type") != "thinking":
        return False
    signature = block.get("signature")
    if not isinstance(signature, str) or not signature:
        return False
    try:
        kind = base64.b64decode(signature + "=" * (-len(signature) % 4))
    except (binascii.Error, ValueError):
        return False
    for field in _KIND_PATH:
        kind = _bytes_field(kind, field)
    return kind == b"narration"


def spoken_text(block) -> str:
    """What an ASSISTANT block says to the reader: a text block's text, a narration
    block's prose, "" for anything else (reasoning, tool calls, images)."""
    if not isinstance(block, dict):
        return ""
    if block.get("type") == "text":
        text = block.get("text")
    elif is_narration(block):
        text = block.get("thinking")
    else:
        return ""
    return text if isinstance(text, str) else ""
