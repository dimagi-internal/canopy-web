"""One plain model call, answered by a runner's Claude Code: no turn, no agent, no session.

`answer` offers the call to the workspace's cloud runners over their control channel, again and
again until one has room, since a full runner lets an offer go by. The first with room takes it
(`take`), makes it on its Claude subscription (`canopy_acp.model_call`) and sends Anthropic's
events back in numbered parts (`pass_on`), which reach the waiting request over the channel layer.
The frame carries only the call's id.

Nothing is stored: the request waits in the cache until a runner takes it, `OFFER_SECONDS` at
most, and the answer only passes through. So a lost part or a runner that dies ends the call with
an error, and the caller asks again.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.core.cache import cache

#: How long a call waits for a runner with room.
OFFER_SECONDS = 10
#: How often a waiting call is offered again: a runner keeps no list of what it had no room for.
OFFER_AGAIN_SECONDS = 1
#: A runner reports at least every 15 s while Claude is quiet; past this it is gone.
SILENCE_SECONDS = 45
#: The longest call, Anthropic's SDKs' own default.
CALL_SECONDS = 600


class Failed(Exception):  # noqa: N818 — the call's answer, in Anthropic's terms
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message


def _group(call_id) -> str:
    return f"model-call.{uuid.UUID(str(call_id)).hex}"


def _key(call_id, what: str) -> str:
    return f"harness.model_call:{uuid.UUID(str(call_id)).hex}:{what}"


def runners_for(workspace_id: str) -> list:
    """The cloud runners a workspace's own calls may run on now: its runner order, or its nearest
    ancestor's, as for an agent there with none of its own. Each must serve the workspace. Not a
    sensitive-data box: those run on an API key."""
    from . import routing_orders  # noqa: PLC0415 — models load with a call
    from .models import Runner  # noqa: PLC0415 — models load with a call
    from .runner_requirements import is_sensitive_data_box  # noqa: PLC0415 — models load with a call

    order = routing_orders.workspace_order(workspace_id)
    return [r for r in order if r.kind == Runner.CLOUD and r.is_available and not r.directed_only()
            and not is_sensitive_data_box(r) and workspace_id in routing_orders.runner_tenant_slugs(r)]


async def answer(workspace_id: str, request: dict) -> AsyncIterator[list[dict]]:
    """Anthropic's events for `request`, in the batches they arrive in; an empty batch says the
    call is alive. Raises `Failed`."""
    from apps.realtime import groups  # noqa: PLC0415 — realtime imports harness

    runners = await sync_to_async(runners_for)(workspace_id)
    if not runners:
        raise Failed(503, "api_error", "no runner this workspace uses is online to answer")
    call_id = str(uuid.uuid4())
    layer = get_channel_layer()
    channel = await layer.new_channel()
    await layer.group_add(_group(call_id), channel)
    try:
        await cache.aset(_key(call_id, "request"), {"request": request, "runners": [str(r.pk) for r in runners]},
                         OFFER_SECONDS)

        async def offer():
            for runner in runners:
                await layer.group_send(groups.runner_group(runner.pk),
                                       {"type": "runner.model_call", "call_id": call_id})

        await offer()
        started = time.monotonic()
        deadline, offered_until, expected, taken = started + CALL_SECONDS, started + OFFER_SECONDS, 0, False
        while True:
            wait = SILENCE_SECONDS if taken else min(OFFER_AGAIN_SECONDS, offered_until - time.monotonic())
            try:
                part = await asyncio.wait_for(layer.receive(channel), min(wait, deadline - time.monotonic()))
            except TimeoutError:
                if not taken:
                    # A runner can have it and not have reported yet, also at the last moment.
                    taken = await cache.aget(_key(call_id, "runner")) is not None
                    if not taken and time.monotonic() >= offered_until:
                        raise Failed(529, "overloaded_error", "every runner is busy; try again") from None
                    if not taken:
                        await offer()
                    continue
                if time.monotonic() >= deadline:
                    raise Failed(504, "timeout_error", f"no answer in {CALL_SECONDS} seconds") from None
                raise Failed(502, "api_error", "the runner answering this stopped reporting") from None
            taken = True
            if part["seq"] != expected:
                raise Failed(502, "api_error", "part of the answer was lost")
            expected += 1
            if part["events"] or not part["done"]:
                yield part["events"]
            if part["error"]:
                raise Failed(part["error"]["status"], part["error"]["type"], part["error"]["message"])
            if part["done"]:
                return
    finally:
        # Before anything that waits: the runner's next report finds nobody listening.
        cache.delete_many([_key(call_id, "request"), _key(call_id, "runner")])
        await layer.group_discard(_group(call_id), channel)


def take(runner, call_id) -> dict | None:
    """The request, for the first runner it was offered to that asks. None for any other."""
    held = cache.get(_key(call_id, "request"))
    if held is None or str(runner.pk) not in held["runners"]:
        return None
    if not cache.add(_key(call_id, "runner"), str(runner.pk), CALL_SECONDS + SILENCE_SECONDS):
        return None
    cache.delete(_key(call_id, "request"))
    return held["request"]


def pass_on(runner, call_id, *, seq: int, events: list[dict], done: bool, error: dict | None) -> bool:
    """Hand a runner's part to the waiting request. False once nobody waits, which tells the
    runner to stop."""
    from apps.realtime import groups  # noqa: PLC0415 — realtime imports harness

    if cache.get(_key(call_id, "runner")) != str(runner.pk):
        return False
    groups.publish(_group(call_id), {"type": "model_call.part", "seq": seq, "events": events,
                                     "done": done, "error": error})
    return True
