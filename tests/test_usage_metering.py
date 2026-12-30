"""Metering: a box's report becomes records that say who spent what and its list price, and a
workspace admin or the visitor's own site reads them (`apps/events/metering.py`)."""
from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

import pytest
from canopy_sdk import usage as wire
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.contacts import services as contacts
from apps.contacts.models import Contact
from apps.embedding import embed_apps
from apps.events import metering, pricing
from apps.events.models import SessionUsage, UsageRecord
from apps.harness import usage
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

User = get_user_model()
DAY = dt.date(2026, 12, 20)
MODEL = "claude-opus-5-6"


def _at(hour, minute=0, day=DAY):
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=dt.UTC)


def _site(ws, owner, name):
    key = ec.generate_private_key(ec.SECP256R1())
    app = embed_apps.register(user=owner, workspace_slug=ws.slug, name=name, origins=[], agents=[])
    app.public_keys = [key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()]
    app.save(update_fields=["public_keys"])
    return app, key


@pytest.fixture
def w(monkeypatch):
    monkeypatch.setattr(metering, "SETTLE", dt.timedelta(0))
    owner = User.objects.create_user("op", "op@dimagi.com", "pw")
    viewer = User.objects.create_user("vi", "vi@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="games", display_name="Games", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=viewer, workspace=ws, role=WorkspaceMembership.VIEWER)
    agent = Agent.objects.create(slug="maker", name="Maker", workspace=ws, owner=owner)
    app, key = _site(ws, owner, "game-site")
    box = Runner.objects.create(name="box", kind=Runner.EMDASH, workspace=ws, owner=owner, status=Runner.ONLINE, host="box")
    return {"owner": owner, "viewer": viewer, "ws": ws, "agent": agent, "app": app, "key": key, "box": box}


def _contact(w, sub, app=None):
    return Contact.objects.create(workspace=w["ws"], app=app or w["app"], external_id=sub, display_name=sub.title(),
                                  source=Contact.SOURCE_EMBED)


def _turn(w, session, at, cs="cs-1", **who):
    turn = Turn.objects.create(chat_session=session, prompt="x", idempotency_key=uuid.uuid4().hex, session_key=cs, **who)
    Turn.objects.filter(pk=turn.pk).update(claimed_at=at, claimed_by=w["box"])
    return turn


def _seg(at, *, out=1000, model=MODEL, **more):
    return {"at": at.isoformat(), "model": model, "messages": 1, "output_tokens": out, **more}


def _report(segments, cs="cs-1"):
    days: dict = {}
    for s in segments:
        d = days.setdefault(s["at"][:10], {"day": s["at"][:10], "model": s["model"], **dict.fromkeys(
            ("messages", *metering.TOKENS), 0)})
        for k in ("messages", *metering.TOKENS):
            d[k] += s.get(k, 0)
    return {"claude_session": cs, "repo": "", "days": list(days.values()), "segments": segments}


def _shared_chat(w):
    """One conversation two visitors and a member wrote in."""
    ana, bo = _contact(w, "ana"), _contact(w, "bo")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    turns = [_turn(w, session, _at(9), initiator_contact=ana, initiator_kind="contact"),
             _turn(w, session, _at(10), initiator_contact=bo, initiator_kind="contact"),
             _turn(w, session, _at(11), initiator_user=w["owner"])]
    segments = [_seg(_at(9, 1), out=100), _seg(_at(9, 2), out=10, model="claude-haiku-5-5"), _seg(_at(9, 30), out=50),
                _seg(_at(10, 1), out=2000), _seg(_at(11, 1), out=7)]
    usage.record(w["box"], [_report(segments)])
    return ana, bo, session, turns, segments


def _get(w, path, user="owner"):
    c = Client()
    c.force_login(w[user])
    return c.get(f"/api/workspaces/games/{path}")


def _signed(w, path=wire.SUMMARY_PATH, *, key=None, name="game-site", token=None, **query):
    from apps.host_grants import client_identity

    token = token or wire.read_token(name, key or w["key"], client_identity.public_base() + path, query, workspace="games")
    return Client().post(path, data=token, content_type="application/jwt"), token


# ---- the login check in front of it -------------------------------------------


@pytest.mark.parametrize("path", [wire.SUMMARY_PATH, wire.RECORDS_PATH])
def test_a_sites_signed_read_is_not_stopped_by_the_login_check(w, settings, path):
    """Tests run with the login check off, so only this one meets it as production does."""
    settings.REQUIRE_AUTH = True
    response, _ = _signed(w, path)
    assert response.status_code == 200, response.content
    refused = Client().post(path, data="junk", content_type="application/jwt")
    assert refused.status_code == 400, refused.content


def test_forged_reads_do_not_use_up_the_real_sites_budget(w, monkeypatch):
    monkeypatch.setattr("apps.host_grants.site_usage_api._LIMIT", 3)
    forger = ec.generate_private_key(ec.SECP256R1())
    answers = {_signed(w, key=forger)[0].status_code for _ in range(5)}
    assert answers == {401, 429}  # refused, then that address is told to wait
    real = Client(REMOTE_ADDR="203.0.113.9")
    from apps.host_grants import client_identity

    token = wire.read_token("game-site", w["key"], client_identity.public_base() + wire.SUMMARY_PATH, {}, workspace="games")
    assert real.post(wire.SUMMARY_PATH, data=token, content_type="application/jwt").status_code == 200


@pytest.mark.parametrize("name, workspace", [("game\x00site", "games"), ("game\ud800site", "games"),
                                             ("game-site", "ga\x00mes"), ("game-site", "ga\ud800mes")])
def test_a_name_the_database_cannot_be_asked_about_is_malformed(w, name, workspace):
    import base64
    import json

    claims = json.dumps({"iss": name, "canopy_workspace": workspace})
    token = ".".join(base64.urlsafe_b64encode(part).rstrip(b"=").decode()
                     for part in (b'{"alg":"ES256"}', claims.encode(), b"x"))
    response, _ = _signed(w, token=token)
    assert response.status_code == 400, response.content


def test_made_up_key_ids_refetch_a_sites_keys_only_so_often(monkeypatch):
    from apps.embedding import jwks

    fetched = []
    monkeypatch.setattr(jwks, "_fetch", lambda url: fetched.append(url) or [])
    monkeypatch.setattr(jwks, "REFETCHES", 3)
    for n in range(10):
        assert jwks.keys_for("https://site.example/jwks.json", kid=f"made-up-{n}") == []
    assert len(fetched) == 1 + 3


# ---- whose it is --------------------------------------------------------------


def test_each_turns_spend_is_the_person_who_wrote_it(w):
    ana, bo, session, turns, segments = _shared_chat(w)
    rows = {(r.turn_id, r.model): r for r in UsageRecord.objects.all()}
    first = rows[turns[0].pk, MODEL]
    assert (first.contact, first.user, first.app_name, first.external_id, first.output_tokens, first.messages) == (
        ana, None, "game-site", "ana", 150, 2)
    assert first.list_price_microusd == 150 * 20
    assert rows[turns[0].pk, "claude-haiku-5-5"].external_id == "ana"
    assert rows[turns[1].pk, MODEL].contact == bo and rows[turns[1].pk, MODEL].output_tokens == 2000
    member = rows[turns[2].pk, MODEL]
    assert (member.user, member.contact, member.app, member.agent_slug, member.session) == (
        w["owner"], None, None, "maker", session)
    # The same tokens as the per-day record.
    assert sum(r.output_tokens for r in rows.values()) == SessionUsage.objects.get().output_tokens == 2167


def test_what_a_conversation_held_before_anyone_asked_is_no_visitors(w):
    """A forked conversation carries the history it was copied from: its new visitor does not pay for it."""
    ana = _contact(w, "ana")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, session, _at(9), initiator_contact=ana, initiator_kind="contact")
    usage.record(w["box"], [_report([_seg(_at(8), out=900), _seg(_at(9, 1), out=5)])])
    assert [(r.output_tokens, r.external_id, r.user) for r in UsageRecord.objects.order_by("started_at")] == [
        (900, "", None), (5, "ana", None)]


