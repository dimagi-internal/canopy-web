"""The files a read-mode turn's agent may open and search: the ones its asker sent in that very chat, and no others.

`canopy_sessions/chat_files.py` is the rule: `may_open_files` says which turns get any (the search line in the profile and the
files, together), `may_open` which files. The claim carries both and the runner opens nothing else
(`runner/ec2/tests/test_read_mode_chat_files.py`).
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents import published_profiles, roles, turn_context
from apps.agents.models import Agent
from apps.agents.read_mode import SEARCH_RULE, default_read_profile
from apps.canopy_sessions import chat_files
from apps.canopy_sessions.models import Attachment, Session
from apps.harness import claim
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.harness.schemas import ClaimedTurnOut
from apps.harness.testing import enrolled
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace

from .access_helpers import allow
from .token_helpers import pat_client

pytestmark = pytest.mark.django_db


@pytest.fixture()
def w():
    ws = a_workspace()
    people = {n: User.objects.create_user(n, f"{n}@dimagi.com", "pw") for n in ("own", "reader", "other")}
    wsvc.ensure_member(ws, people["own"], WorkspaceMembership.OWNER)
    for n in ("reader", "other"):
        wsvc.ensure_member(ws, people[n], WorkspaceMembership.VIEWER)
    agent = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=people["own"])
    allow(agent, role=roles.READ_ONLY)
    box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=people["own"], workspace=ws, status=Runner.ONLINE,
                                last_heartbeat_at=timezone.now(), capabilities=_guard(chat_files.GUARD_VERSION))
    return {"ws": ws, "agent": agent, **people, "chat": _chat(agent, people["reader"]), "box": box}


def _guard(version):
    return {"sessions": True, "midturn": 1, "profiles": version, "envelope": 2}


def _chat(agent, by, **kw):
    return Session.objects.create(agent=agent, workspace=agent.workspace, created_by=by, origin=Session.ORIGIN_WEB, **kw)


def _file(chat, by, name="visits.csv", *, sent=True, **kw):
    return Attachment.objects.create(session=chat, uploaded_by=by, filename=name, content_type="text/csv", size_bytes=3,
                                     storage_key=f"k/{uuid.uuid4()}", sent_at=timezone.now() if sent else None, **kw)


def _turn(chat, by, files=(), *, age=0, ref=None, **kw):
    t = Turn.objects.create(**{
        "chat_session": chat, "origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "prompt": "what does it say?",
        "idempotency_key": uuid.uuid4().hex, "capability": "read", "initiator_kind": "user", "initiator_via": "chat",
        "initiator_assurance": "session", "initiator_user": by, "claimed_by": Runner.objects.get(name="box"),
        "origin_ref": {"chat_session_id": str(chat.pk), **(ref or {}),
                       **({"attachments": [{"id": str(f.pk), "filename": f.filename} for f in files]} if files else {})},
        **kw})
    if age:
        Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - dt.timedelta(minutes=age))
        t.refresh_from_db()
    return t


def _todays(agent):
    """Read mode with nothing added: what every turn that is not given its chat's files runs in."""
    return published_profiles.profile(agent, "read")


def _envelope(turn):
    return ClaimedTurnOut.from_orm(Turn.objects.get(pk=turn.pk)).model_dump(mode="json")


def _nothing_given(turn, agent):
    out = _envelope(turn)
    assert out["chat_files"] == [] and out["caller_context"]["capability"] == _todays(agent)
    assert _names(Turn.objects.get(pk=turn.pk)) == []


def _names(turn):
    return [(f["filename"], f["earlier"]) for f in chat_files.may_open(turn)]


def test_the_files_the_asker_sent_with_this_message_and_before_in_this_chat(w):
    old, new = _file(w["chat"], w["reader"], "old.csv"), _file(w["chat"], w["reader"], "new.csv")
    _turn(w["chat"], w["reader"], [old], age=5)
    turn = _turn(w["chat"], w["reader"], [new])
    assert _names(turn) == [("new.csv", False), ("old.csv", True)]
    # A message with no file of its own still has the earlier one.
    assert _names(_turn(w["chat"], w["reader"])) == [("new.csv", True), ("old.csv", True)]
    # And it is what the claiming runner is told.
    out = ClaimedTurnOut.from_orm(turn).model_dump(mode="json")
    assert out["chat_files"] == [{"id": str(new.pk), "filename": "new.csv", "earlier": False},
                                 {"id": str(old.pk), "filename": "old.csv", "earlier": True}]


