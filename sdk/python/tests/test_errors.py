"""A product's own errors: what is counted, what leaves, and that nothing here can hurt the product."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from django.core.exceptions import PermissionDenied
from django.http import Http404

from canopy_sdk import errors
from canopy_sdk.products import ProductClient, ProductError

HERE = Path(__file__).resolve().parent
log = logging.getLogger("shop.jobs")


class KeyRefusedError(Exception):
    pass


class Client:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def report_errors(self, report):
        self.sent.append(json.loads(json.dumps(report)))
        if self.fail:
            raise self.fail
        return {"product": "shop"}


@pytest.fixture()
def client():
    return Client()


@pytest.fixture()
def reporter(client, monkeypatch):
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)   # the tests send
    got = errors.install(client, release="4f2c1e9", root=str(HERE), request_id=lambda: "req-0001")
    yield got
    errors.uninstall()


def _sent(reporter, client):
    assert reporter.send()
    report = client.sent[-1]
    errors.check_report({**report, "product": "shop"})
    return report["problems"]


def _call_the_model(secret="sk-very-secret"):
    raise KeyRefusedError(f"invalid x-api-key {secret} for pat@example.org")


def _job():
    try:
        _call_the_model()
    except KeyRefusedError as exc:
        log.error("review failed: %s", exc)


def test_many_caught_and_logged_failures_are_one_problem_and_say_nothing_else(reporter, client):
    for _ in range(40):
        _job()
    (p,) = _sent(reporter, client)
    assert (p["type"], p["file"], p["function"], p["count"]) == (
        "tests.test_errors.KeyRefusedError", "test_errors.py", "_call_the_model", 40)
    assert [f["function"] for f in p["frames"]] == ["_job", "_call_the_model"]
    assert p["request_id"] == "req-0001"
    raw = json.dumps(client.sent)
    for private in ("sk-very-secret", "pat@example.org", "review failed", str(HERE), "x-api-key"):
        assert private not in raw


def test_an_error_line_with_no_exception_is_placed_where_it_was_logged(reporter, client):
    def nightly():
        log.error("pat@example.org could not be billed")
    nightly()
    log.warning("not an error")
    (p,) = _sent(reporter, client)
    assert (p["type"], p["file"], p["function"]) == (errors.LOGGED_ERROR, "test_errors.py", p["frames"][-1]["function"])
    assert "nightly" in p["function"] and "billed" not in json.dumps(p)


def test_logging_set_up_again_or_not_passed_on_is_still_seen(reporter, client):
    import logging.config

    logging.config.dictConfig({"version": 1, "disable_existing_loggers": False, "root": {"level": "INFO"},
                               "loggers": {"shop.jobs": {"propagate": False, "level": "INFO"}}})
    _job()
    assert len(_sent(reporter, client)) == 1


def test_one_exception_logged_on_its_way_up_is_counted_once(reporter, client):
    try:
        try:
            _call_the_model()
        except KeyRefusedError as exc:
            log.exception("first")
            raise RuntimeError("again") from exc
    except RuntimeError as exc:
        log.exception("second")
        errors.capture(exc)
    (p,) = _sent(reporter, client)
    assert p["count"] == 1


def test_being_refused_is_not_a_problem_but_an_upstream_refusal_is(reporter, client):
    class NotForYou(PermissionDenied):
        pass

    class AuthenticationError(Exception):
        status_code = 401

    class Quiet(Exception):
        pass
    reporter._ignore = (Quiet,)
    for cls in (Http404, PermissionDenied, NotForYou, Quiet, KeyboardInterrupt):
        errors.capture(cls("no"))
    logging.getLogger("django.security.DisallowedHost").error("bad host")
    logging.getLogger("sentry_sdk.errors").error("Internal error in sentry_sdk")
    errors.capture(AuthenticationError("no"))
    (p,) = _sent(reporter, client)
    assert p["type"].endswith("AuthenticationError")


def test_an_expected_exception_counts_when_the_product_calls_it_an_error_not_when_a_library_does(reporter, client):
    class Refused(Exception):
        pass
    reporter._ignore = (Refused,)
    framework = {"log": logging.getLogger("framework")}
    exec(compile("def handle():\n    log.error('Error calling tool')", "/opt/framework/server.py", "exec"), framework)

    def refuse(say):
        try:
            raise Refused("no")
        except Refused:
            say()
    refuse(framework["handle"])
    refuse(lambda: log.exception("no"))      # logged with the exception itself: still expected
    assert _sent(reporter, client) == []
    refuse(lambda: log.error("the shop calls this one an error"))
    framework["handle"]()                    # nothing expected is being handled
    assert [(p["type"], p["count"]) for p in _sent(reporter, client)] == [("LoggedError", 1), ("LoggedError", 1)]


def test_a_library_failure_is_placed_in_the_product_and_unknown_code_is_not_named(reporter, client):
    try:
        json.loads("{")
    except ValueError:
        log.exception("bad")
    code = compile("def acme_partner():\n    raise KeyError('x')\nacme_partner()", "/data/acme/rules.py", "exec")
    try:
        exec(code, {})
    except KeyError:
        log.exception("bad")
    parsed, ran = _sent(reporter, client)
    assert (parsed["type"], parsed["file"]) == ("json.decoder.JSONDecodeError", "test_errors.py")
    assert parsed["frames"][-1]["file"] == "python/json/decoder.py"
    assert ran["file"] == "test_errors.py" and ran["frames"][-1] == {"file": "other", "function": "other", "line": 0}
    assert "acme" not in json.dumps(ran)


def test_unhandled_errors_in_a_thread_are_seen_and_the_old_hook_still_runs(reporter, client, monkeypatch):
    before = []
    for owner, name in ((sys, "excepthook"), (threading, "excepthook")):
        monkeypatch.setattr(owner, name, lambda *a: before.append(a))
    monkeypatch.setattr(errors, "_hooked", False)
    monkeypatch.setattr(errors.logging, "setLogRecordFactory", lambda f: None)
    monkeypatch.setattr(errors.atexit, "register", lambda f: None)
    monkeypatch.setattr(errors.os, "register_at_fork", lambda **kw: None)
    errors._hook()
    t = threading.Thread(target=_call_the_model)
    t.start()
    t.join()
    (p,) = _sent(reporter, client)
    assert p["function"] == "_call_the_model" and len(before) == 1


def test_a_report_goes_out_with_nothing_wrong_unless_the_process_is_a_command(client, monkeypatch):
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    assert errors.Reporter(client).send() and client.sent[0]["problems"] == []
    assert errors.Reporter(client, heartbeat=False).send() and len(client.sent) == 1


def test_a_report_that_did_not_arrive_is_sent_again_as_it_was(reporter, client):
    _job()
    client.fail = ProductError("unreachable", "down")
    assert not reporter.send()
    _job()
    client.fail = None
    assert reporter.send() and reporter.send()
    first, again, later = client.sent
    assert first == again and first["problems"][0]["count"] == 1
    assert later["report_id"] != first["report_id"] and later["problems"][0]["count"] == 1


@pytest.mark.parametrize(("status", "kept", "warned"), [(404, True, 0), (403, True, 1), (422, False, 1), (500, True, 0)])
def test_an_answer_that_is_no_is_never_an_error_of_the_products(reporter, client, caplog, status, kept, warned):
    _job()
    caplog.clear()
    client.fail = ProductError("refused", "no", status=status)
    assert not reporter.send() and not reporter.send()
    assert (reporter._unsent is not None) is kept
    assert len(caplog.records) == warned and all(r.levelno == logging.WARNING for r in caplog.records)


def test_canopy_away_for_a_while_does_not_make_a_healthy_product_look_stopped(reporter, client):
    """However long it has failed, several tries fit in the time canopy waits before it says a product stopped."""
    for status in (404, 401, 500):
        client.fail = ProductError("away", "", status=status)
        for _ in range(12):
            reporter.send()
            assert 0 < reporter._due - time.monotonic() <= errors.SILENT_AFTER_SECONDS / 3


def test_an_installed_copy_reports_its_errors_and_nothing_else(client, monkeypatch):
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    r = errors.Reporter(client, source="installed", root=str(HERE))
    assert r.send() and client.sent == []                          # a closed laptop is not a stopped product
    r.capture(KeyRefusedError("x"))
    assert r.send() and client.sent[0]["source"] == "installed"


def test_a_product_installed_as_packages_is_placed_in_them(client, monkeypatch, tmp_path):
    site = tmp_path / "site-packages"
    for name in ("shop_tool", "shop_tool_extras"):
        (site / name).mkdir(parents=True)
        (site / name / "__init__.py").write_text("")
        (site / name / "main.py").write_text("def run():\n    raise KeyError('pat@example.org')\n")
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    import shop_tool.main
    import shop_tool_extras.main
    r = errors.Reporter(client, packages=["shop_tool", "not_installed_here"])
    for module in (shop_tool.main, shop_tool_extras.main):
        try:
            module.run()
        except KeyError as exc:
            r.capture(exc)
    own, library = _sent(r, client)
    assert (own["file"], own["function"]) == ("shop_tool/main.py", "run")
    assert library["file"] == "shop_tool_extras/main.py"
    assert [r._places.of(m.run.__code__, 2)[1] for m in (shop_tool.main, shop_tool_extras.main)] == [True, False]


def test_nothing_in_here_reaches_the_product(client, monkeypatch):
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)

    def boom():
        raise RuntimeError("no")
    r = errors.Reporter(boom, request_id=boom, area=boom, root="/nowhere")
    r.capture(KeyRefusedError("x"))
    r.capture("not an exception")
    assert r.send() is False                          # the client could not be made
    monkeypatch.setattr(r, "_add", lambda *a: boom())
    r.capture(KeyRefusedError("x"))
    assert errors.Reporter(lambda: None).send() is False


def test_the_sender_runs_by_itself(client, monkeypatch):
    monkeypatch.setattr(errors, "NEW_PROBLEM_SECONDS", 0.01)
    r = errors.Reporter(client, root=str(HERE))
    r.capture(KeyRefusedError("x"))
    end = time.time() + 5
    while not client.sent and time.time() < end:
        time.sleep(0.01)
    assert client.sent[0]["problems"][0]["count"] == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_worker_starts_empty_and_can_report(reporter, client):
    _job()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        ok = b"0"
        try:
            empty = not reporter._groups
            _job()
            ok = b"1" if empty and len(reporter._groups) == 1 else b"0"
        finally:
            os.write(w, ok)
            os._exit(0)
    os.waitpid(pid, 0)
    assert os.read(r, 1) == b"1"


def test_what_is_left_is_sent_at_the_end_and_waits_only_so_long(reporter, client):
    _job()
    reporter.flush()
    assert client.sent[0]["problems"][0]["count"] == 1
    reporter.flush()
    assert len(client.sent) == 1
    client.report_errors = lambda report: time.sleep(60)
    _job()
    start = time.monotonic()
    reporter.flush(timeout=0.1)
    assert time.monotonic() - start < 20


def _report(**kw):
    at = "2026-12-22T10:00:00+00:00"
    problem = {"type": "ValueError", "file": "shop/pay.py", "function": "pay", "line": 3, "count": 2, "first_at": at,
               "last_at": at, "frames": [{"file": "shop/pay.py", "function": "pay", "line": 3}]}
    problem.update(kw.pop("problem", {}))
    return {"product": "shop", "report_id": "a" * 32, "release": "", "problems": [problem], **kw}


@pytest.mark.parametrize("bad", [
    {"message": "x"}, {"problem": {"message": "invalid key"}}, {"problem": {"locals": {}}},
    {"problem": {"type": "invalid key for pat"}}, {"problem": {"type": "pat@example.org"}},
    {"problem": {"type": "Order12345678"}}, {"problem": {"file": "../../etc"}}, {"problem": {"function": "a b"}},
    {"problem": {"request_id": "pat@example.org"}}, {"problem": {"count": 0}}, {"problem": {"count": True}},
    {"problem": {"first_at": "yesterday"}}, {"problem": {"first_at": "2026-12-22T10:00:00"}},
    {"problem": {"area": "Not An Area"}}, {"source": "pat@example.org"}, {"source": 1}, {"release": "a release note"}, {"report_id": "x"},
    {"problem": {"frames": [{"file": "a.py", "function": "f", "line": 1, "vars": {}}]}},
])
def test_the_contract_refuses_everything_else_without_quoting_it(bad):
    errors.check_report(_report())
    with pytest.raises(ValueError) as exc:
        errors.check_report(_report(**bad))
    assert "pat@example.org" not in str(exc.value) and "invalid key" not in str(exc.value)


def test_a_report_says_what_kind_of_process_sent_it_and_nothing_else_about_it(client, monkeypatch):
    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    assert errors.Reporter(client, source="worker").send()
    assert errors.Reporter(client).send() and errors.Reporter(client, source="host-10-0-0-7").send()
    assert [r.get("source") for r in client.sent] == ["worker", None, None]
    assert errors.check_report({**client.sent[0], "product": "shop"})["source"] == "worker"
    assert errors.check_report({**client.sent[1], "product": "shop"})["source"] == ""


@pytest.mark.parametrize(("argv", "source", "stays"), [
    (["/usr/bin/uvicorn", "app"], "web", True), (["/usr/bin/gunicorn", "app"], "web", True),
    (["/lib/site-packages/uvicorn/__main__.py", "app"], "web", True), (["manage.py", "runserver"], "web", True),
    (["/usr/bin/celery", "-A", "shop", "worker", "-B"], "worker", True), (["manage.py", "celery", "worker"], "worker", True),
    (["/usr/bin/celery", "-A", "shop", "beat"], "", True), (["manage.py", "migrate"], "", False),
    (["/lib/site-packages/django/__main__.py", "migrate"], "", False), (["/app/run.py"], "", True), ([], "", True),
])
def test_django_works_out_what_the_process_is(monkeypatch, argv, source, stays):
    from canopy_sdk.django import errors as django_errors

    monkeypatch.setattr(sys, "argv", argv)
    assert (django_errors.source(), django_errors.keeps_running()) == (source, stays)


@pytest.fixture()
def shop(client, monkeypatch, settings):
    """A Django product with views that answer 5xx, counted as `canopy_sdk.django.errors.install` sets it up."""
    from canopy_sdk.django import errors as django_errors

    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    settings.ROOT_URLCONF = "tests.urls_errors"
    settings.MIDDLEWARE = ["tests.urls_errors.request_id_middleware"]
    django_errors.install("shop", client=client, root=str(HERE))
    yield django_errors.install("shop", client=client, root=str(HERE))   # twice: still counted once
    errors.uninstall()
    requests = logging.getLogger("django.request")
    requests.filters = [f for f in requests.filters if not isinstance(f, django_errors._ReturnedErrors)]


async def _on_asgi(path):
    from django.test import AsyncClient

    return await AsyncClient().get(path)


@pytest.mark.parametrize("asgi", [False, True])
def test_a_returned_5xx_is_counted_at_the_view_that_answered(shop, client, asgi):
    from asgiref.sync import async_to_sync
    from django.test import Client as Browser

    get = async_to_sync(_on_asgi) if asgi else Browser().get
    for path in ("away/", "away/", "wrapped/", "class/", "ninja/", "refused/", "fine/"):
        get("/" + path)
    found = {(p["type"], p["file"], p["function"]): p for p in _sent(shop, client)}
    assert {k: p["count"] for k, p in found.items()} == {
        ("HTTP503", "urls_errors.py", "away"): 2, ("HTTP502", "urls_errors.py", "wrapped"): 1,
        ("HTTP503", "urls_errors.py", "Status.get"): 1, ("HTTP503", "urls_errors.py", "operation"): 1}
    assert found["HTTP503", "urls_errors.py", "away"]["request_id"].startswith("req-")
    assert "pat@example.org" not in json.dumps(client.sent)


@pytest.mark.parametrize("asgi", [False, True])
def test_an_exception_a_handler_turned_into_a_500_is_counted_once(shop, client, asgi):
    from asgiref.sync import async_to_sync
    from django.test import Client as Browser

    shop._request_id = lambda: __import__("tests.urls_errors", fromlist=["x"]).current.get()
    get = async_to_sync(_on_asgi) if asgi else Browser().get
    get("/handled/")
    get("/away/")
    assert sorted((p["type"], p["count"]) for p in _sent(shop, client)) == [("HTTP503", 1), ("KeyError", 1)]
    assert not shop._failed


def test_middleware_that_answers_5xx_is_counted_without_a_view(shop, client):
    from django.test import Client as Browser

    Browser().get("/away/", headers={"X-Closed": "1"})
    (p,) = _sent(shop, client)
    assert (p["type"], p["count"]) == ("HTTP503", 1) and p["frames"][-1]["file"] == "django/utils/log.py"


def test_the_client_signs_it_to_the_errors_route():
    calls = []

    def send(method, url, body, headers):
        calls.append((method, url, json.loads(body)))
        return 200, b'{"product": "shop"}'
    c = ProductClient("shop", canopy_url="https://canopy.example.org", key="cprk_x", send=send)
    assert errors.Reporter(c).send_test_error() == {"product": "shop"}
    method, url, body = calls[0]
    assert (method, url) == ("POST", "https://canopy.example.org/api/product/v1/errors")
    assert errors.check_report(body)["problems"][0]["type"] == errors.TEST_ERROR


def test_django_installs_it_and_a_project_not_connected_is_left_alone(settings, monkeypatch):
    from django.core.management import CommandError, call_command

    from canopy_sdk.django import errors as django_errors

    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    settings.BASE_DIR = HERE
    settings.CANOPY_HOST = {}
    monkeypatch.setattr(sys, "argv", ["manage.py", "migrate"])
    r = django_errors.install("shop", release="1.2.3")
    try:
        assert r.heartbeat is False and r.release == "1.2.3" and r._client() is None
        with pytest.raises(CommandError):
            call_command("canopy_test_error")
        monkeypatch.setattr(sys, "argv", ["/usr/bin/uvicorn", "app"])
        assert django_errors.keeps_running()
    finally:
        errors.uninstall()
