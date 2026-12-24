"""The docs give merge and deploy one decision, never a yes between the two.

Every deploy ships main's tip (the `guard` job in `.github/workflows/deploy-labs.yml`), so merged work
goes live with anyone's next deploy. A doc that lets a merged change "wait for a yes before deploying"
has agents promise the owner something they cannot keep.
"""

from __future__ import annotations

import pathlib
import re

import pytest

pytestmark = pytest.mark.advisory

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("doc", ["CLAUDE.md", "docs/architecture/deploy.md"])
def test_the_yes_comes_before_the_merge(doc):
    text = re.sub(r"\s+", " ", (ROOT / doc).read_text(encoding="utf-8"))
    assert "Merge and deploy are one decision" in text
    assert re.search(r"the owner's yes,? once, before the merge", text)
    assert "yes before deploying" not in text
    assert "changes wait for the owner's yes" not in text