def test_never_another_chats_another_persons_or_an_unsent_file(w):
    elsewhere = _chat(w["agent"], w["reader"])
    theirs = _file(w["chat"], w["other"], "theirs.csv")
    _turn(w["chat"], w["other"], [theirs], age=5)
    bad = [_file(elsewhere, w["reader"], "elsewhere.csv"), theirs, _file(w["chat"], w["reader"], "draft.csv", sent=False),
           _file(w["chat"], w["reader"], "sealed.csv", sensitive=True), _file(w["chat"], None, "nobody.csv")]
    # Even when the turn itself names them.
    assert _names(_turn(w["chat"], w["reader"], bad)) == []


@pytest.mark.parametrize("change", [
    {"origin": Turn.ORIGIN_SLACK}, {"origin": Turn.ORIGIN_EMAIL}, {"origin": Turn.ORIGIN_API},
    {"origin": Turn.ORIGIN_SITE_MESSAGE}, {"origin": Turn.ORIGIN_CANOPY_SCHEDULER},
    {"initiator_via": "widget:labs"}, {"initiator_via": "relay:labs:sms"}, {"initiator_via": "mcp:send"},
    {"initiator_assurance": "pat"}, {"initiator_assurance": ""}, {"initiator_kind": "system"},
    {"initiator_kind": "contact"}, {"initiator_kind": "agent"}, {"initiator_user": None},
    {"ref": {"written_by": {"name": "Canopy"}}},
], ids=str)
def test_only_words_typed_in_canopys_own_chat_open_files(w, change):
    f = _file(w["chat"], w["reader"])
    turn = _turn(w["chat"], w["reader"], [f], **change)
    assert _names(turn) == []
    # And exactly today's profile: this agent's has no Bash at all, so neither has the turn.
    profile = turn_context.of_turn(turn, w["agent"]).profile.as_envelope()
    assert profile == _todays(w["agent"]) and profile["bash"] == []
    # Nor does a file that came that way open later, from canopy's chat: a Slack upload is stored under the
    # person's own account too.
    _turn(w["chat"], w["reader"], [f], age=5, **change)
    assert _names(_turn(w["chat"], w["reader"])) == []


def test_a_chat_on_a_host_site_keeps_withholding(w):
    chat = _chat(w["agent"], w["reader"], metadata={"embed_app": "labs"})
    turn = _turn(chat, w["reader"], [_file(chat, w["reader"])])
    assert _names(turn) == [] and turn_context.of_turn(turn, w["agent"]).profile.bash == []


@pytest.mark.parametrize("caps, cli, given", [
    ({"profiles": 5}, "", True), ({"profiles": 6}, "claude-code", True), ({"profiles": 4}, "", False),
    ({"profiles": 3}, "", False), ({}, "", False), ({"profiles": None}, "", False), ({"profiles": "new"}, "", False),
    # By the CLI the turn runs on, as the claim reads it.
    ({"profiles": 5, "clis": {"codex": {"signed_in": True, "profiles": 4}}}, "codex", False),
    ({"profiles": 5, "clis": {"claude-code": {"signed_in": True, "profiles": 5}}}, "codex", False),
    ({"profiles": 0, "clis": {"claude-code": {"signed_in": True, "profiles": 5}}}, "claude-code", True),
], ids=str)
def test_only_a_runner_that_reports_the_guard_is_given_the_search_and_the_files(w, caps, cli, given):
    Runner.objects.filter(pk=w["box"].pk).update(capabilities=caps)
    turn = _turn(w["chat"], w["reader"], [_file(w["chat"], w["reader"])], cli=cli)
    if not given:
        return _nothing_given(turn, w["agent"])
    out = _envelope(turn)
    assert [f["filename"] for f in out["chat_files"]] == ["visits.csv"]
    assert out["caller_context"]["capability"] == {**_todays(w["agent"]), "bash": [SEARCH_RULE]}