def test_a_box_that_sends_only_days_is_counted_and_marked(w):
    ana = _contact(w, "ana")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    turn = _turn(w, session, _at(9), initiator_contact=ana, initiator_kind="contact")
    report = _report([_seg(_at(9, 1), out=5)])
    usage.record(w["box"], [{**report, "segments": []}])
    row = UsageRecord.objects.get()
    assert (row.turn, row.external_id, row.output_tokens, row.precise) == (turn, "ana", 5, False)
    usage.record(w["box"], [report])  # the updated box says it exactly: the same record, not a second
    assert UsageRecord.objects.get().pk == row.pk and UsageRecord.objects.get().precise


def test_a_visitor_their_site_erased_is_no_longer_named(w):
    ana, *_, segments = _shared_chat(w)
    contacts.erase(ana)
    usage.record(w["box"], [_report(segments)])  # and the next report hands their spend to nobody else
    assert not UsageRecord.objects.filter(external_id="ana").exists()
    row = UsageRecord.objects.get(output_tokens=150)
    assert (row.app, row.external_id, row.user) == (w["app"], "", None)
    usage.record(w["box"], [_report([*segments, _seg(_at(9, 40), out=1, model="claude-sonnet-5-6")])])
    assert UsageRecord.objects.get(output_tokens=1).app == w["app"]  # nor does more of the same turn


