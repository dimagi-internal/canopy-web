"""One set of trigger words: the server's (admission rule summaries) and the frontend's.

`apps/admission/rules.py` `_ORIGIN` and `frontend/src/lib/vocabulary.ts` `TRIGGER` both
say a run's source in a person's word (`docs/ui-vocabulary.md`). They live in two
languages, so this test reads the TypeScript map and holds the two equal for every
`Turn.origin`. The frontend map may know more sources than a turn has (`task`).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from apps.admission.rules import _ORIGIN
from apps.harness.models import Turn

pytestmark = pytest.mark.guard

_VOCABULARY_TS = Path(__file__).resolve().parents[1] / "frontend/src/lib/vocabulary.ts"


def _frontend_trigger_words() -> dict[str, str]:
    source = _VOCABULARY_TS.read_text()
    block = re.search(r"const TRIGGER: Record<string, string> = \{(.*?)\n\}", source, re.S)
    assert block, "vocabulary.ts no longer declares `const TRIGGER`; update this test"
    return dict(re.findall(r"^\s*(\w+): '([^']*)',", block.group(1), re.M))


def test_the_server_names_every_turn_origin():
    assert set(_ORIGIN) == {value for value, _label in Turn.ORIGIN_CHOICES}


def test_the_server_and_the_frontend_say_the_same_word():
    frontend = _frontend_trigger_words()
    assert {k: frontend.get(k) for k in _ORIGIN} == _ORIGIN


def test_no_two_sources_share_a_word():
    """Activity's Trigger filter lists each source once; two with one word read as a duplicate."""
    words = list(_frontend_trigger_words().values())
    assert len(words) == len(set(words))
