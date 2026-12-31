"""Where attention items come from — a string registry, like the timeline's.

Each entry names an `items(request, *, slugs)` callable in the app that owns
the thing. Resolved by dotted path so a product app can add a source without
this framework app importing it. A source that raises is logged and skipped:
one broken subsystem never blanks someone's Home.
"""
from __future__ import annotations

import logging
from importlib import import_module

from .types import AttentionRow

logger = logging.getLogger(__name__)

#: (kind, "module.path"). Each module exposes `items(request, *, slugs)`.
REGISTRY: list[tuple[str, str]] = [
    ("task", "apps.agents.attention"),
    ("access_request", "apps.attention.access_requests"),
    ("sign_off", "apps.host_grants.attention"),
    ("session_handoff", "apps.canopy_sessions.attention"),
    ("session_blocked", "apps.canopy_sessions.attention_blocked"),
    ("session_finished", "apps.canopy_sessions.attention_finished"),
    ("saved_work", "apps.canopy_sessions.attention_saved"),
    ("schedule_result", "apps.canopy_sessions.attention_schedule_results"),
    ("computer_task", "apps.harness.attention_computer_tasks"),
    ("session_moved", "apps.canopy_sessions.attention_moved"),
    ("wait_stopped", "apps.canopy_sessions.attention_waits"),
    ("learning_question", "apps.brain.attention"),
]


def gather(request, *, slugs: set[str]) -> list[AttentionRow]:
    out: list[AttentionRow] = []
    for kind, path in REGISTRY:
        try:
            out.extend(import_module(path).items(request, slugs=slugs))
        except Exception:  # noqa: BLE001 — one source must not blank the list
            logger.exception("attention source %s failed", kind)
    return out
