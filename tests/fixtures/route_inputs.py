"""The least a route takes, made from the API's own schema, so a test can call every route past its validation."""
from __future__ import annotations

import json
import socket
from urllib.parse import urlencode

_BY_FORMAT = {"uuid": "00000000-0000-4000-8000-000000000001", "date-time": "2030-01-01T00:00:00Z", "date": "2030-01-01"}


def _value(schema: dict, defs: dict, name: str = "", depth: int = 0):
    if "$ref" in schema:
        return _value(defs[schema["$ref"].rsplit("/", 1)[-1]], defs, name, depth)
    if schema.get("default") is not None:
        return schema["default"]
    if "const" in schema or "enum" in schema:
        return schema.get("const", schema.get("enum", [None])[0])
    for either in ("anyOf", "oneOf", "allOf"):
        if either in schema:
            return _value(schema[either][0], defs, name, depth)
    if schema.get("format") in _BY_FORMAT:
        return _BY_FORMAT[schema["format"]]
    kind = schema.get("type")
    if kind in ("integer", "number"):
        return max(1, schema.get("minimum", 1))
    if kind == "boolean":
        return False
    if kind == "array":
        return [_value(schema.get("items", {}), defs, name, depth + 1)] if schema.get("minItems") else []
    if kind == "object" or "properties" in schema:
        needed = schema.get("required", ()) if depth < 6 else ()
        return {k: _value(v, defs, k, depth + 1) for k, v in schema.get("properties", {}).items() if k in needed}
    return "x@example.com" if "email" in name else "x" * max(1, schema.get("minLength", 1))


def sample_input(spec: dict, template: str, method: str) -> tuple[str, str]:
    """(query string, JSON body) holding only what `method template` requires, "" for none."""
    item, defs = spec["paths"][template], spec["components"]["schemas"]
    op = item[method.lower()]
    query = {p["name"]: _value(p["schema"], defs, p["name"]) for p in (*item.get("parameters", ()), *op.get("parameters", ()))
             if p["in"] == "query" and p.get("required")}
    body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    return urlencode(query), json.dumps(_value(body, defs)) if body else ""


def no_network(monkeypatch) -> None:
    """Nothing a swept route does may leave this machine: some check a made-up token or address with another service."""
    def refuse(*_args, **_kwargs):
        raise OSError("this test reaches no network")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
