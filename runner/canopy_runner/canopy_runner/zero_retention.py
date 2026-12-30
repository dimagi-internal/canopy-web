"""Does Anthropic keep what an API key sends? Asked by a sensitive-data box
(`cloud_runner._retention_check`), which otherwise takes a person's word for its key.

Anthropic refuses a Covered Model to a workspace that keeps nothing, so the refusal is
the proof. An answer does not prove the opposite: Anthropic may have approved the
organisation to use the model with zero retention.
https://platform.claude.com/docs/en/manage-claude/api-and-data-retention#model-specific-data-retention-requirements
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

COVERED_MODEL = "claude-opus-5-6"


def ask(key: str, *, timeout: float) -> tuple[int, str]:
    """(HTTP status, body) of one fixed prompt to `COVERED_MODEL` on this key."""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", method="POST",
        data=json.dumps({"model": COVERED_MODEL, "max_tokens": 16,
                         "messages": [{"role": "user", "content": "Reply with OK"}]}).encode(),
        headers={"content-type": "application/json", "anthropic-version": "2023-06-01",
                 "x-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def verdict(status: int, body: str) -> tuple[str, str]:
    """(health status, sentence) for an answer from `ask`. A warning at worst: an answer
    is for a person to look into, never a reason to stop the box."""
    if status == 400 and "must have data retention enabled" in body:
        return "ok", f"Anthropic keeps nothing for this key: it refused {COVERED_MODEL}, which needs retention"
    if status == 200:
        return "warn", (f"{COVERED_MODEL} answered on this key, so either its workspace keeps requests for 30 days "
                        "or Anthropic approved the model with zero retention. Check Data retention for the key's "
                        "workspace in the Claude Console")
    return "warn", f"could not tell whether this key's workspace keeps requests (HTTP {status})"
