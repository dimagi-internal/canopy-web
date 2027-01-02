"""The open questions a story review was stored with, as rows the approver reads.

Whoever posts a review may store what is still open in several places of its
``request_json``: ``open_questions`` (any shape: a sentence, a list, objects, a
map by id) of the review, of its why-brief or of a scene, ``why_brief.gaps``
(the story loop's own open points, each with a ``proposed_action``), and a
``decisions`` entry its gate could not take as a row. ``of_review`` reads them
all, so the page that asks for approval (``services.board_decisions``) cannot
leave one out. FOR MEMBERS ONLY: these are the team's own words, whole, and a
board link goes to people outside. Total over malformed input: it never raises,
and content it does not recognise is shown as text.
"""
from __future__ import annotations

import json
import re

#: The fields that have a place of their own on the page, best first. They only choose the place: the words
#: of every other field are shown beside the question, so a name missing here loses nothing.
_TEXT = ("plain_question", "question", "prompt", "text", "detail", "title", "body")
_RECOMMENDED = ("recommended", "recommendation", "proposed_action", "default")
_REASONING = ("reasoning", "why", "context")
#: A gap's own labels in the story loop's brief, which say nothing to an approver.
_GAP_LABELS = ("type", "claim_ref")
#: How a field that says "not closed" begins.
_STILL_OPEN = re.compile(r"(no|not|none|never|false|open|pending|unresolved)\b", re.IGNORECASE)
#: What says "closed" and nothing else: a yes, or the day it was.
_CLOSED = re.compile(r"(yes|true|closed|resolved|done|\d{4}-\d\d-\d\d.*)[.!]?", re.IGNORECASE | re.DOTALL)
#: Lists in lists past this are not questions anybody wrote.
_MAX_DEPTH = 6


def _words(v, depth=0) -> str:
    """Any stored value as words."""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return "yes" if v else "no"
    if v is None or depth > _MAX_DEPTH:
        return ""
    if isinstance(v, dict):
        return _named(v, depth + 1)
    if isinstance(v, list):
        return "; ".join(w for w in (_words(x, depth + 1) for x in v) if w)
    return str(v)


def _named(d: dict, depth=0) -> str:
    pairs = ((k.replace("_", " "), _words(v, depth)) for k, v in sorted(d.items()))
    return "; ".join(f"{k}: {w}" for k, w in pairs if w)


def _question(text: str, recommended: str = "", reasoning: str = "") -> dict:
    return {"text": text, "recommended": recommended, "reasoning": reasoning}


def _closed(d: dict, *, gap: bool = False) -> bool:
    """Whether it clearly says it is closed. Anything unclear, or two fields that disagree, is still open.
    The story loop closes a ``gap`` by writing in `resolved` what closed it, in any words."""
    status, *said = (_words(v) if isinstance(v := d.get(k), (str, bool)) else ""
                     for k in ("status", "resolved", "closed", "resolved_at"))
    if (status and not _CLOSED.fullmatch(status)) or any(_STILL_OPEN.match(w) for w in said):
        return False
    return any(_CLOSED.fullmatch(w) for w in (status, *said)) or (gap and bool(said[0]))


def _from_object(d: dict, depth: int) -> list[dict]:
    """One question, unless every value is itself a list or an object: then questions by id or by group."""
    if _closed(d):
        return []
    left = {k: v for k, v in d.items() if k != "id" and _words(v)}
    known = {*_TEXT, *_RECOMMENDED, *_REASONING, "options"}
    if not known & set(left) and all(isinstance(v, (dict, list)) for v in left.values()):
        return normalise(list(left.values()), depth)
    asks = [k for k, v in left.items() if isinstance(v, str) and v.strip().endswith("?")]
    text_key = next((k for k in _TEXT if k in left), asks[0] if len(asks) == 1 else None)
    if text_key is None:
        return [_question(_named(left))]
    text = _words(left.pop(text_key))
    recommended, reasoning = (
        _words(left.pop(next((k for k in names if k in left), None), None)) for names in (_RECOMMENDED, _REASONING))
    options = _words(left.pop("options", None))
    if left:
        text += f" ({_named(left)})"
    if options:
        text += f" Options: {options}."
    return [_question(text, recommended, reasoning)]


def normalise(items, depth: int = 0) -> list[dict]:
    """``[{text, recommended, reasoning}]`` from ``open_questions`` in any shape."""
    if depth > _MAX_DEPTH:
        return []
    if isinstance(items, dict):
        return _from_object(items, depth + 1)
    if isinstance(items, list):
        return [q for item in items for q in normalise(item, depth + 1)]
    return [_question(_words(items))] if _words(items) and not isinstance(items, bool) else []


def _why_brief(request_json: dict) -> dict:
    brief = request_json.get("why_brief")
    if isinstance(brief, str):
        try:
            brief = json.loads(brief)
        except (ValueError, RecursionError):
            return {}
    return brief if isinstance(brief, dict) else {}


def _list(v) -> list:
    return v if isinstance(v, list) else []


def of_review(request_json, *, carried: set[str]) -> list[dict]:
    """Every open question stored with a review. ``carried``: the decision ids the gate shows as rows of their own."""
    rj = request_json if isinstance(request_json, dict) else {}
    brief = _why_brief(rj)
    gaps = [{k: v for k, v in g.items() if k not in _GAP_LABELS} if isinstance(g, dict) else g
            for g in _list(brief.get("gaps")) if not (isinstance(g, dict) and _closed(g, gap=True))]
    return [q for stored in (
        rj.get("open_questions"),
        [d for d in _list(rj.get("decisions")) if not (isinstance(d, dict) and str(d.get("id") or "") in carried)],
        gaps,
        brief.get("open_questions"),
        [n.get("open_questions") for n in _list(rj.get("narration")) if isinstance(n, dict)],
    ) for q in normalise(stored)]
