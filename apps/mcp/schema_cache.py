"""`tools/list` without re-inlining every tool's JSON schema on every call.

FastMCP's `DereferenceRefsMiddleware` (on by default) inlines each tool's `$ref`s
before a list goes out, because some clients cannot follow them. It does that on
EVERY `tools/list`, for every one of this server's ~1,000 tools (every REST route
is a tool, `api_tools.py`), and it does it on the event loop: about 95% of a
list's time, and the loop serves every other request on the task meanwhile (one
uvicorn process per task). The answer only changes when a schema does.

So the same inlining, memoized per schema. The key is the schema's JSON text,
never the object's identity: providers build tools per request, and an id can be
reused once its object is gone. Each call gets its own copy back (`json.loads` of
the cached text), so nothing downstream can mutate another response's schema.
"""
from __future__ import annotations

import functools
import json
from collections.abc import Sequence
from typing import Any

from fastmcp.server.middleware.dereference import DereferenceRefsMiddleware
from fastmcp.utilities.json_schema import dereference_refs

#: Distinct schemas held. The server has ~1,000 tools, a few with a per-caller
#: variant; past this the least recently used drop out and are recomputed.
CACHE_SIZE = 4096


@functools.lru_cache(maxsize=CACHE_SIZE)
def _dereferenced_text(raw: str) -> str:
    return json.dumps(dereference_refs(json.loads(raw)))


def dereferenced(schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """`dereference_refs(schema)`, computed once per distinct schema; None when the
    schema has nothing to inline (no `$ref`, no `$defs`) and goes out as it is."""
    if schema is None:
        return None
    raw = json.dumps(schema, sort_keys=True)
    if '"$ref"' not in raw and '"$defs"' not in raw:
        return None
    return json.loads(_dereferenced_text(raw))


class CachedDereferenceRefsMiddleware(DereferenceRefsMiddleware):
    """`DereferenceRefsMiddleware` with its per-schema work memoized. Build the
    server with `dereference_schemas=False` and add this in its place."""

    async def on_list_tools(self, context, call_next) -> Sequence:
        tools = await call_next(context)
        out = []
        for tool in tools:
            updates: dict[str, object] = {}
            if (params := dereferenced(tool.parameters)) is not None:
                updates["parameters"] = params
            if (output := dereferenced(tool.output_schema)) is not None:
                updates["output_schema"] = output
            out.append(tool.model_copy(update=updates) if updates else tool)
        return out

    async def on_list_resource_templates(self, context, call_next) -> Sequence:
        templates = await call_next(context)
        out = []
        for t in templates:
            params = dereferenced(t.parameters)
            out.append(t.model_copy(update={"parameters": params}) if params is not None else t)
        return out
