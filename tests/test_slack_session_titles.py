"""A session started from Slack is named for a person: names, not Slack ids, and one
sentence, not the whole message."""
from __future__ import annotations

import pytest

from apps.harness.models import Turn
from apps.slack import services
from tests.fixtures.slack import BOT, mention

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("slack_configured")]

ZOE = "UZOE42BEHX"


def test_a_thread_is_named_by_the_people_and_first_sentence_of_its_message(slack, linked, hal):
    slack.users[ZOE] = {"name": "zoe", "profile": {"real_name": "Zoe Z"}}
    mention(f"<@{BOT}> hal <@{ZOE}> needs help with a transcript. She is not in a canopy session")
    turn = Turn.objects.get()
    assert turn.chat_session.title == "Zoe Z needs help with a transcript"
    assert f"@{ZOE}" in turn.prompt   # the agent still gets the id, which it can mention


def test_a_long_message_is_cut_at_a_word(slack, linked, hal):
    mention(f"<@{BOT}> hal please " + "look " * 40)
    title = Turn.objects.get().chat_session.title
    assert title.endswith("look…") and len(title) <= 81


@pytest.mark.parametrize("text, title", [
    (f"ask @{ZOE} about it", "Ask someone about it"),
    ("tell @UNICEF about it", "Tell @UNICEF about it"),
    ("read <https://x.org/a|the plan> in <#C1234567|ops>", "Read the plan in #ops"),
    ("", "Slack thread"),
])
def test_thread_title(slack, linked, hal, text, title):
    from apps.slack.models import SlackInstallation

    assert services.thread_title(SlackInstallation.objects.get(), text) == title
