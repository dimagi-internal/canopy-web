"""What the root conftest.py says when this Python lacks what the tests import: once, with the command that works in
any part of the repo, instead of an import error for every file. Stdlib only."""
from __future__ import annotations

import importlib.util

#: One of each kind the site's tests and `runner/ec2`'s need: from an index, and this repo's own.
NEEDED = ("django", "corsheaders", "canopy_sdk", "canopy_transcript")


def missing(found=importlib.util.find_spec) -> str:
    lacks = [name for name in NEEDED if found(name) is None]
    return (f"This Python has no {', '.join(lacks)}. From the top of the repo, one part of it a run (runner/, packages/ "
            "and sdk/ too): uv run --extra dev pytest <file>") if lacks else ""
