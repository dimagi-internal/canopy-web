"""`Agent.display_name` is the one rule for an agent's human name: its `name`, else its
slug title-cased — the same cases as the frontend's `agentName`/`displayAgent`
(`frontend/src/components/work/agentName.test.tsx`)."""

import pytest

from apps.agents.models import Agent
from apps.agents.models.agent import slug_title


@pytest.mark.parametrize(("slug", "want"), [
    ("connect-helper", "Connect Helper"),
    ("hal", "Hal"),
    ("", ""),
    ("my_agent", "My Agent"),
    ("a--b__c d", "A B C D"),
    ("ace-v2", "Ace V2"),
    ("hAL-bot", "HAL Bot"),
])
def test_slug_title_matches_the_frontend(slug, want):
    assert slug_title(slug) == want


def test_name_wins_else_the_slug_title_cased():
    assert Agent(slug="ace", name="ACE").display_name == "ACE"
    assert Agent(slug="ace", name="  ").display_name == "Ace"
    assert Agent(slug="ace", name="").display_name == "Ace"
    assert Agent(slug="connect-helper", name="").display_name == "Connect Helper"
    assert Agent(slug="connect-helper", name=" Helper ").display_name == "Helper"
