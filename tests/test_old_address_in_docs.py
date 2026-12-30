"""No human-facing doc sends a reader to canopy's OLD address.

canopy moved from https://labs.connect.dimagi.com/canopy/ to
https://canopy.dimagi.com/. The old address still serves machine
traffic and 302s browser pages to the new one, so a stale link in a doc looks
like it works (a ``curl -L`` check follows the 302 and sees 200) — so a stale link slips in unnoticed.

This checks the markdown a person or an agent reads for instructions. It allows
a line that names BOTH addresses — that line is describing the move (CLAUDE.md's
*Deployment* note does). Code that deliberately handles the old address
(``apps/common/legacy_prefix.py``, ``CANOPY_FORMER_BASE_URLS``, the tests that
assert old-address routing) is not markdown and is not checked.
Pure stdlib; no Django setup.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

pytestmark = pytest.mark.guard

ROOT = pathlib.Path(__file__).resolve().parent.parent
# `…/canopy` but not `…/canopy-host` (connect-labs' own path).
OLD = re.compile(r"labs\.connect\.dimagi\.com/canopy(?![-\w])")
NEW = "canopy.dimagi.com"


def _markdown_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    return out.splitlines()


def test_no_doc_links_the_old_address():
    stale = []
    for rel in _markdown_files():
        path = ROOT / rel
        if not path.is_file():
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if OLD.search(line) and NEW not in OLD.sub("", line):
                stale.append(f"{rel}:{n}: {line.strip()[:120]}")
    assert not stale, (
        "These docs point at canopy's old address — use https://canopy.dimagi.com/ "
        "(check with curl -s -o /dev/null -w '%{http_code} %{redirect_url}', never -L):\n"
        + "\n".join(stale)
    )
