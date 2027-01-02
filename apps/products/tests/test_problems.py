"""A product's problems: what its error reports become, who gets the work, and how little of it there is."""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import uuid
from pathlib import Path

import pytest
from canopy_sdk import errors as sdk
from canopy_sdk.products import ProductClient
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import alert_work, auto_debug, turn_agent_tokens
from apps.harness.models import FailureInvestigation, Runner, Turn
from apps.products import own_errors, problem_work, problems
from apps.products import canopy_usage
from apps.products.models import ErrorFeed, Product, ProductArea, ProductKey, ProductProblem
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as as_user
from tests.fixtures.built_once import built_once
from tests.fixtures.http_calls import post_json as post
from tests.fixtures.repair_agent import looks_into_failures
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_headers

User = get_user_model()
Inv = FailureInvestigation
HERE = Path(__file__).resolve().parent


@built_once
def world(db):
    owner = User.objects.create(username="owner", email="owner@x.org")
    viewer = User.objects.create(username="viewer", email="viewer@x.org")
    login = User.objects.create(username="keeper", email="keeper@x.org")
    acme = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    for user, role in ((owner, "owner"), (viewer, "viewer"), (login, "editor")):
        WorkspaceMembership.objects.create(workspace=acme, user=user, role=role)
    keeper = Agent.objects.create(slug="keeper", name="Keeper", workspace=acme, owner=owner, user=login)
    shop = Product.objects.create(slug="shop", name="Shop", workspace=acme, responder=keeper, repos=["shop"])
    ProductArea.objects.create(product=shop, key="reviews", name="Reviews", status="confirmed",
                               matchers={"code": ["shop/**", "shop/reviews/**"]})
    ProductArea.objects.create(product=shop, key="pay", name="Pay", status="confirmed", matchers={"code": ["shop/pay/**"]})
    return {"owner": owner, "viewer": viewer, "login": login, "keeper": keeper, "shop": shop, "acme": acme}


def problem(type="KeyRefusedError", file="shop/reviews/ai.py", function="review", count=1, at=None, **kw):
    at = (at or timezone.now()).isoformat()
    return {"type": type, "file": file, "function": function, "line": 7, "count": count, "first_at": at, "last_at": at,
            "frames": [{"file": "shop/jobs.py", "function": "nightly", "line": 3},
                       {"file": file, "function": function, "line": 7}], **kw}


def report(world, *found, release="r1", now=None, **kw):
    return problem_work.ingest(world["shop"], {"product": "shop", "report_id": uuid.uuid4().hex, "release": release,
                                           "problems": list(found), **kw}, now=now)


def _decide(row, status, **kw):
    return problem_work.decide(ProductProblem.objects.get(pk=row.pk), status, **kw)


def turns():
    return Turn.objects.filter(initiator_via=auto_debug.PRODUCT_VIA).order_by("created_at")


# ---- the failure this exists for ---------------------------------------------------


class KeyRefusedError(Exception):
    status_code = 401


def _ask_the_model():
    raise KeyRefusedError("invalid x-api-key sk-live-1 for pat@example.org")


def _review_each(n):
    log = logging.getLogger("shop.reviews")
    for _ in range(n):
        try:
            _ask_the_model()
        except KeyRefusedError as exc:      # caught, logged, and the job "succeeds"
            log.error("review failed: %s", exc)


def _run_job(n):
    job = threading.Thread(target=_review_each, args=(n,))
    job.start()
    job.join()


@pytest.fixture
def product_process(world, monkeypatch):
    """The product, as its own process would be: the SDK's reporter, sending over canopy's real route."""
    _, raw = ProductKey.mint(world["shop"], by=world["owner"])
    http = Client()

    def send(method, url, body, headers):
        r = http.generic(method, url.removeprefix("https://canopy.example.org"), body, content_type="application/json",
                         HTTP_AUTHORIZATION=headers["Authorization"])
        return r.status_code, r.content
    monkeypatch.setattr(sdk.Reporter, "start", lambda self: None)
    yield sdk.install(ProductClient("shop", canopy_url="https://canopy.example.org", key=raw, send=send),
                      release="r1", root=str(HERE))
    sdk.uninstall()


def test_a_refused_key_in_a_background_job_is_one_problem_one_alert_and_comes_back(world, product_process):
    _run_job(60)
    assert product_process.send()
    _run_job(60)
    assert product_process.send()

    row = ProductProblem.objects.get()
    assert (row.count, row.status, row.function, row.last_release) == (120, "open", "_ask_the_model", "r1")
    assert row.type.endswith("KeyRefusedError") and [f["function"] for f in row.frames][-2:] == [
        "_review_each", "_ask_the_model"]
    alert = Alert.objects.get()
    assert (alert.status, alert.handler_agent) == (Alert.OPEN, world["keeper"]) and "KeyRefusedError" in alert.details
    turn = turns().get()
    assert turn.agent == world["keeper"] and f"/investigations/{row.investigation_id}" not in turn.prompt
    kept = json.dumps([row.frames, row.type, row.investigation.sample_note, alert.title, alert.body, alert.details, turn.prompt])
    for said in ("sk-live-1", "pat@example.org", "x-api-key", "review failed"):
        assert said not in kept
    assert mail.outbox == []                                    # an agent has it: nobody is told

    c = as_user(world["login"])                                 # its agent fixes it
    r = post(c, f"/api/harness/failure-investigations/{row.investigation_id}/resolve", {"note": "Replaced the key.", "still_broken": "", "could_repeat": ""})
    assert r.status_code == 200, r.content
    row.refresh_from_db()
    alert.refresh_from_db()
    assert (row.status, row.decided_note, alert.status) == ("fixed", "Replaced the key.", Alert.RESOLVED)

    _run_job(5)                                                 # and it is refused again
    assert product_process.send()
    row.refresh_from_db()
    alert.refresh_from_db()
    assert (row.status, row.why, row.returns, row.count) == ("open", "returned", 1, 125)
    assert ProductProblem.objects.count() == Inv.objects.count() == Alert.objects.count() == 1
    assert alert.status == Alert.OPEN and "back after it was fixed" in alert.details