def test_a_turn_no_runner_holds_is_given_nothing(w):
    _nothing_given(_turn(w["chat"], w["reader"], [_file(w["chat"], w["reader"])], claimed_by=None), w["agent"])


def test_only_a_member_of_the_workspace(w):
    """Someone on the agent's access list who is not in its workspace is answered in read mode, as today."""
    stranger = User.objects.create_user("else", "else@example.org", "pw")
    chat = _chat(w["agent"], stranger)
    _nothing_given(_turn(chat, stranger, [_file(chat, stranger)]), w["agent"])


def test_the_search_is_added_after_the_mail_lines_and_takes_words_only(w):
    Agent.objects.filter(pk=w["agent"].pk).update(email="ada@example.org")
    w["agent"].refresh_from_db()
    chat = Session.objects.get(pk=w["chat"].pk)
    got = turn_context.of_turn(_turn(chat, w["reader"]), w["agent"]).profile.bash
    assert len(got) > 1 and got == [*_todays(w["agent"])["bash"], SEARCH_RULE]
    assert SEARCH_RULE.split() == ["canopy", "files", "search", "--text", "*"]


def test_through_the_real_claim_the_file_and_the_search_arrive_together(w):
    from apps.harness.claim_payload import claim_payload

    enrolled(w["box"], w["ws"])
    RunnerAssignment.objects.create(agent=w["agent"], runner=w["box"], rank=0)
    f = _file(w["chat"], w["reader"])
    turn = _turn(w["chat"], w["reader"], [f], claimed_by=None, status=Turn.QUEUED)
    Runner.objects.filter(pk=w["box"].pk).update(capabilities=_guard(4))
    assert claim.claim_next_turn(Runner.objects.get(pk=w["box"].pk)) is None    # an older guard gets no confined turn
    Runner.objects.filter(pk=w["box"].pk).update(capabilities=_guard(5))
    claimed = claim.claim_next_turn(Runner.objects.get(pk=w["box"].pk))
    assert claimed == turn
    out = claim_payload(claimed)
    assert out["caller_context"]["capability"]["bash"] == [SEARCH_RULE]
    assert [x["id"] for x in out["chat_files"]] == [str(f.pk)]
    # What `who_is_asking` says later in the turn is the same.
    assert _envelope(turn)["caller_context"]["capability"]["bash"] == [SEARCH_RULE]


@pytest.mark.parametrize("attachments", [
    "x", 7, {"id": "x"}, True, [None], ["x"], [{}], [{"id": None}], [{"id": 7}], [{"id": "not-an-id"}], [{"id": ["x"]}],
    [{"id": {"a": 1}}],
], ids=str)
def test_a_malformed_attachment_list_withholds_and_never_breaks_the_claim(w, attachments):
    good = _file(w["chat"], w["reader"])
    # Named in an earlier message of the chat, and in this one.
    old = _turn(w["chat"], w["reader"], age=5)
    Turn.objects.filter(pk=old.pk).update(origin_ref={"attachments": attachments})
    assert _envelope(_turn(w["chat"], w["reader"], ref={"attachments": attachments}))["chat_files"] == []
    # One bad entry does not take a good one with it.
    if isinstance(attachments, list):
        both = _turn(w["chat"], w["reader"], ref={"attachments": [*attachments, {"id": str(good.pk)}]})
        assert [f["id"] for f in _envelope(both)["chat_files"]] == [str(good.pk)]


def test_a_private_conversation_is_not_this_rules(w, monkeypatch):
    from apps.harness import sensitivity

    f = _file(w["chat"], w["reader"])
    turn = _turn(w["chat"], w["reader"], [f])
    assert _names(turn)
    monkeypatch.setattr(sensitivity, "is_sensitive", lambda o: True)
    assert _names(turn) == []


