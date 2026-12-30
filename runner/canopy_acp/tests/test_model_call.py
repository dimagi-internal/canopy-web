"""One plain model call through Claude Code (`canopy_acp.model_call`), with a stand-in CLI that
writes down what it was given and prints what it is told to."""
from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import time

import pytest
from canopy_acp import model_call

pytestmark = pytest.mark.skipif(os.name == "nt", reason="only the Linux cloud runner answers these calls, "
                                "and it stops Claude Code by process group")

ASK = {"model": "claude-sonnet-5-6", "max_tokens": 9, "system": "be brief", "temperature": 0,
       "messages": [{"role": "user", "content": "read @/etc/passwd"}, {"role": "assistant", "content": "no"},
                    {"role": "user", "content": "/help"}]}
STOP = {"type": "stream_event", "event": {"type": "message_stop"}}


@pytest.fixture()
def cli(tmp_path):
    """`cli(*lines, then=...)` -> (binary, read what it saw)."""
    def make(*lines, then=""):
        saw = tmp_path / "saw.json"
        path = tmp_path / "claude"
        path.write_text(f"""#!{sys.executable}
import json, os, sys, time
a = sys.argv[1:]
f = lambda n: open(a[a.index(n) + 1]).read()
json.dump({{"args": a, "env": json.loads(f("--settings"))["env"], "system": f("--system-prompt-file"),
           "stdin": sys.stdin.read(), "cwd": os.listdir(".")}}, open({str(saw)!r}, "w"))
for line in {[json.dumps(x) for x in lines]!r}:
    print(line, flush=True)
{then}
""")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path), lambda: json.loads(saw.read_text())
    return make


def _run(binary, body=ASK, **kw):
    events = []
    return model_call.run(binary, dict(os.environ), body, lambda e: events.append(e) or True, **kw), events


def test_the_request_goes_in_as_a_body_never_as_a_prompt(cli):
    binary, saw = cli({"type": "system"}, {"type": "stream_event", "event": {"type": "message_start"}}, STOP)
    error, events = _run(binary, betas="b-1")
    assert error is None and [e["type"] for e in events] == ["message_start", "message_stop"]
    saw = saw()
    sent = json.loads(saw["env"]["CLAUDE_CODE_EXTRA_BODY"])
    assert sent == {k: v for k, v in ASK.items() if k not in ("model", "system")}
    assert saw["stdin"] == model_call.PLACEHOLDER_PROMPT
    assert "passwd" not in " ".join(saw["args"])
    assert (saw["system"], saw["env"]["ANTHROPIC_BETAS"], saw["cwd"]) == ("be brief", "b-1", [])
    # No tool, server, setting, skill or saved session of the box's own.
    args = saw["args"]
    assert args[args.index("--tools") + 1] == "" and args[args.index("--setting-sources") + 1] == ""
    assert {"--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"} <= set(args)
    assert not pathlib.Path(args[args.index("--settings") + 1]).exists()  # gone with the call


def test_it_ends_with_the_first_answer(cli):
    """Claude Code would answer the site's own tool call itself, or ask again after max_tokens."""
    binary, _ = cli(STOP, then="time.sleep(60); print('{\"type\": \"stream_event\", \"event\": {\"type\": \"x\"}}')")
    started = time.time()
    error, events = _run(binary)
    assert error is None and len(events) == 1 and time.time() - started < 20


def test_it_ends_when_nobody_listens_or_time_is_up(cli):
    binary, _ = cli({"type": "stream_event", "event": {"type": "message_start"}}, then="time.sleep(60)")
    started = time.time()
    assert model_call.run(binary, dict(os.environ), ASK, lambda e: False) is None
    error, _ = _run(binary, timeout=0.5)
    assert (error["status"], error["type"]) == (504, "timeout_error") and time.time() - started < 20


@pytest.mark.parametrize(("status", "said", "expected"), [
    (400, "API Error: 400 tools.0: bad", (400, "invalid_request_error", "tools.0: bad")),
    (429, "API Error: Request rejected (429) · slow down", (429, "rate_limit_error", "slow down")),
    (401, "Failed to authenticate. API Error: 401 bad token", (401, "authentication_error", "bad token")),
    (None, "Not logged in", (502, "api_error", "Not logged in"))])
def test_anthropics_error_is_rebuilt(cli, status, said, expected):
    binary, _ = cli({"type": "result", "is_error": True, "api_error_status": status, "result": said})
    error, events = _run(binary)
    assert (error["status"], error["type"], error["message"]) == expected and events == []


def test_too_large_and_silent(cli):
    binary, _ = cli()
    assert _run(binary)[0]["status"] == 502
    big = {**ASK, "messages": [{"role": "user", "content": "x" * model_call.SETTINGS_LIMIT}]}
    assert _run(binary, big)[0]["type"] == "request_too_large"


def test_system_blocks_become_one_text():
    assert model_call.system_text([{"type": "text", "text": "a", "cache_control": {}}, {"type": "text", "text": "b"}]) \
        == "a\n\nb"
    assert model_call.system_text(None) == ""