def test_a_visitor_erased_before_the_first_report_is_nobody(w):
    ana = _contact(w, "ana")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, session, _at(9), initiator_contact=ana, initiator_kind="contact", enqueued_by=w["owner"])
    Turn.objects.update(initiator_contact=None)
    usage.record(w["box"], [_report([_seg(_at(9, 1), out=5)])])
    assert UsageRecord.objects.get().user is None


def test_only_a_box_that_ran_the_session_may_say_what_it_spent(w):
    *_, segments = _shared_chat(w)
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    assert usage.record(other, [_report([_seg(_at(9, 1), out=999_999)])])["unknown"] == ["cs-1"]
    mine = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="mine")
    RunnerBinding.objects.create(session=mine, runner=other, transcript_id="cs-1")  # naming it does not make it theirs
    assert usage.record(other, [_report([_seg(_at(9, 1), out=999_999)])])["unknown"] == ["cs-1"]
    assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 2167
    assert SessionUsage.objects.get().output_tokens == 2167


def test_another_box_cannot_take_a_counted_session_over(w):
    """Its own turn naming the Claude session does not make the session its, nor keep the right box out."""
    *_, segments = _shared_chat(w)
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    theirs = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="theirs")
    agent = Agent.objects.create(slug="theirs", name="Theirs", workspace=w["ws"])
    turn = _turn(w, None, _at(12), agent=agent, canopy_session=theirs, initiator_user=w["viewer"])
    Turn.objects.filter(pk=turn.pk).update(claimed_by=other)
    assert usage.record(other, [_report([_seg(_at(12, 1), out=999_999)])])["unknown"] == ["cs-1"]
    assert usage.record(w["box"], [_report(segments)])["unknown"] == []
    assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 2167