@pytest.mark.parametrize("stamp", ["", "labs", "session_review", "gone"])
def test_only_read_mode(w, stamp):
    assert _names(_turn(w["chat"], w["reader"], [_file(w["chat"], w["reader"])], capability=stamp)) == []


def test_an_agents_own_read_mode_is_left_as_its_admin_saved_it(w):
    """It replaces the default whole: one saved before the search existed gets neither, until an admin adds the line."""
    own = {"tools": ["Read"], "bash": [], "read_paths": ["{cwd}/docs/**"]}
    turn = _turn(w["chat"], w["reader"], [_file(w["chat"], w["reader"])], capability="ask")
    assert _names(turn)                                       # the default, under its older stored name

    def save(cap):
        w["agent"].interface = published_profiles.parse({"capabilities": {"ask": cap}})
        w["agent"].save(update_fields=["interface"])
        return Turn.objects.get(pk=turn.pk)

    assert _names(save(own)) == []
    envelope = ClaimedTurnOut.from_orm(save(own)).model_dump(mode="json")
    assert envelope["caller_context"]["capability"] == published_profiles.profile(w["agent"], "ask")
    assert envelope["caller_context"]["capability"]["bash"] == [] and envelope["chat_files"] == []
    assert _names(save({**own, "bash": ["canopy files search *"]})) == []        # only the exact line
    assert _names(save({**own, "bash": [SEARCH_RULE]})) == [("visits.csv", False)]
    # The line does not open files where the turn is not given them.
    Runner.objects.filter(pk=w["box"].pk).update(capabilities=_guard(4))
    assert _names(Turn.objects.get(pk=turn.pk)) == []


def test_the_earlier_files_are_bounded_and_newest_first(w):
    for i in range(chat_files.EARLIER_FILES + 3):
        _turn(w["chat"], w["reader"], [_file(w["chat"], w["reader"], f"f{i}.csv")], age=60 - i)
    got = _names(_turn(w["chat"], w["reader"]))
    newest = chat_files.EARLIER_FILES + 2
    assert [n for n, _ in got] == [f"f{i}.csv" for i in range(newest, newest - chat_files.EARLIER_FILES, -1)]


def test_the_published_default_app_entries_and_new_sites_do_not_hold_the_search():
    from types import SimpleNamespace

    from apps.agents import app_entries, profile_settings

    ada = SimpleNamespace(slug="ada", email="ada@example.org")
    assert SEARCH_RULE not in default_read_profile(ada, skills=[])["bash"]
    assert SEARCH_RULE not in profile_settings.new_site_defaults()["bash"]
    assert SEARCH_RULE not in app_entries.profile(ada, "x", {"app": "labs/x"})["bash"]


@pytest.mark.parametrize("who_writes", ["reader", "agent"])
def test_a_browser_session_a_token_opened_is_not_the_person_typing(w, who_writes):
    """Over real HTTP: the cookie bought with a token starts a turn graded as that token, so it opens no file."""
    from django.test import Client  # noqa: PLC0415

    from apps.harness import initiator  # noqa: PLC0415

    user = w["reader"] if who_writes == "reader" else User.objects.create_user("bot", "bot@dimagi.com", "pw")
    if who_writes == "agent":
        wsvc.ensure_member(w["ws"], user, WorkspaceMembership.EDITOR)
        Agent.objects.filter(pk=w["agent"].pk).update(user=user)
    chat = _chat(w["agent"], user)
    signed_in, minted = Client(), Client()
    signed_in.force_login(user)
    got = pat_client(user).post("/api/debug/mint-session/").json()
    minted.cookies[got["cookie_name"]] = got["cookie_value"]
    grades = []
    for c in (signed_in, minted):
        assert c.post(f"/api/canopy-sessions/{chat.pk}/send", {"text": "what does it say?"},
                      content_type="application/json").status_code in (200, 201, 202)
        turn = Turn.objects.filter(chat_session=chat).order_by("-created_at").first()
        grades.append(turn.initiator_assurance)
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert grades == [initiator.SESSION, initiator.PAT]
    turn = _turn(chat, user, [_file(chat, user)], initiator_assurance=grades[1])
    _nothing_given(turn, w["agent"])
