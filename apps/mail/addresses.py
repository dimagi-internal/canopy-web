"""What counts as an email address, and as one line of a header, everywhere mail is sent."""
from __future__ import annotations

import re

_ADDR_RE = re.compile(r"^[^\s@<>,;\"()\[\]\\]+@[^\s@<>,;\"()\[\]\\]+\.[^\s@<>,;\"()\[\]\\]+$")
_LINE_BREAKS = re.compile(r"[\r\n\u2028\u2029\x0b\x0c\x85]+")


def is_address(value: str) -> bool:
    return len(value) <= 320 and value.isascii() and bool(_ADDR_RE.match(value))


def header_line(value: str) -> str:
    """A header value is one line: any line break becomes a space."""
    return _LINE_BREAKS.sub(" ", value or "").strip()
