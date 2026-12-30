"""A scripted Anthropic API on localhost: the REAL Claude Code runs against it, with no account and no tokens.

Shared by `test_adapter_contract.py` and canopy_runner's `test_live_dialog.py` (which loads it by path).
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
