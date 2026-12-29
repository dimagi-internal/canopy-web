"""A report an agent's session posts into the conversation it came from is that agent's, everywhere.

The turn it starts still runs for the person the work belongs to, with their access: that decides what the
turn may do. Who WROTE the line is another question, and the answer is never that person: the chat's row, the
lists of sends still on their way, an export, the live frame, the caller envelope, and the line a runner puts
over a message it delivers into a running turn all name the reporting agent and say it is automatic
(`harness.initiator.WRITTEN_BY`, `canopy_sessions.authorship`). A person reporting from their own browser is
still its author."""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest
from django.utils import timezone
from ninja.errors import HttpError

from apps.canopy_sessions import (
    authorship,
    exports,
    handoff,
    presence,
    send,
    staleness,
    transcript_ingest,
    transcript_read,
)
from apps.canopy_sessions import services as chat
from apps.canopy_sessions.models import Message, Session, SessionParticipant
from apps.harness import act_as, caller_context, caller_tokens, dispatch_approval, turn_asker
from apps.harness import initiator as who
from apps.harness.models import ActAsGrant, Turn
from apps.harness.schemas import TurnIn
from apps.harness.turn_close import close_turn
from apps.slack import status as slack_status
from tests.fixtures.accounts import logged_in
from tests.fixtures.mcp_calls import as_pat_of, call_tool
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_client, pat_client

from .fixtures.session_ownership import (  # noqa: F401 — the fixture
    _dispatched_turn,
    _managed_child,
    _reports_in_parent,
    w,
)

pytestmark = pytest.mark.django_db
_WORLD = w
ROOT = pathlib.Path(__file__).resolve().parent.parent
HAL = {"name": "Hal", "agent": "hal"}


@pytest.fixture(scope="module")
def rider_prompt():
    """The cloud runner's own function: what the model reads when a message lands mid-turn."""
    name = "cloud_runner_report_prompt"
    spec = importlib.util.spec_from_file_location(name, ROOT / "runner/ec2/cloud_runner.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module._rider_prompt
    sys.modules.pop(name, None)


def _post(client, **body):
    r = client.post("/api/canopy-sessions/lineage/report-back", {"summary": "Built it.", **body},
                    content_type="application/json")
    assert r.status_code == 200, r.content
    return r


def _branch(w, *, agent="hal"):
    """A conversation jj has with `agent`, taken out of the parent: nobody manages it."""
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"] if agent else None, created_by=w["jj"],
                                   project="" if agent else "some-repo", title="branch", parent_session=w["parent"], parent_turn=w["turn"])
    SessionParticipant.objects.create(session=child, user=w["jj"], role=SessionParticipant.OWNER)
    return child, asked_turn(w["jj"], chat_session=child, prompt="build it", status=Turn.RUNNING,
                             claimed_by=w["box"], initiator_assurance="session")


def _managed(w):
    turn = _dispatched_turn(_managed_child(w), w)
    _post(pat_client(w["hal"].user), turn_id=str(turn.pk))


def _relayed(w, run_on_commit):
    turn = _dispatched_turn(_managed_child(w), w)
    r = pat_client(w["hal"].user).post(
        "/api/agents/hal/turns/", {"cli_session_id": "c1", "title": "Built", "summary": "PR merged.",
                                   "turn_id": str(turn.pk)}, content_type="application/json")
    assert r.status_code == 201, r.content
    with run_on_commit(execute=True):
        assert close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])


def _own_turn(w):
    _child, turn = _branch(w)
    _post(pat_client(w["hal"].user), turn_id=str(turn.pk))


def _over_mcp(w):
    _child, turn = _branch(w)
    with as_pat_of(w["jj"]):
        call_tool("report_back_to_parent", {"turn_id": str(turn.pk), "summary": "Built it."})


def _persons_token_naming_the_turn(w):
    _child, turn = _branch(w)
    _post(pat_client(w["jj"]), turn_id=str(turn.pk))


def _persons_token_from_inside_the_session(w):
    child, turn = _branch(w)
    _post(pat_client(w["jj"], HTTP_X_CANOPY_PARENT_SESSION=str(child.pk)), session_id=str(child.pk))


