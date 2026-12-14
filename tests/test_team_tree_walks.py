"""Every walk down the workspace tree that goes into TEAMS is listed here, with why it may.

A walk leaves teams out unless it says `teams=True` (`workspaces.services.descendant_map`). Saying it
is safe in two cases only: the answer is then cut to the reader's own memberships, or it serves a
team's agents and shows nobody anything. A new one is a decision to write down here, not a default."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.guard

ALLOWED = {
    "apps/workspaces/services.py": "descendant_slugs/subtree/pinned_read_scope (cut to memberships or a reader's rule), held_slugs",
    "apps/workspaces/departure.py": "what a leaver is no longer in; nothing is shown",
    "apps/attention/alerts.py": "who could be told; `visible_actions` then asks each person's own role",
    "apps/attention/alerts_api.py": "narrows a list already cut to the caller's workspaces",
    "apps/harness/api_runners_holds.py": "a hold or stop on a workspace covers its teams; only a count comes back",
    "apps/harness/api_runners_access.py": "cut to what the box serves, then to what the reader may see",
    "apps/harness/routing_orders.py": "which agents a box may serve, cut to what its owner may work on",
    "apps/harness/runner_repos.py": "cut to the caller's workspaces",
    "apps/mail/auto_addresses.py": "a shared domain gives a team's agents their addresses",
    "apps/meetings/api.py": "narrows a scope already cut to the caller's workspaces",
    "apps/agents/roleadmin.py": "keeps access lines right when the tree moves; its refusal goes to the mover",
}


def test_only_the_listed_walks_go_into_teams():
    root = Path(__file__).resolve().parent.parent
    found = {str(p.relative_to(root)) for p in (root / "apps").rglob("*.py")
             if "tests" not in p.parts and re.search(r"teams=True|teams=teams", p.read_text())}
    assert found == set(ALLOWED)
