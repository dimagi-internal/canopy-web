"""A laptop runner reports the Claude Code its turns run on, as a cloud box does (`claude_cli`)."""
from __future__ import annotations

import pytest

from canopy_runner import main

acp = pytest.importorskip("canopy_acp")


def test_a_current_claude_is_ok(monkeypatch):
    monkeypatch.setattr(acp, "claude_cli_status", lambda env=None: {
        "status": "ok", "path": "/x/claude", "version": "2.1.400", "minimum": "2.1.353",
        "detail": "Claude Code 2.1.400 (/x/claude)"})
    assert main._claude_cli_health() == {"name": "claude_cli", "status": "ok",
                                         "detail": "Claude Code 2.1.400 (/x/claude)"}


def test_an_old_claude_fails_and_says_how_to_update_it(monkeypatch):
    monkeypatch.setattr(acp, "claude_cli_status", lambda env=None: {
        "status": "old", "path": "", "version": "2.1.300", "minimum": "2.1.353",
        "detail": "Claude Code 2.1.300 at /x/claude is below the minimum 2.1.353."})
    check = main._claude_cli_health()
    assert check["status"] == "fail" and "`claude update`" in check["detail"]
