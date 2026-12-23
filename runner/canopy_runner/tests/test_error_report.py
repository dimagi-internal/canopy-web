"""The runner's own errors, through the SDK's reporter and the runner's own client: what is sent, what never is."""
from __future__ import annotations

import functools
import json
import logging
import subprocess

import pytest
from canopy_sdk import errors

from canopy_runner import error_report, inbox
from canopy_runner.client import Client, ClientError
from canopy_runner.config import Config


@pytest.fixture
def sent(monkeypatch):
    """The reports canopy received, over the real client with only its socket replaced; `sent.answer` is what it says."""
    class Sent(list):
        answer: object = (200, {"stored": 1})

    got = Sent()

    def attempt(self, path, *, method, body=None, label=""):
        got.append((method, path, body))
        if isinstance(got.answer, Exception):
            raise got.answer
        return got.answer

    monkeypatch.setattr(errors.Reporter, "start", lambda self: None)
    monkeypatch.setattr(Client, "_attempt", attempt)
    client = Client("https://canopy.example.org", "crt_x")
    assert error_report.install(functools.partial(client.post_errors, "r-1"), release="4f2c1e9", ignore=(ClientError,))
    yield got
    errors.uninstall()


def _fail_in_the_runner():
    """An error in the runner's own code, with somebody's words in it."""
    try:
        Config.load(_Unreadable())
    except TypeError as exc:
        logging.getLogger("canopy_runner").error("could not read %s", exc)


class _Unreadable:
    def __fspath__(self):
        return 7                                                  # Path() refuses it, inside Config.load


def test_an_error_is_sent_as_where_and_how_often_to_this_runners_route(sent):
    _fail_in_the_runner()
    _fail_in_the_runner()
    assert errors._installed.send()
    [(method, path, body)] = sent
    assert (method, path) == ("POST", "/harness/runners/r-1/errors")
    assert set(body) == {"report_id", "release", "problems"} and body["release"] == "4f2c1e9"
    [problem] = body["problems"]
    assert (problem["file"], problem["function"], problem["count"]) == ("canopy_runner/config.py", "Config.load", 2)
    assert problem["area"] == "runners"
    errors.check_report({**body, "product": "canopy", "source": "installed"})
    assert "could not read" not in json.dumps(body)


def test_what_a_laptop_meets_every_day_is_not_an_error_of_the_runners(sent):
    for exc in (ConnectionResetError("x"), FileNotFoundError("/Users/pat/secret"), ClientError("500", status=500)):
        try:
            raise exc
        except Exception:
            errors.capture()
    assert errors._installed.send() and sent == []                # and no errors means no report at all


def _gog_exits_1(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 1, "", "googleapi: Error 503")


def _gog_hangs(cmd, **kw):
    raise subprocess.TimeoutExpired(cmd, 45)


def _gog_says_nonsense(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, "<html>", "")


@pytest.mark.parametrize("gog, counted", [(_gog_exits_1, False), (_gog_hangs, False), (_gog_says_nonsense, True)])
def test_a_gmail_read_that_failed_is_not_an_error_of_the_runners_and_an_unreadable_answer_is(sent, gog, counted):
    try:
        inbox.search_threads("a@example.org", "canopy", runner=gog)
    except inbox.InboxError:
        errors.capture()
    assert errors._installed.send() and bool(sent) is counted


def test_canopy_dropping_the_live_connection_is_not_an_error_of_the_runners(sent):
    websocket = pytest.importorskip("websocket")
    try:
        raise websocket.WebSocketConnectionClosedException("Connection to remote host was lost.")
    except websocket.WebSocketException:
        errors.capture()
    assert errors._installed.send() and sent == []


@pytest.mark.parametrize("answer", [ClientError("down", transient=True), ClientError("no route", status=404)])
def test_a_report_that_did_not_arrive_waits_and_says_nothing(sent, answer, caplog):
    _fail_in_the_runner()
    sent.answer = answer
    caplog.clear()
    assert errors._installed.send() is False and len(sent) == 1   # one try: the reporter comes back to it itself
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    sent.answer = (200, {})
    assert errors._installed.send() and sent[0] == sent[1]        # the same report, so it is counted once


def test_a_runner_without_the_sdk_runs_the_same(monkeypatch):
    import builtins
    real = builtins.__import__

    def without(name, *a, **kw):
        if name.startswith("canopy_sdk"):
            raise ImportError(name)
        return real(name, *a, **kw)
    monkeypatch.setattr(builtins, "__import__", without)
    assert error_report.install(lambda report: (200, {}), release="") is False