def test_nor_one_counted_for_an_agent_with_no_conversation(w):
    agent = Agent.objects.create(slug="theirs", name="Theirs", workspace=w["ws"])
    _turn(w, None, _at(9), agent=w["agent"], initiator_user=w["owner"])
    report = _report([_seg(_at(9, 1), out=5)])
    usage.record(w["box"], [report])
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    turn = _turn(w, None, _at(12), agent=agent, initiator_user=w["viewer"])
    Turn.objects.filter(pk=turn.pk).update(claimed_by=other)
    assert usage.record(other, [_report([_seg(_at(12, 1), out=999_999)])])["unknown"] == ["cs-1"]
    assert usage.record(w["box"], [report])["unknown"] == []


def test_nor_one_person_anothers_project_work(w):
    _turn(w, None, _at(9), project="site", workspace=w["ws"], initiator_user=w["owner"])
    report = _report([_seg(_at(9, 1), out=5)])
    assert usage.record(w["box"], [report])["unknown"] == []
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    turn = _turn(w, None, _at(12), project="site", workspace=w["ws"], initiator_user=w["viewer"])
    Turn.objects.filter(pk=turn.pk).update(claimed_by=other)
    assert usage.record(other, [_report([_seg(_at(9, 1), out=999_999)])])["unknown"] == ["cs-1"]
    assert UsageRecord.objects.get().output_tokens == 5


@pytest.mark.parametrize("ours, theirs", [
    ({}, {}),  # each claimed by its own machine
    ({"claimed_by": None}, {"claimed_by": None}),  # sessions people opened themselves
    ({"claimed_by": None, "created_at": _at(1)}, {}),
    ({"session_key": "", "cli_session_id": "cs-1", "created_at": _at(1)}, {}),
])
def test_nor_the_same_agents_work_for_somebody_else(w, ours, theirs):
    mine = _turn(w, None, _at(9), agent=w["agent"], initiator_user=w["owner"])
    Turn.objects.filter(pk=mine.pk).update(**ours)
    report = _report([_seg(_at(9, 1), out=5)])
    assert usage.record(w["box"], [report])["unknown"] == []
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    turn = _turn(w, None, _at(12), agent=w["agent"], initiator_user=w["viewer"])
    Turn.objects.filter(pk=turn.pk).update(**{"claimed_by": other, **theirs})
    assert usage.record(other, [_report([_seg(_at(9, 1), out=999_999)])])["unknown"] == ["cs-1"]
    assert usage.record(w["box"], [report])["unknown"] == []
    assert (UsageRecord.objects.get().user, UsageRecord.objects.get().output_tokens) == (w["owner"], 5)


def test_an_agents_own_close_out_is_not_the_box_owners(w):
    turn = _turn(w, None, _at(9), cs="", agent=w["agent"], initiator_agent="maker", initiator_kind="agent")
    Turn.objects.filter(pk=turn.pk).update(claimed_by=None, claimed_at=None, cli_session_id="cs-1")
    from apps.harness import usage as module
    real, module.agents_routed_to = module.agents_routed_to, lambda _runner: [w["agent"]]
    try:
        assert usage.record(w["box"], [_report([_seg(_at(9, 1), out=5)])])["unknown"] == []
    finally:
        module.agents_routed_to = real
    row = UsageRecord.objects.get()
    assert (row.user, row.asked_by_agent) == (None, "maker")


def test_a_mail_threads_work_that_moved_boxes_is_still_counted(w):
    thread, work = (Session.objects.create(workspace=w["ws"], agent=w["agent"], title=t) for t in ("thread", "work"))
    _turn(w, thread, _at(9), canopy_session=work, initiator_user=w["owner"])
    usage.record(w["box"], [_report([_seg(_at(9, 1), out=5)])])
    second = Runner.objects.create(name="second", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                   status=Runner.ONLINE, host="second")
    turn = _turn(w, None, _at(12), canopy_session=work, agent=w["agent"], initiator_user=w["owner"])
    Turn.objects.filter(pk=turn.pk).update(claimed_by=second)
    assert usage.record(second, [_report([_seg(_at(9, 1), out=5), _seg(_at(12, 1), out=6)])])["unknown"] == []
    assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 11


