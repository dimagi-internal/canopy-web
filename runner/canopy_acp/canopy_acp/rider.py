"""Putting a follow-up (a "rider") into the turn it rides, one still being set up included.

The box owns what a turn is and how it is reported (`cloud_runner.deliver_rider`); this
is the waiting and the asking.
"""
from __future__ import annotations

import time

from .client import STEER_METHOD

#: How long the adapter gets to take a steer. It answers once the message is queued
#: for the model, not when the model has read it.
STEER_TIMEOUT_SECONDS = 30
#: How long a rider waits for a turn that is still starting, and how often it looks. A
#: moved chat's first turn takes a minute to set up; past this it waits for the turn's end.
START_WAIT_SECONDS = 300
POLL_SECONDS = 0.5
#: The session is announced just before the prompt goes in. A rider that waited for it can
#: get there first, and is offered again for this long.
PROMPT_GRACE_SECONDS = 10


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


def wait_for_start(starting) -> bool:
    """Wait while `starting()`. True if there was anything to wait for."""
    deadline, waited = time.monotonic() + START_WAIT_SECONDS, False
    while time.monotonic() < deadline and starting():
        waited = True
        time.sleep(POLL_SECONDS)
    return waited


def put_in(*, starting, agent_of, refusal, steer) -> str:
    """Put a rider into its running turn. "" once it is in, else why it is not.

    `starting()`: the turn has no session yet. `agent_of()`: the agent driving it, or None.
    `refusal(agent)`: why it cannot take this rider, or "". `steer(agent)`: ask it to."""
    offer_until = time.monotonic() + PROMPT_GRACE_SECONDS if wait_for_start(starting) else 0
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
        if outcome != "promptRequired" or time.monotonic() >= offer_until:
            return "the running turn had just ended"
        time.sleep(POLL_SECONDS)


def report(post, *, retry, tries: int = 3) -> None:
    """`post()` that the agent has the rider, again while `retry(status)`: one never
    reported started is run again when its turn ends, so it would be answered twice."""
    for attempt in range(tries):
        if not retry(post()):
            return
        time.sleep(attempt + 1)
