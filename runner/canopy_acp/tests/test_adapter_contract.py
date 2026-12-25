"""The REAL adapter and the REAL Claude Code against a scripted Anthropic API on localhost.

What `test_live_adapter.py` checks with a signed-in account and tokens, this checks with
neither, so anyone (an agent's shell included) can run it before an adapter bump:

    ACP_ADAPTER_PATH=…/node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js \\
        pytest tests/test_adapter_contract.py

The model's side is fixed, so a difference between two adapter versions is the adapter's.
Skipped unless ACP_ADAPTER_PATH is set and a `claude` is installed.
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from canopy_acp import AcpAgent, UpdateReducer
from canopy_acp.client import claude_cli_status

pytestmark = pytest.mark.skipif(
    not os.environ.get("ACP_ADAPTER_PATH") or not claude_cli_status()["path"],
    reason="set ACP_ADAPTER_PATH, with a current `claude` installed",
)

# A thinking block's signature names its kind (canopy_transcript.narration).
NARRATION, REASONING = "Eg0KC0IJbmFycmF0aW9u", "EgwKCkIIdGhpbmtpbmc="


def text(words):
    return {"type": "text", "text": words}


def thinking(words, signature):
    return {"type": "thinking", "thinking": words, "signature": signature}


def tool(call_id, name, **args):
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def bash(call_id, command):
    return tool(call_id, "Bash", command=command, description="Run it")


class ScriptedApi:
    """Answers the Nth model call of a turn with `script[N]` (N = tool results so far)."""

    def __init__(self, script):
        self.script, self.calls = script, []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
                self.send_response(200)
                if not self.path.split("?")[0].endswith("/messages"):
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens": 1}')
                    return
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                api.answer(self.wfile, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, out, body):
        sent = json.dumps(body["messages"])
        if body.get("tools") and "CONTRACT-PROMPT" in sent:
            self.calls.append(sent)
            done = sent.count('"type": "tool_result"')
            blocks = self.script[min(done, len(self.script) - 1)]
        else:
            blocks = [text("a title")]   # Claude Code's own side calls

        def event(kind, **data):
            out.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())
            out.flush()

        event("message_start", message={
            "id": f"msg_{time.monotonic_ns()}", "type": "message", "role": "assistant",
            "model": body["model"], "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}})
        for i, block in enumerate(blocks):
            empty = {"text": {"text": ""}, "thinking": {"thinking": "", "signature": ""},
                     "tool_use": {"input": {}}}[block["type"]]
            event("content_block_start", index=i, content_block={**block, **empty})
            if block["type"] == "text":
                deltas = [{"type": "text_delta", "text": block["text"]}]
            elif block["type"] == "tool_use":
                deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
            else:
                if block["signature"] == REASONING:
                    time.sleep(0.6)   # reasoning takes time to open; narration comes at once
                deltas = [{"type": "thinking_delta", "thinking": block["thinking"]},
                          {"type": "signature_delta", "signature": block["signature"]}]
            for delta in deltas:
                event("content_block_delta", index=i, delta=delta)
            event("content_block_stop", index=i)
        calls_tool = any(b["type"] == "tool_use" for b in blocks)
        event("message_delta", usage={"output_tokens": 1}, delta={
            "stop_reason": "tool_use" if calls_tool else "end_turn", "stop_sequence": None})
        event("message_stop")


@pytest.fixture
def run(tmp_path):
    """run(script, mode=, ask_human=, during=) -> (result, reducer, api, during's answer)."""
    opened = []

    def go(script, *, mode="bypassPermissions", ask_human=None, during=None):
        api, updates = ScriptedApi(script), []
        cwd = tmp_path / "work"
        cwd.mkdir(exist_ok=True)
        # A config dir and key of its own: nothing of this machine's sign-in is used.
        env = {"ANTHROPIC_BASE_URL": api.url, "ANTHROPIC_API_KEY": "not-a-key",
               "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        agent = AcpAgent(cwd=cwd, env=env, ask_human=ask_human,
                         on_update=lambda _sid, update: updates.append(update))
        opened.extend([agent.close, api.server.shutdown])
        agent.start()
        agent.session_id = agent.new_session()
        agent.set_mode(mode).result(timeout=20)
        pending = agent.prompt("CONTRACT-PROMPT")
        extra = during(agent, api) if during else None
        result = pending.result(timeout=60)
        reducer = UpdateReducer()
        for update in updates:
            reducer.apply(update)
        return result, reducer, api, extra

    yield go
    for close in opened:
        close()


def _once_running(api):
    deadline = time.time() + 30
    while not api.calls and time.time() < deadline:
        time.sleep(0.1)
    assert api.calls, "the turn never reached the model"
    time.sleep(2)   # let the tool start


def test_narration_is_the_reply_and_reasoning_is_not(run):
    result, reducer, _api, _ = run([
        [thinking("REASONING", REASONING), thinking("NOTE-ONE ", NARRATION), bash("toolu_1", "echo one")],
        [thinking("NOTE-TWO ", NARRATION), bash("toolu_2", "echo two")],
        [text("DONE")]])
    assert result["stopReason"] == "end_turn"
    assert reducer.assistant_text.split() == ["NOTE-ONE", "NOTE-TWO", "DONE"]
    assert "NOTE" not in reducer.thinking_text
    assert [(c.id, c.tool_name, c.is_complete, c.is_error, c.result_text.strip())
            for c in reducer.tool_calls] == [("toolu_1", "Bash", True, False, "one"),
                                             ("toolu_2", "Bash", True, False, "two")]


def test_cancel_ends_the_turn_as_cancelled(run):
    def stop(agent, api):
        _once_running(api)
        agent.cancel()
    result, _, api, _ = run([[bash("toolu_1", "sleep 30")], [text("LATE")]], during=stop)
    assert result["stopReason"] == "cancelled"
    assert len(api.calls) == 1


def test_a_steer_reaches_the_running_turn(run):
    def steer(agent, api):
        _once_running(api)
        return agent.steer("STEERED-WORDS").result(timeout=30)
    result, reducer, api, outcome = run([[bash("toolu_1", "sleep 5")], [text("DONE")]], during=steer)
    assert outcome["outcome"] == "injected"
    assert "STEERED-WORDS" in api.calls[-1]
    assert (result["stopReason"], reducer.assistant_text) == ("end_turn", "DONE")


def test_a_question_reaches_the_person_and_the_answer_the_model(run):
    asked = []

    def answer(method, params):
        asked.append(method)
        name, field = next(iter(params["requestedSchema"]["properties"].items()))
        assert [o["const"] for o in field["oneOf"]] == ["Red", "Blue"]
        return {"action": "accept", "content": {name: "Blue"}}
    question = {"question": "Pick one?", "header": "Colour", "multiSelect": False,
                "options": [{"label": "Red", "description": "r"}, {"label": "Blue", "description": "b"}]}
    result, _, api, _ = run([[tool("toolu_1", "AskUserQuestion", questions=[question])], [text("DONE")]],
                            ask_human=answer)
    assert (asked, result["stopReason"]) == (["elicitation/create"], "end_turn")
    assert "Blue" in api.calls[-1].split('"tool_result"')[-1]


def test_a_permission_prompt_offers_yes_and_no(run, tmp_path):
    asked = []

    def allow(method, params):
        asked.append((method, {o["kind"] for o in params["options"]}))
        # `standing_yes` knows a tool by this field.
        assert params["toolCall"]["name"] == "Bash"
        option = next(o for o in params["options"] if o["kind"] == "allow_once")
        return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    run([[bash("toolu_1", "touch made-it")], [text("DONE")]], mode="default", ask_human=allow)
    assert len(asked) == 1 and asked[0][0] == "session/request_permission"
    assert {"allow_once", "reject_once"} <= asked[0][1]
    assert (tmp_path / "work" / "made-it").exists()


HELD = "mkdir -p a b; touch b/kept; cd a\ncd ../a; rm -f ../b/*"


def test_a_held_delete_goes_back_to_the_agent_and_only_its_rewrite_asks(run, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    asked = []

    def refuse(method, params):
        asked.append(params)
        return {"outcome": {"outcome": "selected", "optionId": params["options"][-1]["optionId"]}}
    # The pause stands for the model writing its rewrite (held_delete_hook.TOGETHER_SECONDS).
    _, _, api, _ = run([[bash("toolu_1", HELD)], [bash("toolu_2", "sleep 3")], [bash("toolu_3", HELD)],
                        [text("DONE")]], ask_human=refuse)
    assert "full literal path" in api.calls[1].split('"tool_result"')[-1]
    assert [p["toolCall"]["toolCallId"] for p in asked] == ["toolu_3"]


def test_a_held_delete_with_nobody_there_is_refused_with_the_reason(run, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "work" / "b").mkdir(parents=True)
    kept = tmp_path / "work" / "b" / "kept"
    kept.touch()
    _, _, api, _ = run([[bash("toolu_1", HELD)], [text("DONE")]])
    assert "Nobody is watching" in api.calls[-1].split('"tool_result"')[-1]
    assert kept.exists()


def test_a_delete_with_a_full_path_runs_unasked(run, tmp_path):
    """The rewrite the advice asks for must be one Claude Code lets through."""
    folder = tmp_path / "work" / "b"
    folder.mkdir(parents=True)
    (folder / "old").touch()
    asked = []
    run([[bash("toolu_1", f"rm -f {folder}/*")], [text("DONE")]],
        ask_human=lambda method, params: asked.append(params))
    assert asked == [] and not (folder / "old").exists()
