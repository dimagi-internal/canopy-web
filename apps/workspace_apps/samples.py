"""Made-up answers an app declares for its test copies (`samples`): what its pages are told where the live app
would ask a connected account, canopy's AI model or the project's tasks.

A test copy runs code nobody may have approved yet, so nothing it asks for reaches anything real. Without a
sample such a call is refused with a sentence saying which one to add; with one, the page's own code runs end to
end on made-up answers. Top level, optional, template-only (no overlay op reaches it):

    "samples": {
      "connections": [
        {"provider": "salesforce", "method": "GET", "path": "query", "query": {"q": "*FROM Contact*"},
         "answer": {"status": 200, "body": {"records": [], "done": true}}},
        {"provider": "salesforce", "method": "PATCH", "path": "sobjects/Contact/*", "answer": {"status": 204}},
        {"provider": "google", "method": "GET", "path": "files/*", "refuse": "You can't open this file."}],
      "ai": [{"feature": "summary", "contains": "renewal", "answer": {"text": "They renew in May."}}],
      "tasks": [{"title": "Call the plumber", "due": "$today+3", "status": "todo"}]
    }

* The FIRST entry that fits answers. A connection entry fits on provider, method and path (`*` is one segment, as
  in `connections`), on each `query` parameter it names (`*` is any text) and on `contains`, text somewhere in the
  body. It must sit inside a call the app declares: a sample never makes an undeclared call work.
* An `ai` entry fits on `feature` and `contains` (text somewhere in the request). Its answer is `text`, `json`, or
  `tool_use` ({name, input}: the model asking the page to run its tool; skipped once the page has answered one).
* `tasks` rows are what the page reads; its task actions change them in the page's memory only. A row's
  `category` follows from its `status`, as a live task's does.

Connections and tasks are answered in the browser (`frontend/src/workspaceApps/sampleAnswers.ts`), AI here
(`ai_answer`). A template update that changes samples changes no access. Live pages never see them.

A date may count from today (`relative_dates.py`): `$today+3`, or `$today+1T09:00:00Z`, as the whole of a text.
"""
from __future__ import annotations

import json

from . import relative_dates

MAX_CHARS = 500_000
MAX_CONNECTIONS = 300
MAX_AI = 100
MAX_TASKS = 200
_METHODS = ("GET", "POST", "PATCH", "DELETE")
_TASK_KEYS = {"key", "title", "notes", "status", "category", "due", "priority", "labels", "assignee", "recurrence",
              "template"}


def _fail(where: str, why: str):
    raise ValueError(f"samples{where}: {why}")


def _known(where: str, item, keys: set[str]) -> dict:
    if not isinstance(item, dict):
        _fail(where, "must be an object")
    extra = sorted(str(k) for k in set(item) - keys)
    if extra:
        _fail(where, f"takes {', '.join(sorted(keys))}, not {', '.join(extra)}")
    return item


def _list(raw: dict, name: str, most: int) -> list:
    items = raw.get(name) or []
    if not isinstance(items, list) or len(items) > most:
        _fail(f".{name}", f"must be a list of at most {most}")
    return items


def _inside(declared: str, path: str) -> bool:
    want, got = declared.split("/"), path.split("/")
    return len(want) == len(got) and all(
        w == "*" or w == g or (w.startswith("*:") and g.endswith(w[1:])) for w, g in zip(want, got, strict=True))


def _is_declared(connections: list, provider: str, method: str, path: str) -> bool:
    mine = [e for e in connections if e["provider"] == provider]
    if path.startswith("composite/"):  # never declared itself: the calls it holds are
        return bool(mine)
    if method == "GET" and path.startswith("query/"):  # a query's next page
        path = "query"
    return any(ln["method"] == method and _inside(ln["path"], path)
               for e in mine for ln in (*e["reads"], *e["writes"]))