def test_a_session_no_box_is_known_for_is_counted_only_from_its_persons_machine(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    turn = _turn(w, session, _at(9), initiator_user=w["owner"])
    Turn.objects.filter(pk=turn.pk).update(claimed_by=None)  # as a session a person opened themselves is kept
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, workspace=w["ws"], owner=w["viewer"],
                                  status=Runner.ONLINE, host="other")
    report = _report([_seg(_at(9, 1), out=5)])
    assert usage.record(other, [report])["unknown"] == ["cs-1"]
    assert usage.record(w["box"], [report])["unknown"] == []


def test_a_wrong_clock_never_holds_later_reports_back(w):
    *_, segments = _shared_chat(w)
    usage.record(w["box"], [{**_report(segments[:1]), "last_at": "2099-01-01T00:00:00Z"}])
    usage.record(w["box"], [{**_report(segments), "last_at": _at(11, 1).isoformat()}])
    assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 2167


def test_a_session_too_long_to_send_exactly_is_still_counted(w):
    *_, segments = _shared_chat(w)
    for odd in ({"merged": True}, {"at": "garbage"}):
        more = _report([*segments, _seg(_at(11, 5), out=500)])
        more["segments"][-1].update(odd)
        usage.record(w["box"], [more])
        assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 2667


def test_a_machine_enrolled_again_may_still_report(w):
    *_, segments = _shared_chat(w)
    again = Runner.objects.create(name="box-2", kind=Runner.EMDASH, workspace=w["ws"], owner=w["owner"],
                                  status=Runner.ONLINE, host="box")
    assert usage.record(again, [_report(segments)])["unknown"] == []


def test_an_older_copy_of_a_transcript_changes_nothing(w):
    *_, segments = _shared_chat(w)
    newest = {**_report(segments), "last_at": _at(11, 1).isoformat()}
    usage.record(w["box"], [newest, {**_report(segments[:2]), "last_at": _at(9, 2).isoformat()}])
    assert sum(UsageRecord.objects.values_list("output_tokens", flat=True)) == 2167


def test_work_a_turn_left_running_stays_that_turns(w):
    ana, bo = _contact(w, "ana"), _contact(w, "bo")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    for at, who in ((_at(9), ana), (_at(10), bo)):
        _turn(w, session, at, initiator_contact=who, initiator_kind="contact")
    usage.record(w["box"], [_report([_seg(_at(10, 5), out=7, asked_at=_at(9, 5).isoformat()), _seg(_at(10, 1), out=3)])])
    assert {(r.external_id, r.output_tokens) for r in UsageRecord.objects.all()} == {("ana", 7), ("bo", 3)}


def test_a_day_two_people_shared_is_charged_to_neither_when_only_the_day_is_known(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    for at, sub in ((_at(9), "ana"), (_at(10), "bo")):
        _turn(w, session, at, initiator_contact=_contact(w, sub), initiator_kind="contact")
    usage.record(w["box"], [{**_report([_seg(_at(10, 1), out=5)]), "segments": []}])
    row = UsageRecord.objects.get()
    assert (row.external_id, row.user, row.output_tokens) == ("", None, 5)
    # Nor when a very long session counts prompts together.
    usage.record(w["box"], [_report([_seg(_at(10, 1), out=5, merged=True)])])
    assert UsageRecord.objects.get().external_id == ""


def test_what_an_agent_asked_for_is_that_agents(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, None, _at(9), agent=w["agent"], canopy_session=session, initiator_agent="helper", initiator_kind="agent")
    usage.record(w["box"], [_report([_seg(_at(9, 1), out=5)])])
    row = UsageRecord.objects.get()
    assert (row.asked_by_agent, row.user, row.session) == ("helper", None, session)
    groups = _get(w, "usage?since=2026-12-20&until=2026-12-20").json()["groups"]
    assert [(g["kind"], g["key"]) for g in groups] == [("agent", "helper")]


def test_one_bad_session_never_holds_up_the_rest(w):
    _shared_chat(w)
    ana = Contact.objects.get(external_id="ana")
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, session, _at(9), cs="cs-2", initiator_contact=ana, initiator_kind="contact")
    odd = _report([_seg(_at(9, 1), out=5)], cs="cs-2")
    odd["segments"][0]["at"] = "2026-13-45T00:00:00Z"  # not a time: the day still counts
    bad = _report([_seg(_at(9, 1), out=6)])
    bad["days"][0]["day"] = "not a day"
    assert usage.record(w["box"], [bad, odd]) == {"stored": 1, "matched": 1, "unknown": ["cs-1"]}
    assert UsageRecord.objects.get(claude_session="cs-2").output_tokens == 5