# ---- what is stored ------------------------------------------------------------------


def test_the_same_place_is_one_problem_and_another_place_is_another(world):
    report(world, problem(count=3))
    report(world, problem(count=2, line=99), problem(function="other_fn"), problem(type="TimeoutError"))
    assert ProductProblem.objects.count() == 3
    row = ProductProblem.objects.get(type="KeyRefusedError", function="review")
    assert (row.count, row.line, sum(row.days.values()), row.area_key) == (5, 99, 5, "reviews")


def test_a_report_sent_again_counts_once(world):
    body = {"product": "shop", "report_id": "a" * 32, "problems": [problem(count=4)]}
    assert problem_work.ingest(world["shop"], body).stored == 1
    assert problem_work.ingest(world["shop"], body).again
    assert ProductProblem.objects.get().count == 4


def test_the_area_is_the_products_word_else_the_closest_claim_on_its_code(world):
    report(world, problem(area="pay"), problem(function="b", area="not-ours"),
           problem(function="c", file="lib/http.py"), problem(function="d", file="shop/pay/card.py"))
    assert dict(ProductProblem.objects.values_list("function", "area_key")) == {
        "review": "pay", "b": "reviews", "c": "reviews", "d": "pay"}


def test_a_products_clock_is_not_trusted(world):
    now = timezone.now()
    report(world, problem(at=now + dt.timedelta(days=9)), problem(function="b", at=now - dt.timedelta(days=900)))
    for row in ProductProblem.objects.all():
        assert now - problems.OLDEST - dt.timedelta(seconds=5) <= row.first_seen_at <= row.last_seen_at <= timezone.now()


def test_a_full_product_makes_room_by_forgetting_what_was_fixed_longest_ago(world, monkeypatch):
    monkeypatch.setattr(problems, "MOST_PROBLEMS", 2)
    assert report(world, problem(function="a"), problem(function="b")).not_kept == 0
    got = report(world, problem(function="c"), problem(function="a"))
    assert (got.stored, got.not_kept) == (1, 1)                 # what is open is never given up
    full = lambda: as_user(world["viewer"]).get("/api/products/shop/problems").json()["full"]  # noqa: E731
    assert full() is True
    _decide(ProductProblem.objects.get(function="b"), "fixed")
    assert full() is False
    assert report(world, problem(function="c")).not_kept == 0
    assert set(ProductProblem.objects.values_list("function", flat=True)) == {"a", "c"}


@pytest.mark.parametrize("extra", [{"message": "invalid key"}, {"locals": {"k": 1}}, {"user": "pat"}, {"body": "x"}])
def test_the_route_refuses_any_other_field_and_a_person(world, extra):
    _, raw = ProductKey.mint(world["shop"], by=world["owner"])
    auth = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    body = {"product": "shop", "report_id": "b" * 32, "problems": [{**problem(), **extra}]}
    assert post(Client(), "/api/product/v1/errors", body, **auth).status_code == 422
    body["problems"] = [problem(type="it said no to pat")]
    assert post(Client(), "/api/product/v1/errors", body, **auth).status_code == 422
    assert post(Client(), "/api/product/v1/errors", {**body, "problems": [], "product": "other"},
                **auth).status_code == 422
    assert not ProductProblem.objects.exists() and not ErrorFeed.objects.exists()
    assert post(as_user(world["owner"]), "/api/product/v1/errors", body).status_code == 401


GOOD = {"product": "shop", "report_id": "c" * 32, "problems": []}
PLACE = {"file": "shop/a.py", "function": "f", "line": 1}


def _with(**kw):
    return {**GOOD, "problems": [{**problem(), **kw}]}


