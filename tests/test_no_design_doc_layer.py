"""There is no design-doc layer: no design directory under docs/, and no tracked file points at one.

A design doc is history once its feature ships. The rule that is still true lives present tense in
`docs/architecture/<topic>.md` (or a code docstring); a plan that is still open is a GitHub issue.
Pure stdlib; no Django setup.
"""
from __future__ import annotations

import pathlib
import subprocess

import pytest

pytestmark = pytest.mark.advisory

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Built, not written, so this file does not match itself.
LAYER = "docs/" + "design"
MESSAGE = ("design docs are history: put the current rule in docs/architecture/<topic>.md (present tense) "
           "and the plan in a GitHub issue")


def test_no_design_directory():
    assert not (ROOT / LAYER).exists(), f"{LAYER}/ exists — {MESSAGE}"


def test_nothing_references_the_design_layer():
    found = subprocess.run(
        ["git", "grep", "-n", "-I", "-F", f"{LAYER}/"], cwd=ROOT, capture_output=True, text=True,
    ).stdout.splitlines()
    assert not found, f"{MESSAGE}. References:\n" + "\n".join(found)