def test_a_sites_own_claude_calls_are_counted(w):
    def call(model, **usage):
        metering.write_site_call(w["app"], {"model": model, "usage": usage})

    metering.write_site_call(w["app"], {})  # nothing answered, nothing spent
    call(MODEL, input_tokens=10, output_tokens=2)
    call("claude-haiku-5-5", input_tokens=200_000)  # over the prompt size that costs more
    assert [(r.source, r.app_name, r.list_price_microusd) for r in UsageRecord.objects.order_by("pk")] == [
        ("site_call", "game-site", 80), ("site_call", "game-site", 100_000)]


# ---- the list price -----------------------------------------------------------


@pytest.mark.parametrize("model, kw, micro", [
    ("claude-opus-5-6", dict(input_tokens=1000, output_tokens=100, cache_read_tokens=10_000), 4000 + 2000 + 2000),
    ("claude-opus-5-6", dict(cache_creation_tokens=100, cache_1h_tokens=60), 40 * 5 + 60 * 8),
    ("claude-opus-5-6[1m]", dict(output_tokens=1, fast=True), 40),
    ("claude-haiku-4-5-20251001", dict(output_tokens=1), 5),
    ("claude-haiku-5-5", dict(output_tokens=10), 5),
    ("claude-haiku-5-5", dict(output_tokens=10, long_prompt=True), 25),
    ("claude-fable-5-2", dict(web_searches=1), 10_000),
])
def test_the_published_prices(model, kw, micro):
    assert pricing.list_price(model, DAY, **kw) == Decimal(micro)


def test_a_model_with_no_price_is_said_never_guessed(w):
    assert pricing.list_price("claude-next-9", DAY, output_tokens=1) is None
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, session, _at(9), initiator_user=w["owner"])
    usage.record(w["box"], [_report([_seg(_at(9, 1), model="claude-next-9")])])
    totals = _get(w, "usage?since=2026-12-20&until=2026-12-20").json()["totals"]
    assert (totals["list_price_microusd"], totals["unpriced_messages"], totals["output_tokens"]) == (0, 1, 1000)


# ---- a workspace reads it -----------------------------------------------------


def test_the_summary_groups_by_person_and_only_an_admin_reads_it(w):
    _shared_chat(w)
    span = "since=2026-12-19&until=2026-12-20"
    body = _get(w, f"usage?{span}").json()
    assert [(g["kind"], g["site"], g["key"], g["output_tokens"]) for g in body["groups"]] == [
        ("visitor", "game-site", "bo", 2000), ("visitor", "game-site", "ana", 160),
        ("member", "", str(w["owner"].pk), 7)]
    assert body["totals"]["turns"] == 3 and [d["output_tokens"] for d in body["days"]] == [0, 2167]
    for by, keys in (("agent", ["maker"]), ("site", ["game-site", ""]), ("model", [MODEL, "claude-haiku-5-5"]),
                     ("day", ["2026-12-20"])):
        assert [g["key"] for g in _get(w, f"usage?{span}&group_by={by}").json()["groups"]] == keys
    assert len(_get(w, f"usage?{span}&group_by=conversation").json()["groups"]) == 1
    assert _get(w, f"usage?{span}&sub=ana").json()["totals"]["output_tokens"] == 160
    assert _get(w, "usage?group_by=nobody").status_code == 422
    assert _get(w, "usage?since=2026-12-20&until=2026-12-19").status_code == 422
    assert _get(w, "usage", user="viewer").status_code == _get(w, "usage/records", user="viewer").status_code == 403