@pytest.mark.parametrize(("body", "ok"), [
    (GOOD, True), ({**GOOD, "source": "web", "release": "4f2c1e9"}, True), ({**GOOD, "source": "", "release": ""}, True),
    ({**GOOD, "source": "installed"}, True), (_with(area="pay", request_id="req-0001"), True),
    (_with(area="", request_id=""), True), (_with(frames=[PLACE] * (sdk.MAX_FRAMES + 1)), True),
    (_with(frames=[]), True), (_with(count=sdk.MAX_COUNT), True),
    ({**GOOD, "problems": [problem()] * sdk.MAX_PROBLEMS}, True),
    ({**GOOD, "problems": [problem()] * (sdk.MAX_PROBLEMS + 1)}, False),
    (_with(frames=[PLACE] * (sdk.MAX_FRAMES + 2)), False), (_with(frames=[{**PLACE, "code": "x = 1"}]), False),
    (_with(count=0), False), (_with(count=sdk.MAX_COUNT + 1), False), (_with(count=True), False),
    (_with(count="3"), False), (_with(line=-1), False), (_with(line=1.5), False),
    (_with(type="Bad\n"), False), (_with(type=" Bad"), False), (_with(type="Bad 1"), False),
    (_with(file="../etc/passwd"), False), (_with(file="/abs.py"), False), (_with(function="call 5551234567"), False),
    (_with(first_at="yesterday"), False), (_with(last_at="2026-12-20T10:00:00"), False), (_with(last_at=5), False),
    (_with(area="Not An Area"), False), (_with(area=None), False), (_with(request_id="x"), False),
    ({**GOOD, "source": "phone"}, False), ({**GOOD, "source": None}, False), ({**GOOD, "release": None}, False),
    ({**GOOD, "report_id": "nope"}, False), ({**GOOD, "user": "pat"}, False),
    ({k: v for k, v in GOOD.items() if k != "report_id"}, False), ({**GOOD, "problems": None}, False),
])
def test_the_sdk_and_the_route_take_and_refuse_the_same_reports(world, body, ok):
    """The SDK's `check_report` is the contract; the route's schema documents it and must not be a second one."""
    try:
        sdk.check_report(body)
        taken = True
    except ValueError:
        taken = False
    _, raw = ProductKey.mint(world["shop"], by=world["owner"])
    r = post(Client(), "/api/product/v1/errors", body, HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert (taken, r.status_code) == (ok, 200 if ok else 422), r.content


# ---- fixed, ignored ------------------------------------------------------------------


def test_fixed_in_code_only_counts_until_a_new_release_runs(world):
    report(world, problem(), release="r1")
    row = ProductProblem.objects.get()
    auto_debug.resolve(row.investigation, note="Fixed", by=world["login"], pr="https://example.org/pr/1")
    later = timezone.now() + dt.timedelta(minutes=5)
    report(world, problem(at=later), release="r1", now=later)
    row.refresh_from_db()
    assert (row.status, row.count, row.fixed_after_release) == ("fixed", 2, "r1")
    report(world, problem(at=later), release="r2", now=later)
    row.refresh_from_db()
    assert (row.status, row.why) == ("open", "returned")


def _fixed_in_code(world, release, at):
    """Everything open, fixed in a PR while `release` runs."""
    for row in ProductProblem.objects.filter(status="open"):
        _decide(row, "fixed", next_release=True, now=at)
        assert ProductProblem.objects.get(pk=row.pk).fixed_after_release == release


def test_a_release_heard_from_before_the_fix_does_not_have_it(world):
    """While a deploy replaces r1 with r2, both report. r2 was built before the fix, so neither has it."""
    t = timezone.now()
    report(world, problem(at=t), release="r1", now=t)
    report(world, release="r2", now=t + dt.timedelta(minutes=1))
    report(world, release="r1", now=t + dt.timedelta(minutes=2))
    _fixed_in_code(world, "r1", t + dt.timedelta(minutes=3))
    after = t + dt.timedelta(minutes=5)
    report(world, problem(at=after), release="r2", now=after)
    assert ProductProblem.objects.get().status == "fixed"
    report(world, problem(at=after), release="r3", now=after)
    assert ProductProblem.objects.get().status == "open"


def test_a_fix_that_never_ships_is_not_waited_for_for_ever(world):
    t = timezone.now()
    report(world, problem(at=t), now=t)
    _fixed_in_code(world, "r1", t)
    for days, status in ((6, "fixed"), (8, "open")):
        at = t + dt.timedelta(days=days)
        report(world, problem(at=at), release="r1", now=at)
        assert ProductProblem.objects.get().status == status


def test_a_problem_that_stayed_fixed_for_long_starts_over(world):
    report(world, problem())
    auto_debug.resolve(Inv.objects.get(), note="Fixed", by=world["login"])
    Inv.objects.update(triggers=auto_debug.MAX_DEBUG_TURNS, resolved_at=timezone.now() - dt.timedelta(days=31))
    _pass(60 * 24 * 31)
    later = timezone.now() + dt.timedelta(seconds=1)
    report(world, problem(at=later), now=later)
    inv = Inv.objects.get()
    assert (inv.status, inv.triggers, turns().count()) == (Inv.OPEN, 1, 2)


def test_an_error_from_before_the_fix_reported_after_it_is_not_a_return(world):
    before = timezone.now()
    report(world, problem())
    row = ProductProblem.objects.get()
    _decide(row, "fixed")
    report(world, problem(at=before))
    row.refresh_from_db()
    assert row.status == "fixed"
    with pytest.raises(ValueError):
        ErrorFeed.objects.update(release="")
        ProductProblem.objects.update(last_release="")
        _decide(row, "fixed", next_release=True)


def test_ignored_stays_quiet_until_it_is_far_more_than_usual(world):
    start = timezone.now()
    report(world, problem(count=20))
    row = ProductProblem.objects.get()
    _decide(row, "ignored", by=world["owner"])
    row.refresh_from_db()
    assert row.investigation.status == Inv.RESOLVED and Alert.objects.get().status == Alert.RESOLVED
    report(world, problem(count=5000))                          # the day it was ignored on is not judged
    row.refresh_from_db()
    assert row.status == "ignored"
    ProductProblem.objects.update(days={(start + dt.timedelta(days=i)).date().isoformat(): 20 for i in range(3)})
    on = start + dt.timedelta(days=3)
    report(world, problem(count=90, at=on), now=on)
    row.refresh_from_db()
    assert row.status == "ignored"
    report(world, problem(count=300, at=on), now=on)
    row.refresh_from_db()
    assert (row.status, row.why) == ("open", "jumped")


# ---- who works on it -------------------------------------------------------------------


def _pass(minutes):
    """Time passes for the turns canopy started."""
    for t in Turn.objects.all():
        Turn.objects.filter(pk=t.pk).update(created_at=t.created_at - dt.timedelta(minutes=minutes),
                                            finished_at=t.finished_at and t.finished_at - dt.timedelta(minutes=minutes))


def test_one_bad_release_is_a_few_turns_and_nothing_is_lost(world):
    report(world, *[problem(function=f"f{i}") for i in "abcde"])
    assert turns().count() == 1                                 # all five in one
    for i in "fghijk":
        report(world, problem(function=f"f{i}"))                # and what follows waits
    assert turns().count() == 1 and Inv.objects.filter(status=Inv.HELD).count() == 6
    for i in "lmnop":
        _pass(31)
        report(world, problem(function=f"f{i}"))
    assert turns().count() == problem_work.MAX_PER_DAY
    assert "fk" in turns()[1].prompt                            # the held ones rode along
    assert Inv.objects.filter(status=Inv.HELD).exists()
    assert Alert.objects.filter(status=Alert.OPEN).count() == ProductProblem.objects.count() == 16
    _pass(60 * 24)
    problem_work.drain()                                        # tomorrow, with no new report needed
    assert turns().count() == problem_work.MAX_PER_DAY + 1 and not Inv.objects.filter(status=Inv.HELD).exists()
    assert mail.outbox == []


@pytest.mark.parametrize("source", ["worker", "installed"])
def test_an_error_seen_once_behind_the_scenes_starts_a_turn_when_it_is_seen_again(world, source):
    report(world, problem(), source=source)
    problem_work.drain()
    alert = Alert.objects.get()
    assert not turns().exists() and Inv.objects.get().status == Inv.HELD
    assert (alert.status, alert.handler_agent, alert.work_started_at) == (Alert.OPEN, world["keeper"], None)
    report(world, problem(), source=source, release="r2")       # it outlived a deploy
    problem_work.drain()
    assert turns().get().agent == world["keeper"] and Inv.objects.get().status == Inv.OPEN


def test_an_error_seen_once_is_in_its_agents_next_turn_on_alerts(world):
    report(world, problem(), source="worker")
    [turn] = alert_work.start_waiting(timezone.now() + alert_work.SETTLE + dt.timedelta(minutes=1))
    assert turn.agent == world["keeper"] and f"alert {Alert.objects.get().pk} " in turn.prompt


@pytest.mark.parametrize("found, source", [
    (problem(request_id="req-0001"), "web"), (problem(), "web"), (problem(), ""), (problem(count=2), "worker")])
def test_an_error_somebody_may_have_met_or_seen_twice_starts_a_turn_at_once(world, found, source):
    report(world, found, source=source)
    assert turns().count() == 1


def test_an_error_seen_once_rides_in_the_turn_another_starts(world):
    report(world, problem(function="once"), source="worker")
    report(world, problem(function="page"), source="web")
    assert "once" in turns().get().prompt and not Inv.objects.filter(status=Inv.HELD).exists()


def test_an_error_seen_once_and_opened_again_by_a_person_starts_a_turn(world):
    report(world, problem(), source="worker")
    row = ProductProblem.objects.get()
    _decide(row, "fixed", by=world["owner"])
    _decide(row, "open", by=world["owner"])
    assert turns().count() == 1


def test_a_product_that_stopped_does_not_wait_behind_a_day_of_bugs(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    for i in "abcde":
        report(world, problem(function=f"f{i}"))
        _pass(31)
    assert turns().count() == problem_work.MAX_PER_DAY
    _silent(world, product=31)
    problem_work.note_silence()
    assert turns().count() == problem_work.MAX_PER_DAY + 1
    assert "stopped reporting" in turns().last().prompt and "fe" in turns().last().prompt


def test_what_its_agent_could_not_hold_goes_to_a_person_once(world, django_capture_on_commit_callbacks):
    report(world, problem())
    row = ProductProblem.objects.get()
    for _ in range(2):
        auto_debug.resolve(Inv.objects.get(), note="Tried", by=world["login"])
        _pass(40)
        later = timezone.now() + dt.timedelta(seconds=1)
        with django_capture_on_commit_callbacks(execute=True):
            report(world, problem(at=later), now=later)
    inv = Inv.objects.get()
    assert turns().count() == 2 and (inv.status, inv.handler) == (Inv.ESCALATED, world["owner"])
    assert len(mail.outbox) == 1 and "has tried 2 times" in mail.outbox[0].body
    with django_capture_on_commit_callbacks(execute=True):
        report(world, problem())
    assert len(mail.outbox) == 1
    c = as_user(world["owner"])
    row_out = c.get("/api/products/shop/problems").json()["problems"][0]
    assert (row_out["held_by"], row_out["with_person"]) == ("owner@x.org", True)
    assert problem_work.ProductProblem.objects.get(pk=row.pk).returns == 2


def test_a_turn_that_failed_or_said_nothing_is_not_the_end(world):
    report(world, problem())
    turn = turns().get()
    turn.status, turn.result_note = Turn.FAILED, "boom"
    turn.save()
    auto_debug.on_turn_failed(turn)
    assert Inv.objects.get().status == Inv.DEBUGGER_FAILED      # and no investigation of the investigator
    _pass(31)
    problem_work.drain()
    assert turns().count() == 2 and Inv.objects.get().status == Inv.OPEN
    Turn.objects.filter(pk=turns().last().pk).update(status=Turn.DONE,
                                                     finished_at=timezone.now() - dt.timedelta(hours=25))
    problem_work.drain()
    inv = Inv.objects.get()
    assert (inv.status, inv.handler) == (Inv.ESCALATED, world["owner"]) and "Keeper" in inv.ask


def test_with_no_agent_it_waits_where_its_managers_see_it_until_one_is_chosen(world):
    Product.objects.update(responder=None)
    outside = Workspace.objects.create(slug="else", display_name="Else", created_by=world["owner"])
    looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=outside, owner=world["owner"]))
    world["shop"].refresh_from_db()
    report(world, problem())                                    # only another organisation has named an agent
    alert = Alert.objects.get()
    assert not turns().exists() and alert.handler_agent is None and mail.outbox == []
    assert alerts.visible_actions(alert, world["owner"]) and not alerts.visible_actions(alert, world["viewer"])
    c = as_user(world["owner"])
    assert c.get("/api/products/shop/problems").json()["responder"] is None
    assert c.patch("/api/products/shop", {"responder": "ada"}, content_type="application/json").status_code == 422
    assert c.patch("/api/products/shop", {"responder": "keeper"}, content_type="application/json").status_code == 200
    problem_work.drain()
    assert turns().get().agent == world["keeper"]


