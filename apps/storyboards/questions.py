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

_TEXT = ("plain_question", "question", "prompt", "text", "detail", "title", "body")
_RECOMMENDED = ("recommended", "recommendation", "proposed_action", "default")
_REASONING = ("reasoning", "why", "context")
#: Lists in lists past this are not questions anybody wrote.
_MAX_DEPTH = 6


def _word(v) -> str:
    if isinstance(v, str):
        return v.strip()
    return str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else ""


def _first(d: dict, names: tuple[str, ...]) -> str:
    return next((w for w in (_word(d.get(n)) for n in names) if w), "")


def _question(text: str, recommended: str = "", reasoning: str = "") -> dict:
    return {"text": text, "recommended": recommended, "reasoning": reasoning}


def _from_object(d: dict, depth: int) -> list[dict]:
    text = _first(d, _TEXT)
    if not text:
        if any(isinstance(v, (dict, list)) or str(v).strip().endswith("?") for v in d.values()):
            return normalise([v for k, v in d.items() if k != "id"], depth)  # a map of questions by id
        text = "; ".join(f"{k}: {_word(v)}" for k, v in sorted(d.items()) if k != "id" and _word(v))
    options = d.get("options")
    options = [w for w in map(_word, options) if w] if isinstance(options, list) else []
    if text and options:
        text += f" Options: {'; '.join(options)}."
    return [_question(text, _first(d, _RECOMMENDED), _first(d, _REASONING))] if text else []


def normalise(items, depth: int = 0) -> list[dict]:
    """``[{text, recommended, reasoning}]`` from ``open_questions`` in any shape."""
    if depth > _MAX_DEPTH:
        return []
    if isinstance(items, dict):
        return _from_object(items, depth + 1)
    if isinstance(items, list):
        return [q for item in items for q in normalise(item, depth + 1)]
    return [_question(_word(items))] if _word(items) else []


def _gaps(request_json: dict) -> list[dict]:
    brief = request_json.get("why_brief")
    gaps = brief.get("gaps") if isinstance(brief, dict) else None
    if isinstance(gaps, list):
        # A gap with `resolved` is the record of a closed point, not a question.
        gaps = [g for g in gaps if not (isinstance(g, dict) and _word(g.get("resolved")))]
    return normalise(gaps)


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
