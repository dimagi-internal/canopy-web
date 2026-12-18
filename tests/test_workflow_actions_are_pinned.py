"""Every GitHub Action a workflow runs is pinned to a commit SHA, with its version in a comment.

A tag moves: whoever controls it decides what runs beside our OIDC deploy role and publish
tokens. That holds for GitHub's own `actions/*` as much as for third parties. Dependabot's
`github-actions` entry (`.github/dependabot.yml`) moves the pins, so they don't rot.
Local actions (`./…`) and `docker://` images are not tags and are left alone.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.guard

ROOT = Path(__file__).resolve().parent.parent
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _uses():
    for path in sorted((ROOT / ".github").rglob("*.y*ml")):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            m = USES.match(line)
            if m and not m["ref"].startswith(("./", "docker://")):
                yield f"{path.relative_to(ROOT)}:{n}", m["ref"], m["rest"]


def test_there_are_actions_to_check():
    assert any(True for _ in _uses())


def test_every_action_is_pinned_to_a_commit_with_its_version_noted():
    bad = [f"{where}: {ref}" for where, ref, rest in _uses()
           if not PINNED.match(ref) or not re.search(r"#\s*v\d", rest)]
    assert not bad, "pin these to a commit SHA with a `# vX.Y.Z` comment:\n" + "\n".join(bad)


def test_dependabot_keeps_the_pins_moving_after_a_cooldown():
    text = (ROOT / ".github" / "dependabot.yml").read_text()
    assert 'package-ecosystem: "github-actions"' in text
    blocks = re.split(r"\n  - package-ecosystem:", text)[1:]
    assert blocks and all("cooldown:" in b for b in blocks), "every ecosystem waits out a cooldown"