def test_a_products_investigation_never_rides_in_a_failed_turns(world, settings):
    ada = looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=world["acme"], owner=world["owner"]))
    report(world, problem())
    Inv.objects.update(status=Inv.HELD)
    failed = Turn.objects.create(agent=ada, origin="api", idempotency_key="x", status=Turn.FAILED, result_note="broke")
    auto_debug.on_turn_failed(failed)
    debug = Turn.objects.get(initiator_via=auto_debug.VIA)
    assert debug.origin_ref["carries"] == [] and auto_debug.debug_turns().count() == 1


def test_the_reconciling_tick_agrees_with_what_was_raised(world):
    report(world, problem())
    before = Alert.objects.get()
    alerts.tick(now=timezone.now() + dt.timedelta(minutes=1))
    after = Alert.objects.get(kind="turn_failure")
    assert (after.status, after.fingerprint, after.title) == (Alert.OPEN, before.fingerprint, before.title)


def test_work_that_cannot_start_loses_no_count(world, monkeypatch):
    monkeypatch.setattr(problem_work, "enqueue_turn", lambda **kw: 1 / 0)
    assert report(world, problem()).stored == 1
    assert ProductProblem.objects.get().count == 1 and Alert.objects.get().status == Alert.OPEN
    monkeypatch.undo()
    problem_work.drain()
    assert turns().count() == 1
    monkeypatch.setattr(problem_work, "_open", lambda *a: 1 / 0)
    report(world, problem(function="b"))
    monkeypatch.undo()
    problem_work.drain()
    assert Inv.objects.count() == 2                             # it was given to someone after all


