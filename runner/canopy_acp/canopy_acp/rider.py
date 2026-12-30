"""Putting a follow-up (a "rider") into the turn it rides, one still being set up included.

The box owns what a turn is and how it is reported (`cloud_runner.deliver_rider`); this
is the waiting and the asking.
"""
from __future__ import annotations

import threading
import time

from .client import STEER_METHOD

#: How long the adapter gets to take a steer. It answers once the message is queued
#: for the model, not when the model has read it.
STEER_TIMEOUT_SECONDS = 30
#: How long a rider waits for a turn that is still starting, and how often it looks. A
#: moved chat's first turn takes a minute to set up; past this it waits for the turn's end.
START_WAIT_SECONDS = 300
POLL_SECONDS = 0.5
#: The session is announced just before the prompt goes in. A rider can get there first, and is
#: offered again for this long, unless its turn's agent goes away meanwhile.
PROMPT_GRACE_SECONDS = 10

#: Turn id -> the riders being put into it, in the order they came. Each has a thread of its
#: own, and those that waited for one start wake together.
_LINES: dict[str, list] = {}
_LINES_CHANGED = threading.Condition()


def steer(agent, text: str):
    """Send `text` into `agent`'s running turn: `AcpAgent.steer`, else the same request over
    its connection. An agent made before the clone moved is an older AcpAgent, which may have none."""
    if hasattr(agent, "steer"):
        return agent.steer(text)
    return agent.conn.request(STEER_METHOD, {
        "sessionId": agent.session_id,
        "prompt": [{"type": "text", "text": text}],
        "_meta": {"steering": {"idleBehavior": "promptRequired"}},
    })


def wait_for_start(starting) -> None:
    deadline = time.monotonic() + START_WAIT_SECONDS
    while time.monotonic() < deadline and starting():
        time.sleep(POLL_SECONDS)


def put_in(host: str, *, starting, agent_of, refusal, steer) -> str:
    """Put a rider into its running turn `host`, after those that came before it. "" once it is
    in, else why it is not.

    `starting()`: the turn has no session yet. `agent_of()`: the agent driving it, or None.
    `refusal(agent)`: why it cannot take this rider, or "". `steer(agent)`: ask it to."""
    me = object()
    with _LINES_CHANGED:
        line = _LINES.setdefault(host, [])
        line.append(me)
    try:
        wait_for_start(starting)
        with _LINES_CHANGED:   # each ahead ends in bounded time
            _LINES_CHANGED.wait_for(lambda: line[0] is me)
        return _offer(agent_of=agent_of, refusal=refusal, steer=steer)
    finally:
        with _LINES_CHANGED:
            line.remove(me)
            if not line:
                _LINES.pop(host, None)
            _LINES_CHANGED.notify_all()


def _offer(*, agent_of, refusal, steer) -> str:
    until = time.monotonic() + PROMPT_GRACE_SECONDS
    while True:
        agent = agent_of()
        if reason := refusal(agent):
            return reason
        try:
            outcome = (steer(agent).result(timeout=STEER_TIMEOUT_SECONDS) or {}).get("outcome")
        except Exception as exc:  # noqa: BLE001 — any failure leaves the message for later
            return f"the adapter did not take it ({str(exc)[:160]})"
        if outcome == "injected":
            return ""
        # `promptRequired`: no prompt is running, and nothing was delivered.
        if outcome != "promptRequired" or time.monotonic() >= until:
            return "the running turn had just ended"
        time.sleep(POLL_SECONDS)