WAYS = {f.__name__.strip("_"): f for f in (_managed, _relayed, _own_turn, _over_mcp,
                                           _persons_token_naming_the_turn, _persons_token_from_inside_the_session)}
#: Whose access the report's turn runs with, as before: the person's own kind only where it already was.
KIND = {"managed": "system", "relayed": "system"}


@pytest.fixture(autouse=True)
def _the_transcript_is_the_ledger(request):
    if "w" in request.fixturenames:
        world = request.getfixturevalue("w")
        world["parent"].metadata = {**(world["parent"].metadata or {}), chat.TRANSCRIPT_SOURCED: True}
        world["parent"].save(update_fields=["metadata"])


@pytest.fixture(params=WAYS)
def report(request, w, django_capture_on_commit_callbacks):  # noqa: F811
    way = WAYS[request.param]
    way(w, django_capture_on_commit_callbacks) if way is _relayed else way(w)
    turn = _reports_in_parent(w).get()
    assert (turn.initiator_kind, turn.initiator_user) == (KIND.get(request.param, "user"), w["jj"])
    return turn


def test_no_list_or_row_says_the_person_wrote_it(w, report):  # noqa: F811
    parent = w["parent"]
    assert [q["author"] for q in send.queued_messages(parent)] == [HAL]
    text = report.prompt.replace("\n", "")          # as a laptop types it
    transcript_ingest.persist_transcript_rows(
        parent, [{"index": 7, "role": "user", "text": text, "content": {"text": text}}])
    row = Message.objects.get(session=parent, turn_index=7)
    assert (row.author, row.typed, row.source_turn_id) == (HAL, False, report.pk)
    assert transcript_read.is_automatic(row)
    assert exports._speaker(row) == handoff._speaker(row) == "Hal (automatic)"
    assert transcript_read._author(row.author) == HAL
    assert send.queued_messages(parent) == []


def test_the_chats_own_ledger_row_is_the_agents(w):  # noqa: F811
    """A conversation whose rows canopy writes at the send, not from a transcript."""
    w["parent"].metadata = {}
    w["parent"].save(update_fields=["metadata"])
    _own_turn(w)
    row = Message.objects.get(session=w["parent"], role=Message.USER)
    assert (row.author, row.typed) == (HAL, False)


def test_a_running_turn_is_told_the_agent_sent_it(w, report, rider_prompt):  # noqa: F811
    told = rider_prompt({"prompt": report.prompt, "initiator": who.describe(report)})
    line = told.splitlines()[0]
    assert "Hal" in line and "automatic" in line, line
    assert "jj" not in line and w["jj"].email not in line, line
    assert authorship.as_sent(told) == report.prompt


def test_the_envelope_and_slack_name_the_agent(w, report):  # noqa: F811
    assert caller_context.build(report)["who"]["written_by"] == HAL
    header = slack_status._header(report).partition(": _")[0]      # before the preview of the words
    assert "Hal" in header and "automatic" in header and w["jj"].email not in header


def test_it_is_not_counted_as_the_person_speaking(w, report):  # noqa: F811
    assert not Turn.objects.filter(staleness.person_turn_q(), pk=report.pk).exists()


def test_a_person_reporting_from_their_browser_is_its_author(w, rider_prompt):  # noqa: F811
    child, _turn = _branch(w)
    _post(logged_in(w["jj"]), session_id=str(child.pk))
    report = _reports_in_parent(w).get()
    [queued] = send.queued_messages(w["parent"])
    assert queued["author"]["user_id"] == w["jj"].pk
    described = who.describe(report)
    assert described["written_by"] is None
    assert w["jj"].email in rider_prompt({"prompt": "x", "initiator": described}).splitlines()[0]


def test_an_act_as_token_reports_as_the_agent_holding_it(w):  # noqa: F811
    child, turn = _branch(w)
    now = timezone.now()
    grant = ActAsGrant.objects.create(
        turn=turn, person=w["jj"], agent=w["hal"], login_session=child, login_token_id=1, reason="x",
        requested_scope="write", scope="write", status=ActAsGrant.APPROVED, approved_at=now, decided_at=now,
        request_expires_at=now + act_as.REQUEST_TTL, expires_at=now + act_as.LIFETIME)
    _post(bearer_client(act_as.collect_token(grant)), session_id=str(child.pk))
    assert who.written_by(_reports_in_parent(w).get()) == HAL


