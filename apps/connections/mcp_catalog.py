"""A provider's MCP servers and what each of their tools is: the catalog half of the one model a turn's MCP servers
are generated from (`mcp_manifest`). Design: docs/architecture/vault-connections.md.

A provider names its catalog (`Provider.mcp_catalog`), a JSON snapshot committed in `mcp_catalogs/<name>.json` and
written from the servers themselves (`manage.py mcp_catalog <provider> --write`): each server's `tools/list` and its
`/.well-known/oauth-protected-resource`, which Google answers with no sign-in. `--check` reports how the live servers
differ from the snapshot. Nobody edits a snapshot by hand.

Every tool has exactly one class, derived from the provider's own annotations and one overlay the annotations cannot
express (`Provider.reaches_people`, the tools that send something to another person):

- `reach`: in `reaches_people`;
- `delete`: `destructiveHint`;
- `read`: `readOnlyHint`;
- `change`: anything else.

A lend allows a set of classes (`ConnectionGrant.tool_classes`); the manifest splits each server's tools by it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from .providers.base import Provider

CLASSES = ("read", "change", "delete", "reach")
#: A lend made today allows only this; the lender widens it (`api.set_grant_tools`).
DEFAULT_LEND_CLASSES = ("read",)
CATALOG_DIR = Path(__file__).resolve().parent / "mcp_catalogs"
HTTP_TIMEOUT = 20


@dataclass(frozen=True)
class McpTool:
    name: str
    title: str = ""
    read_only: bool = False
    destructive: bool = False


@dataclass(frozen=True)
class McpServer:
    key: str
    url: str
    self_url: str = ""
    scopes_supported: tuple[str, ...] = ()
    #: Empty when the server lists its tools only after sign-in: then it is offered whole or not at all.
    tools: tuple[McpTool, ...] = ()


def _server(raw: dict) -> McpServer:
    return McpServer(
        key=raw["key"], url=raw["url"], self_url=raw.get("self_url", ""),
        scopes_supported=tuple(raw.get("scopes_supported") or ()),
        tools=tuple(McpTool(name=t["name"], title=t.get("title", ""), read_only=bool(t.get("read_only")),
                            destructive=bool(t.get("destructive"))) for t in raw.get("tools") or ()),
    )


@cache
def _load(name: str) -> tuple[McpServer, ...]:
    data = json.loads((CATALOG_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return tuple(_server(s) for s in data["servers"])


def servers(provider_cls: type[Provider]) -> tuple[McpServer, ...]:
    """The provider's MCP servers, from its committed catalog; none for a provider with no catalog."""
    name = getattr(provider_cls, "mcp_catalog", "")
    return _load(name) if name else ()


def tool_class(provider_cls: type[Provider], tool: McpTool) -> str:
    if tool.name in getattr(provider_cls, "reaches_people", frozenset()):
        return "reach"
    if tool.destructive:
        return "delete"
    if tool.read_only:
        return "read"
    return "change"


def clean_classes(value) -> list[str]:
    """`value` as a sorted-by-`CLASSES` list of known classes; ValueError on anything else."""
    if not isinstance(value, (list, tuple)) or any(not isinstance(v, str) for v in value):
        raise ValueError("tool_classes must be a list of class names")
    unknown = sorted(set(value) - set(CLASSES))
    if unknown:
        raise ValueError(f"unknown tool class: {', '.join(unknown)} (known: {', '.join(CLASSES)})")
    return [c for c in CLASSES if c in value]


# ---- writing and checking a snapshot (the management command) ------------------------------------------------------

def _rpc_tools(url: str) -> list[dict]:
    resp = requests.post(url, timeout=HTTP_TIMEOUT, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                                          "params": {}},
                         headers={"Accept": "application/json, text/event-stream"})
    resp.raise_for_status()
    body = resp.text
    if resp.headers.get("Content-Type", "").startswith("text/event-stream"):
        body = next((ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")), "{}")
    tools = (json.loads(body).get("result") or {}).get("tools") or []
    out = []
    for t in tools:
        hints = t.get("annotations") or {}
        out.append({"name": t["name"], "title": hints.get("title") or t.get("title") or "",
                    "read_only": bool(hints.get("readOnlyHint")), "destructive": bool(hints.get("destructiveHint"))})
    return sorted(out, key=lambda t: t["name"])


def _scopes(url: str) -> list[str]:
    scheme, _, rest = url.partition("://")
    host, _, path = rest.partition("/")
    resp = requests.get(f"{scheme}://{host}/.well-known/oauth-protected-resource/{path}", timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return sorted(resp.json().get("scopes_supported") or [])


def fetch(seed: tuple[McpServer, ...]) -> dict:
    """The catalog as the live servers describe themselves, for the servers `seed` names (key, url, self_url)."""
    return {"servers": [{"key": s.key, "url": s.url, "self_url": s.self_url, "scopes_supported": _scopes(s.url),
                         "tools": _rpc_tools(s.url)} for s in seed]}


def diff(old: dict, new: dict) -> list[str]:
    """One line per difference between two catalogs: a server or tool added or removed, a hint or scope changed."""
    lines: list[str] = []
    olds = {s["key"]: s for s in old.get("servers", [])}
    news = {s["key"]: s for s in new.get("servers", [])}
    for key in sorted(olds.keys() | news.keys()):
        a, b = olds.get(key), news.get(key)
        if a is None or b is None:
            lines.append(f"{key}: server {'added' if a is None else 'removed'}")
            continue
        if sorted(a.get("scopes_supported") or []) != sorted(b.get("scopes_supported") or []):
            lines.append(f"{key}: scopes_supported changed")
        at = {t["name"]: t for t in a.get("tools") or []}
        bt = {t["name"]: t for t in b.get("tools") or []}
        for name in sorted(at.keys() | bt.keys()):
            if name not in bt:
                lines.append(f"{key}.{name}: tool removed")
            elif name not in at:
                lines.append(f"{key}.{name}: tool added")
            elif (at[name].get("read_only"), at[name].get("destructive")) != (bt[name].get("read_only"),
                                                                             bt[name].get("destructive")):
                lines.append(f"{key}.{name}: hints changed")
    return lines