# ---- silence -----------------------------------------------------------------------------


def test_a_product_that_stops_reporting_is_a_problem_until_it_reports(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    assert problems.state_of(None) == "never"
    report(world)
    feed = ErrorFeed.objects.get()
    assert problems.state_of(feed) == "reporting" and problem_work.note_silence() == 0
    ErrorFeed.objects.update(last_report_at=timezone.now() - dt.timedelta(minutes=31))
    assert problem_work.note_silence() == 1 and problem_work.note_silence() == 0
    c = as_user(world["viewer"])
    got = c.get("/api/products/shop/problems").json()
    assert got["state"] == "stopped" and got["problems"][0]["kind"] == "silence"
    assert "stopped reporting" in Alert.objects.get().details and turns().count() == 1
    report(world)
    assert Alert.objects.get().status == Alert.RESOLVED
    got = c.get("/api/products/shop/problems").json()
    assert got["state"] == "reporting" and got["open"] == 0


def _silent(world, **ago):
    """Move when the product, or a part of it, last reported back by so many minutes."""
    feed, now = ErrorFeed.objects.get(product=world["shop"]), timezone.now()
    for part, minutes in ago.items():
        at = now - dt.timedelta(minutes=minutes)
        if part == "product":
            feed.last_report_at = at
        else:
            feed.parts[part] = at.isoformat()
    feed.save()


def test_a_worker_that_dies_behind_a_healthy_website_is_a_problem(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    report(world, source="web")
    report(world, source="worker")
    assert problem_work.note_silence() == 0
    _silent(world, worker=31)
    assert problem_work.note_silence() == 1 and problem_work.note_silence() == 0
    got = as_user(world["viewer"]).get("/api/products/shop/problems").json()
    assert got["state"] == "reporting"
    assert [(p["source"], p["state"]) for p in got["parts"]] == [("web", "reporting"), ("worker", "stopped")]
    assert [(p["kind"], p["source"]) for p in got["problems"]] == [("silence", "worker")]
    assert "its background worker stopped reporting" in Alert.objects.get().details
    assert "background worker is down" in turns().get().prompt
    report(world, source="web")                                 # the website cannot answer for the worker
    assert ProductProblem.objects.get().status == "open"
    report(world, source="worker")
    assert ProductProblem.objects.get().status == "fixed" and Alert.objects.get().status == Alert.RESOLVED


def test_when_everything_stops_it_is_one_problem_and_each_part_gets_time_to_return(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    report(world, source="web")
    report(world, source="worker")
    _silent(world, product=40, web=40, worker=40)
    assert problem_work.note_silence() == 1
    assert [p["state"] for p in problems.parts_of(ErrorFeed.objects.get())] == ["stopped", "stopped"]
    now = timezone.now()
    report(world, source="web")
    assert ProductProblem.objects.get().status == "fixed" and problem_work.note_silence() == 0
    later = now + dt.timedelta(minutes=32)
    for at in (now + dt.timedelta(minutes=16), later):
        report(world, source="web", now=at)
    assert problem_work.note_silence(later) == 1
    assert ProductProblem.objects.get(status="open").source == "worker"


def test_a_product_that_does_not_say_is_only_judged_as_a_whole(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    report(world, problem())
    assert problems.parts_of(ErrorFeed.objects.get()) == [] and problem_work.note_silence() == 0
    assert ProductProblem.objects.get().source == ""
    report(world, problem(), source="worker")
    assert ProductProblem.objects.get().source == "worker"
    with pytest.raises(problems.ReportRefused):
        report(world, source="laptop")


def test_a_part_that_was_quiet_leaves_its_days_not_whole(world):
    now = timezone.now()
    report(world, source="worker", now=now - dt.timedelta(days=1))
    for i in range(48, -1, -1):
        report(world, source="web", now=now - dt.timedelta(minutes=30 * i))
    assert ErrorFeed.objects.get().quiet_days == []
    report(world, source="worker", now=now)
    assert ErrorFeed.objects.get().quiet_days == [(now - dt.timedelta(days=i)).date().isoformat() for i in (1, 0)]


def test_canopy_just_started_calls_nobody_silent(world, monkeypatch):
    report(world)
    ErrorFeed.objects.update(last_report_at=timezone.now() - dt.timedelta(hours=3))
    monkeypatch.setattr(problems, "_started", problems.time.monotonic())
    assert problem_work.note_silence() == 0


def test_a_test_error_proves_the_line_and_is_neither_a_problem_nor_a_heartbeat(world, product_process):
    assert product_process.send_test_error()["test"] is True
    feed = ErrorFeed.objects.get()
    assert feed.last_test_at and feed.last_report_at is None and problems.state_of(feed) == "never"
    assert not ProductProblem.objects.exists()


# ---- installed copies ----------------------------------------------------------------------


def test_an_installed_copys_errors_count_and_its_silence_says_nothing(world, monkeypatch):
    monkeypatch.setattr(problems, "_started", -10**9)
    report(world, problem(), source="installed", release="old")
    feed = ErrorFeed.objects.get()
    assert ProductProblem.objects.get().source == "installed"
    assert (feed.last_report_at, feed.parts, feed.release) == (None, {}, "") and problems.state_of(feed) == "never"
    report(world, source="web")
    _silent(world, product=31, web=31)
    report(world, problem(), source="installed")                # a laptop does not make the website alive
    assert problem_work.note_silence() == 1


def test_a_copy_that_was_not_updated_does_not_undo_a_fix(world):
    report(world, problem(), source="installed")
    _decide(ProductProblem.objects.get(), "fixed")
    later = timezone.now() + dt.timedelta(seconds=1)
    said = {"product": "shop", "source": "installed", "problems": [problem(at=later)]}
    for outdated, status in ((True, "fixed"), (False, "open")):
        problem_work.ingest(world["shop"], {**said, "report_id": uuid.uuid4().hex}, outdated=outdated, now=later)
        assert ProductProblem.objects.get().status == status


# ---- the page's routes ---------------------------------------------------------------------


def test_members_read_and_managers_decide(world):
    report(world, problem())
    row = ProductProblem.objects.get()
    path = f"/api/products/shop/problems/{row.pk}/decide"
    viewer, owner = as_user(world["viewer"]), as_user(world["owner"])
    got = viewer.get("/api/products/shop/problems").json()
    assert (got["open"], got["may_manage"], got["problems"][0]["held_by"]) == (1, False, "Keeper")
    assert post(viewer, path, {"status": "fixed"}).status_code == 403
    r = post(owner, path, {"status": "fixed", "next_release": True, "note": "Deploying"})
    assert r.status_code == 200, r.content
    assert (r.json()["waits_for_release"], r.json()["held_by"], r.json()["decided_by"]) == (True, "", "owner@x.org")
    assert viewer.get("/api/products/shop/problems?status=fixed").json()["problems"][0]["decided_note"] == "Deploying"
    assert post(owner, path, {"status": "open"}).json()["status"] == "open"
    assert Inv.objects.get().status in (Inv.HELD, Inv.OPEN)
    stranger = as_user(User.objects.create(username="s", email="s@y.org"))
    assert stranger.get("/api/products/shop/problems").status_code == 404
    assert post(owner, "/api/products/shop/problems/999/decide", {"status": "open"}).status_code == 404


def test_the_investigation_reads_as_a_products_and_only_its_agent_ends_it(world):
    report(world, problem())
    inv = Inv.objects.get()
    got = as_user(world["owner"]).get(f"/api/harness/failure-investigations/{inv.pk}/view").json()
    assert (got["kind"], got["handled_by"], got["sessions"]) == ("product", "Keeper", [])
    assert [a["href"] for a in got["alert"]["actions"] if a["id"] == "product"] == ["/w/acme/products/shop"]
    assert as_user(world["viewer"]).get(f"/api/harness/failure-investigations/{inv.pk}").status_code == 404
    assert as_user(world["login"]).get(f"/api/harness/failure-investigations/{inv.pk}").status_code == 200


# ---- canopy itself ---------------------------------------------------------------------------


def test_canopy_reports_its_own_errors_the_same_way(world, settings, monkeypatch):
    monkeypatch.setattr(own_errors, "close_old_connections", lambda: None)
    monkeypatch.setattr(sdk.Reporter, "start", lambda self: None)
    assert own_errors.install() is False                        # off unless the settings say so
    settings.CANOPY_REPORT_ERRORS, settings.CANOPY_RELEASE = True, "abc123"
    Product.objects.filter(slug="canopy").delete()
    canopy = Product.objects.create(slug="canopy", name="Canopy", built_in=True, workspace=world["acme"], responder=world["keeper"])
    assert own_errors.install()
    try:
        _run_job(3)
        assert sdk._installed.send()
    finally:
        sdk.uninstall()
    row = ProductProblem.objects.get(product=canopy)
    assert (row.count, row.file, row.last_release) == (3, "apps/products/tests/test_problems.py", "abc123")


def test_canopys_own_5xx_answers_are_counted_at_their_view_and_a_crash_only_as_itself(world, settings, monkeypatch):
    from apps.push import api as push  # noqa: PLC0415 - only this test

    monkeypatch.setattr(own_errors, "close_old_connections", lambda: None)
    monkeypatch.setattr(sdk.Reporter, "start", lambda self: None)
    settings.CANOPY_REPORT_ERRORS, settings.VAPID_PUBLIC_KEY = True, ""
    assert own_errors.install()
    try:
        c = as_user(world["owner"])
        assert c.get("/api/push/vapid-public-key").status_code == 503
        monkeypatch.setattr(push, "_push_configured", lambda: 1 / 0)
        assert c.get("/api/push/vapid-public-key").status_code == 500
        found = {(g["type"], g["file"], g["function"], g["count"]) for g in sdk._installed._groups.values()}
        assert all(g["request_id"] for g in sdk._installed._groups.values())
    finally:
        sdk.uninstall()
    assert ("HTTP503", "apps/push/api.py", "vapid_public_key", 1) in found
    assert {t for t, *_ in found} == {"HTTP503", "ZeroDivisionError"}


def test_canopys_own_page_says_it_is_built_in_and_when_it_last_counted(world):
    now = timezone.now()
    Product.objects.filter(slug="canopy").delete()
    canopy = Product.objects.create(slug="canopy", name="Canopy", built_in=True, workspace=world["acme"])
    c = as_user(world["owner"])
    got = c.get("/api/products/canopy/connection").json()
    assert (got["built_in"], got["last_report_at"], got["last_report_via"]) == (True, None, "")
    ProductArea.objects.create(product=canopy, key="board", name="Board", status="confirmed", matchers={"events": ["task.*"]})
    canopy_usage.refresh(now=now, weeks=1)
    got = c.get("/api/products/canopy/connection").json()
    assert got["last_report_at"] and got["last_report_via"] == "built_in"
    assert c.get("/api/products/canopy/problems").json()["built_in"] is True
    assert c.get("/api/products/shop/problems").json()["built_in"] is False
    assert c.get("/api/products/shop/connection").json()["built_in"] is False


def test_a_gap_in_reporting_marks_its_days_as_not_whole(world):
    now = timezone.now()
    report(world, now=now - dt.timedelta(days=2))
    report(world, now=now)
    days = ErrorFeed.objects.get().quiet_days
    assert days == [(now - dt.timedelta(days=i)).date().isoformat() for i in (2, 1, 0)]
    report(world, now=now + dt.timedelta(minutes=5))
    assert ErrorFeed.objects.get().quiet_days == days


def test_daily_counts_are_kept_for_months_and_the_page_is_given_thirty_days(world):
    now = timezone.now()
    report(world, problem())
    row = ProductProblem.objects.get()
    row.days = {(now - dt.timedelta(days=i)).date().isoformat(): 1 for i in (1, 40, 200, 400)}
    row.save()
    report(world, problem())
    row.refresh_from_db()
    assert [n for n in (40, 200, 400) if (now - dt.timedelta(days=n)).date().isoformat() in row.days] == [40, 200]
    got = as_user(world["viewer"]).get("/api/products/shop/problems").json()["problems"][0]["days"]
    assert sorted(got.values()) == [1, 1]


def test_the_turn_is_told_how_to_read_the_logs_and_whether_it_must_ask(world, settings):
    """A bare `aws` has no credentials on a runner. An agent that holds the role is told so, any other how to ask."""
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-read": [world["keeper"].slug]}
    report(world, problem())
    holds = turns().get().prompt
    assert "aws --profile labs-read logs" in holds and "with no approval" in holds and "aws request" not in holds

    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-read": []}
    _pass(31)                                                   # canopy spaces its turns
    report(world, problem(file="shop/orders/pay.py"))
    asks = turns().last().prompt
    assert "canopy aws request --role labs-read" in asks and "with no approval" not in asks


# ---- after a deploy: what is wrong since it ----------------------------------------


OLD, NEW = "a" * 40, "b" * 40


def _since(user, release, **kw):
    return as_user(user).get("/api/products/shop/problems", {"since_release": release, **kw})


def test_what_is_new_since_a_release_and_what_went_on_happening(world):
    start = timezone.now() - dt.timedelta(hours=3)
    hour = dt.timedelta(hours=1)
    report(world, problem(function="over_before"), problem(function="goes_on", at=start), release=OLD, now=start)
    # The first report of a release holds what went wrong in the minutes before it.
    report(world, problem(function="made_by_it", at=start + hour - dt.timedelta(minutes=3)),
           problem(function="goes_on", at=start + hour), release=NEW, now=start + hour)
    fixed = ProductProblem.objects.get(function="made_by_it")
    _decide(fixed, "fixed")                                     # a status hides nothing here
    got = _since(world["login"], NEW).json()
    assert [(p["function"], p["new_since_release"]) for p in got["problems"]] == [("made_by_it", True), ("goes_on", False)]
    assert (got["since"]["release"], got["since"]["new"], got["since"]["seen"]) == (NEW, 1, 2)
    assert dt.datetime.fromisoformat(got["since"]["first_heard_at"]) == start + hour
    assert _since(world["login"], NEW[:9]).json()["problems"] == got["problems"]     # a short commit id will do
    plain = as_user(world["login"]).get("/api/products/shop/problems").json()
    assert plain["since"] is None and {p["new_since_release"] for p in plain["problems"]} == {None}


def test_a_clean_release_answers_clean_and_one_not_heard_from_never_does(world):
    report(world, problem(), release=OLD, now=timezone.now() - dt.timedelta(hours=1))
    r = _since(world["viewer"], NEW)
    assert r.status_code == 409 and r.json()["error"] == "release_not_heard"
    assert OLD in r.json()["detail"] and "five minutes" in r.json()["detail"]
    assert "ask with that release" in r.json()["detail"]       # its commit may have gone out inside a later one
    report(world, release=NEW)
    got = _since(world["viewer"], NEW).json()
    assert (got["problems"], got["since"]["new"], got["state"]) == ([], 0, "reporting")
    assert got["since"]["running"] is True and _since(world["viewer"], OLD).json()["since"]["running"] is False


def test_a_release_only_an_installed_copy_has_is_not_called_running(world):
    report(world, release=OLD)
    report(world, release=NEW, source="installed")
    assert _since(world["viewer"], NEW).json()["since"]["running"] is False


@pytest.mark.parametrize("release", ["b", "bbbbbb", "%", "zz" * 40])
def test_a_release_named_too_loosely_is_not_guessed(world, release):
    report(world, release=NEW)
    assert _since(world["viewer"], release).status_code in (409, 422)


def test_two_releases_that_start_the_same_are_not_mixed_up(world):
    report(world, release="abcdef0" + "1" * 33)
    report(world, release="abcdef0" + "2" * 33)
    assert _since(world["viewer"], "abcdef0").status_code == 409


def test_a_late_error_of_the_release_before_is_not_new(world):
    """Two releases run side by side while one replaces the other, and a report comes minutes after what it tells."""
    start, minute = timezone.now() - dt.timedelta(hours=2), dt.timedelta(minutes=1)
    newest = "c" * 40
    for release, function, after in ((OLD, "", 0), (NEW, "", 1), (OLD, "old_ones", 5), (NEW, "new_ones", 6),
                                     (newest, "newest_ones", 9), ("", "unsaid", 10)):
        at = start + after * minute
        report(world, *([problem(function=function, at=at)] if function else []), release=release, now=at)
    got = _since(world["login"], NEW).json()
    assert {p["function"]: p["new_since_release"] for p in got["problems"]} == {
        "old_ones": False, "new_ones": True, "newest_ones": True, "unsaid": True}
    assert (got["since"]["new"], got["since"]["seen"]) == (3, 4)


def test_what_happened_since_a_release_is_only_for_who_may_read_the_product(world):
    report(world, problem(), release=NEW)
    other = User.objects.create(username="other", email="other@x.org")
    assert _since(other, NEW).status_code == 404


def _resolve(world, row, **said):
    r = post(as_user(world["login"]), f"/api/harness/failure-investigations/{row.investigation_id}/resolve",
             {"note": "My own check of the site set it off.", "still_broken": "", **said})
    row.refresh_from_db()
    return r


def test_an_error_that_can_happen_again_is_not_closed_with_nothing_changed(world):
    report(world, problem(count=3))
    row = ProductProblem.objects.get()
    assert "`could_repeat`" in turns().get().prompt
    for said, words in (({}, "could_repeat"), ({"could_repeat": "The next check sends it again."}, "decide_product_problem"),
                        ({"could_repeat": "It still does.", "pr": "https://github.com/x/shop/pull/1", "merged": True},
                         "decide_product_problem")):
        r = _resolve(world, row, **said)
        assert r.status_code == 409 and words in r.json()["detail"], r.content
        assert (row.status, row.investigation.status) == ("open", Inv.OPEN)
    assert f"problem_id {row.pk}" in r.json()["detail"] and "`shop`" in r.json()["detail"]

    _decide(row, "ignored", note="Our own check.")               # the way it names: the next check starts nothing
    report(world, problem(count=3))
    row.refresh_from_db()
    assert (row.status, turns().count()) == ("ignored", 1)


def test_an_error_that_cannot_happen_again_or_has_a_fix_is_closed(world):
    report(world, problem(count=3))
    row = ProductProblem.objects.get()
    assert _resolve(world, row, could_repeat="").status_code == 200 and row.status == "fixed"
    report(world, problem(file="shop/pay/card.py", count=3))
    row = ProductProblem.objects.get(file="shop/pay/card.py")
    r = _resolve(world, row, pr="https://github.com/x/shop/pull/1", merged=True)
    assert r.status_code == 200 and row.status == "fixed", r.content


def test_one_that_can_repeat_is_not_closed_along_with_another(world):
    report(world, problem(count=3), problem(file="shop/pay/card.py", count=3))
    first, second = ProductProblem.objects.order_by("pk")
    r = _resolve(world, first, also=[second.investigation_id], could_repeat="The same card.")
    second.refresh_from_db()
    assert (r.status_code, first.status, second.status) == (409, "open", "open")


def test_a_silence_and_a_person_are_not_asked_what_could_repeat(world):
    report(world, problem(count=3))
    row = ProductProblem.objects.get()
    r = post(as_user(world["owner"]), f"/api/harness/failure-investigations/{row.investigation_id}/resolve", {"note": "Fixed."})
    assert r.status_code == 200, r.content
    ProductProblem.objects.filter(pk=row.pk).update(kind="silence", status="open")
    assert problem_work.quieting(row.investigation) == ""


def test_an_agent_has_no_other_way_to_call_such_an_error_fixed(world):
    """The alert's "It is fixed" and the product page's `fixed` ask nothing: they stay a person's."""
    WorkspaceMembership.objects.filter(user=world["login"]).update(role="admin")
    report(world, problem(count=3))
    row, alert = ProductProblem.objects.get(), Alert.objects.get()
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=world["owner"], workspace=world["acme"],
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    turn = asked_turn(world["owner"], agent=world["keeper"], prompt="look", status=Turn.RUNNING, claimed_by=box,
                      initiator_kind="user", initiator_via="chat", initiator_assurance="session")
    login = bearer_headers(turn_agent_tokens.issue(turn, box)["token"])
    decide, act = f"/api/products/shop/problems/{row.pk}/decide", f"/api/me/alerts/{alert.pk}/act"

    def as_agent(path, body):
        return Client().post(path, body, content_type="application/json", **login)

    for r, code in ((as_agent(decide, {"status": "fixed", "note": "The next check sends it again."}), 422),
                    (as_agent(decide, {"status": "fixed", "next_release": True}), 422),
                    (as_agent(act, {"action": "mark_resolved"}), 409)):
        assert r.status_code == code and "resolve_failure_investigation" in r.json()["detail"], r.content
    row.refresh_from_db()
    alert.refresh_from_db()
    assert (row.status, alert.status) == ("open", Alert.OPEN)
    assert as_agent(decide, {"status": "ignored", "note": "Our own check."}).status_code == 200
    r = as_agent(decide, {"status": "fixed", "note": "Nothing changed."})       # nor by way of ignoring it first
    assert r.status_code == 422 and "resolve_failure_investigation" in r.json()["detail"], r.content

    report(world, problem(file="shop/pay/card.py", count=3))
    alert = Alert.objects.get(status=Alert.OPEN)
    assert post(as_user(world["owner"]), f"/api/me/alerts/{alert.pk}/act", {"action": "mark_resolved"}).status_code == 200