def test_a_chat_with_no_agent_reports_as_a_session_not_as_the_person(w):  # noqa: F811
    child, turn = _branch(w, agent=None)
    _post(bearer_client(caller_tokens.mint(turn, scoped=True)), session_id=str(child.pk))
    [queued] = send.queued_messages(w["parent"])
    assert "user_id" not in queued["author"] and queued["author"]["name"] == "A session"


def test_the_runner_names_canopy_for_canopys_own_news(w, rider_prompt):  # noqa: F811
    turn = asked_turn(w["jj"], chat_session=w["parent"], prompt="A session went idle", initiator_kind="system",
                      initiator_via="child_idle", initiator_assurance="internal")
    line = rider_prompt({"prompt": turn.prompt, "initiator": who.describe(turn)}).splitlines()[0]
    assert "canopy" in line.lower().removeprefix("[canopy]") and w["jj"].email not in line


def test_nobody_else_can_say_who_wrote_a_turn(w):  # noqa: F811
    """The mark is canopy's: a caller's copy in `origin_ref` is dropped."""
    r = pat_client(w["jj"]).post("/api/harness/turns/", {
        "agent_slug": "hal", "prompt": "hi", "origin": "api", "idempotency_key": "k1",
        "origin_ref": {who.WRITTEN_BY: {"name": "Ada", "agent": "ada"}}}, content_type="application/json")
    assert r.status_code in (200, 201), r.content
    turn = Turn.objects.get(prompt="hi")
    assert who.written_by(turn) is None and who.WRITTEN_BY not in turn.origin_ref


def test_a_stored_line_by_the_person_still_reads_as_theirs(w):  # noqa: F811
    _m, turn = send.send_message(session=w["parent"], text="and then?", user=w["jj"], client_id="c9")
    assert authorship.author_of(turn)["user_id"] == w["jj"].pk
    assert who.written_by(turn) is None


def test_a_report_is_never_the_persons_presence_or_yes(w, report, rf, monkeypatch):  # noqa: F811
    """The turn it starts asks for no write as an attended one, and carries no approval of theirs to another agent."""
    monkeypatch.setattr(presence, "is_present", lambda *a: True)
    Turn.objects.filter(pk=report.pk).update(origin=Turn.ORIGIN_CANOPY_WEB_CHAT, status=Turn.RUNNING,
                                             claimed_by=w["box"], initiator_assurance="session", turn_mode="auto")
    report.refresh_from_db()
    for live in (True, False):
        assert not act_as.attended_by(report, w["jj"], live=live)
        assert "unreviewed" in act_as.unreviewed_write_refusal(report, "write", person=w["jj"], live=live)
    request = rf.post("/")
    request.user = w["ada_login"]
    setattr(request.user, turn_asker.ATTR, turn_asker.OnBehalf(user=w["jj"], turn=report, agent=w["ada"]))
    payload = TurnIn(origin="api", prompt="x", idempotency_key="k", agent_slug="hal", approved="send it")
    with pytest.raises(HttpError) as exc:
        dispatch_approval.check(request, payload, agent=w["hal"])
    assert exc.value.status_code == 403 and "did not ask in the turn" in str(exc.value)


def test_the_persons_own_message_still_is(w, rf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(presence, "is_present", lambda *a: True)
    turn = w["turn"]
    assert act_as.attended_by(turn, w["jj"], live=True)
    request = rf.post("/")
    request.user = w["ada_login"]
    setattr(request.user, turn_asker.ATTR, turn_asker.OnBehalf(user=w["jj"], turn=turn, agent=w["ada"]))
    payload = TurnIn(origin="api", prompt="x", idempotency_key="k", agent_slug="hal", approved="send it")
    assert dispatch_approval.check(request, payload, agent=w["hal"])["scope"] == "send it"