def _connection(where: str, raw, connections: list) -> dict:
    s = _known(where, raw, {"provider", "method", "path", "query", "contains", "answer", "refuse"})
    provider, method, path = str(s.get("provider") or ""), str(s.get("method") or "").upper(), str(s.get("path") or "")
    if method not in _METHODS:
        _fail(where, f"method must be one of {', '.join(_METHODS)}")
    if not _is_declared(connections, provider, method, path):
        _fail(where, f"{method} {path or '(no path)'} on {provider or '(no provider)'} is not a call this app "
                     "declares in `connections`")
    out: dict = {"provider": provider, "method": method, "path": path}
    query = s.get("query") or {}
    if not isinstance(query, dict) or not all(isinstance(v, str) for v in query.values()):
        _fail(f"{where}.query", "must be an object of {parameter: text}, where * is any text")
    if query:
        out["query"] = query
    if s.get("contains"):
        out["contains"] = str(s["contains"])
    if (s.get("answer") is None) == (s.get("refuse") is None):
        _fail(where, "give an `answer` or a `refuse` sentence, one of them")
    if s.get("refuse") is not None:
        out["refuse"] = str(s["refuse"])[:500]
        return out
    a = _known(f"{where}.answer", s["answer"], {"status", "body", "text"})
    status = a.get("status", 200)
    if isinstance(status, bool) or not isinstance(status, int) or not 200 <= status <= 599:
        _fail(f"{where}.answer.status", "must be an HTTP status, 200 to 599")
    out["answer"] = {"status": status, **{k: a[k] for k in ("body", "text") if k in a}}
    return out


def _ai(where: str, raw) -> dict:
    s = _known(where, raw, {"feature", "contains", "answer"})
    a = _known(f"{where}.answer", s.get("answer"), {"text", "json", "tool_use"})
    if len(a) != 1:
        _fail(f"{where}.answer", "give one of text, json or tool_use")
    if "text" in a and not isinstance(a["text"], str):
        _fail(f"{where}.answer.text", "must be text")
    if "tool_use" in a:
        use = _known(f"{where}.answer.tool_use", a["tool_use"], {"name", "input"})
        if not isinstance(use.get("name"), str) or not use["name"] or not isinstance(use.get("input", {}), dict):
            _fail(f"{where}.answer.tool_use", "must be {name, input}")
        a = {"tool_use": {"name": use["name"], "input": use.get("input") or {}}}
    return {**{k: str(s[k]) for k in ("feature", "contains") if s.get(k)}, "answer": dict(a)}


def _task(where: str, raw, i: int) -> dict:
    s = _known(where, raw, _TASK_KEYS)
    if not str(s.get("title") or "").strip():
        _fail(where, "needs a title")
    relative_dates.check(f"samples{where}.due", s.get("due"), date_only=True)
    return {**s, "key": str(s.get("key") or f"SAMPLE-{i + 1}"), "status": str(s.get("status") or "todo")}


def validate(raw, *, connections: list, ai: dict | None, tasks: dict | None) -> dict | None:
    """A normalised copy of a manifest's `samples`, None when it declares none, or ValueError naming what is wrong."""
    if raw in (None, {}):
        return None
    s = _known("", raw, {"connections", "ai", "tasks"})
    relative_dates.check("samples", s)
    if len(json.dumps(s, default=str)) > MAX_CHARS:
        _fail("", f"is larger than {MAX_CHARS} characters")
    out = {
        "connections": [_connection(f".connections[{i}]", c, connections)
                        for i, c in enumerate(_list(s, "connections", MAX_CONNECTIONS))],
        "ai": [_ai(f".ai[{i}]", a) for i, a in enumerate(_list(s, "ai", MAX_AI))],
        "tasks": [_task(f".tasks[{i}]", t, i) for i, t in enumerate(_list(s, "tasks", MAX_TASKS))],
    }
    if out["ai"] and not ai:
        _fail(".ai", "this app does not declare `ai`")
    if out["tasks"] and not tasks:
        _fail(".tasks", "this app does not declare `tasks`")
    if len({t["key"] for t in out["tasks"]}) != len(out["tasks"]):
        _fail(".tasks", "two rows have the same key")
    return {k: v for k, v in out.items() if v} or None


def ai_answer(made_up: dict, req: dict) -> dict | None:
    """The declared answer to a checked request (`ai.clean`), in the shape `ai.complete` answers; None if none fits."""
    said = json.dumps([req["system"], req["messages"]], ensure_ascii=False, default=str)
    answered = any(b["type"] == "tool_result" for b in req["messages"][-1]["content"])
    for s in made_up.get("ai") or []:
        a = s["answer"]
        if (s.get("feature", req["feature"]) != req["feature"] or s.get("contains", "") not in said
                or ("tool_use" in a and (answered or not req["tools"]))):
            continue
        out = {"model": req["model"], "stop_reason": "end_turn", "usage": {"input_tokens": 0, "output_tokens": 0}}
        if "tool_use" in a:
            return {**out, "text": "", "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "sample", **a["tool_use"]}]}
        text = a["text"] if "text" in a else json.dumps(a["json"], ensure_ascii=False)
        out |= {"text": text, "content": [{"type": "text", "text": text}]}
        if req["json_schema"] is not None:
            try:
                out["json"] = json.loads(text) if text else None
            except ValueError:
                out["json"] = None
        return out
    return None
