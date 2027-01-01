"""The open questions a story review was stored with, as rows the approver reads.

Whoever posts a review may store what is still open in three places of its
``request_json``: ``open_questions`` (any shape: a sentence, a list, objects, a
map by id), ``why_brief.gaps`` (the story loop's own open points, each with a
``proposed_action``), and a ``decisions`` entry its gate could not take as a
row. ``of_review`` reads all three, so the page that asks for approval
(``services.board_decisions``) cannot leave one out. Total over malformed
input: it never raises, and content it does not recognise is shown as text.
"""
from __future__ import annotations

import re

#: The fields that have a place of their own on the page, best first. They only choose the place: the words
#: of every other field are shown beside the question, so a name missing here loses nothing.
_TEXT = ("plain_question", "question", "prompt", "text", "detail", "title", "body")
_RECOMMENDED = ("recommended", "recommendation", "proposed_action", "default")
_REASONING = ("reasoning", "why", "context")
#: A gap's own labels in the story loop's brief, which say nothing to an approver.
_GAP_LABELS = ("type", "claim_ref")
#: How a `resolved` that says "not closed" begins. Anything else in it says what closed the gap.
_STILL_OPEN = re.compile(r"(no|not|none|never|false|open|pending|unresolved)\b", re.IGNORECASE)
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


def _from_object(d: dict, depth: int) -> list[dict]:
    """One question, unless every value is itself a list or an object: then questions by id or by group."""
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


def _gaps(request_json: dict) -> list[dict]:
    brief = request_json.get("why_brief")
    gaps = brief.get("gaps") if isinstance(brief, dict) else None
    if isinstance(gaps, list):
        gaps = [{k: v for k, v in g.items() if k not in _GAP_LABELS} if isinstance(g, dict) else g
                for g in gaps if not _closed(g)]
    return normalise(gaps)


def _closed(gap) -> bool:
    """A gap whose `resolved` says what closed it is a record, not a question."""
    said = _words(gap.get("resolved")) if isinstance(gap, dict) else ""
    return bool(said) and not _STILL_OPEN.match(said)


def _without_a_gate_row(request_json: dict, carried: set[str]) -> list[dict]:
    decisions = request_json.get("decisions")
    return normalise([
        d for d in (decisions if isinstance(decisions, list) else [])
        if not (isinstance(d, dict) and str(d.get("id") or "") in carried)
    ])


def of_review(request_json, *, carried: set[str], is_member: bool) -> list[dict]:
    """Every open question stored with a review, each once.

    ``carried``: the decision ids the gate shows as rows of their own. The
    why-brief is the team's own notes, and a board link goes to people outside
    the workspace, so its gaps are for members, who are the ones who approve."""
    rj = request_json if isinstance(request_json, dict) else {}
    return [
        *normalise(rj.get("open_questions")),
        *_without_a_gate_row(rj, carried),
        *(_gaps(rj) if is_member else []),
    ]