def test_records_are_read_as_they_change_and_never_twice_for_nothing(w):
    *_, segments = _shared_chat(w)
    seen, after, pages = {}, "", 0
    while True:
        page = _get(w, f"usage/records?limit=2&after={after}").json()
        seen.update({r["id"]: r for r in page["records"]})
        after, pages = page["next_cursor"], pages + 1
        if not page["more"]:
            break
    assert (len(seen), pages) == (4, 2)
    usage.record(w["box"], [_report(segments)])  # the same report again changes nothing
    assert _get(w, f"usage/records?after={after}").json()["records"] == []
    usage.record(w["box"], [_report([*segments, _seg(_at(11, 5), out=3)])])  # the last turn went on
    changed = _get(w, f"usage/records?after={after}").json()["records"]
    assert [r["output_tokens"] for r in changed] == [10] and changed[0]["id"] in seen
    usage.record(w["box"], [_report(segments[:3])])  # what a report no longer holds goes to zero
    gone = _get(w, f"usage/records?after={after}").json()["records"]
    assert sorted((r["sub"], r["output_tokens"], r["list_price_microusd"]) for r in gone) == [("", 0, 0), ("bo", 0, 0)]
    assert _get(w, "usage/records?after=junk").status_code == 422


# ---- a site reads its own -----------------------------------------------------


def test_a_site_reads_its_own_visitors_and_nobody_elses(w):
    _shared_chat(w)
    other, other_key = _site(w["ws"], w["owner"], "other-site")
    cy = _contact(w, "ana", app=other)  # the same id on another site is another person
    session = Session.objects.create(workspace=w["ws"], agent=w["agent"], title="t")
    _turn(w, session, _at(12), cs="cs-2", initiator_contact=cy, initiator_kind="contact")
    usage.record(w["box"], [_report([_seg(_at(12, 1), out=5)], cs="cs-2")])

    r, _ = _signed(w, since="2026-12-20", until="2026-12-20", sub="ana")
    assert r.status_code == 200, r.content
    assert (r.json()["sub"], r.json()["totals"]["output_tokens"]) == ("ana", 160)
    everyone = _signed(w, since="2026-12-20", until="2026-12-20")[0].json()
    assert [g["key"] for g in everyone["groups"]] == ["bo", "ana"]
    assert _signed(w, key=other_key, name="other-site", since="2026-12-20")[0].json()["totals"]["output_tokens"] == 5
    records = _signed(w, wire.RECORDS_PATH)[0].json()["records"]
    assert {r["sub"] for r in records} == {"ana", "bo"}
    assert not {"person", "workspace", "site"} & set(records[0])


def test_a_sites_read_must_be_its_own_fresh_signature(w):
    ok, token = _signed(w)
    assert ok.status_code == 200
    assert _signed(w, token=token)[0].status_code == 401  # used once
    assert _signed(w, key=ec.generate_private_key(ec.SECP256R1()))[0].status_code == 401
    assert _signed(w, wire.RECORDS_PATH, token=wire.read_token(
        "game-site", w["key"], "https://elsewhere.example.org/api/sites/usage", {}, workspace="games"))[0].status_code == 401
    assert _signed(w, group_by="site")[0].status_code == 400
    assert _signed(w, since="yesterday"[:10])[0].status_code == 400
    for query in ({"site": "other-site"}, {"sub": ""}, {"sub": None}, {"sub": "\ud800"}):
        with pytest.raises(wire.UsageError):
            wire.check_query(query)
