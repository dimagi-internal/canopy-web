"""The `aggregate` class's guarantees, enforced at emit — never left to a learner's prompt.

A person who agrees to `aggregate` (and only that) is promised: their sessions count only toward patterns seen in the
sessions of at least `MIN_PEOPLE` people, nothing they said is quoted, and nobody can see that a pattern came from them.
`check` refuses any `pattern` that would break it, before anything is written:

* **Shape.** The body holds only `ALLOWED_FIELDS`, each a short string; never `evidence`, quotes, ids or links: no
  field or title holds a URL, a path into canopy, a UUID or a long number (`_ID_LIKE`).
* **Breadth.** The cited sessions were started by at least `MIN_PEOPLE` different people (`Session.created_by`, people
  only: an agent's login starting a session counts for no one, and a contact's conversation is never eligible) and number at least `MIN_SESSIONS`. Counting who STARTED a session,
  not who appears in it, keeps one person's sessions with bystanders from passing as many people's, and makes the
  CLIOPATRA attack (planted chats steering an aggregator to one target's details, arXiv 2603.09781) need that many
  member accounts in the workspace, each a person canopy admitted.
* **No words carried over.** No run of more than `MAX_SHARED_WORDS` words in the pattern (compared case-blind, word
  by word, `_words`) appears in any text the run was served from a cited session (`grounding._rows`, the same view
  and scrubbing), every page of it up to `MAX_ROWS_COMPARED`.
* **No one named.** No cited session's people are named in it: their first or last name (3+ letters) or their email's
  local part, as a whole word.

What `check` passes is stored as other outputs are, its lineage kept so a removal reaches it (`cascade`), but the
outputs API never shows an aggregate output's sources, sessions, people or sightings (`api_admin._outputs_out`).
The HCP alignment: the use is the purpose `HCP_PURPOSE`, and "never quoted" is the directive `HCP_NO_QUOTE` (HCP 2.0
6.1.5.2 purposes, 6.4 directives); HCP itself defines no minimum group size, so `MIN_PEOPLE` is canopy's own.
"""
from __future__ import annotations

import re
import unicodedata

from django.contrib.auth import get_user_model

from apps.agents.models import Agent

from . import grounding
from .models import BrainRun, BrainSource, SourceParticipant

KIND = "pattern"
MIN_PEOPLE = 5
MIN_SESSIONS = 5
#: The longest run of words a pattern may share with anything it was learned from.
MAX_SHARED_WORDS = 7
ALLOWED_FIELDS = ("pattern", "type", "why_it_matters", "suggested_fix")
MAX_FIELD_CHARS = 1200
#: How many rows of each cited session are compared for carried-over words.
#: Rows compared per page, and the most compared per source (a bound far beyond any session a run reads whole).
PAGE_ROWS = 2000
MAX_ROWS_COMPARED = 100_000
#: A URL, a canopy path, a UUID or a long number: an id or link that could lead back to a session or person.
_ID_LIKE = re.compile(r"(?i)\b(?:https?://|www\.)|(?:^|\s)/(?:w|api|sessions)/|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                      r"[0-9a-f]{4}-[0-9a-f]{12}\b|\b\d{5,}\b")
HCP_PURPOSE = "https://canopy.dimagi.com/hcp/purposes/aggregate-learning"
HCP_NO_QUOTE = "https://canopy.dimagi.com/hcp/actions/quote"
_WORD = re.compile(r"\w+", re.UNICODE)   # a possessive or hyphen splits, so "Kofi's" still names Kofi


class AggregateRefusedError(ValueError):
    """A pattern that would break the aggregate promise, with which part and why."""


def _words(text: str) -> list[str]:
    """The words of `text`, compared case-blind: every mark that is not a letter or digit splits (an apostrophe too,
    so "Kofi's" is "kofi" and "s"), on both sides of every comparison here."""
    return _WORD.findall(unicodedata.normalize("NFKC", text or "").casefold())


def _shingles(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _every_row(run: BrainRun, source: BrainSource):
    """Every row of `source` the run is served, page by page, up to `MAX_ROWS_COMPARED`."""
    after, seen = None, 0
    while seen < MAX_ROWS_COMPARED:
        rows = grounding._rows(run, source, after=after, limit=PAGE_ROWS)
        yield from rows
        seen += len(rows)
        if len(rows) < PAGE_ROWS:
            return
        after = rows[-1]["index"]


def check(run: BrainRun, body, sources: list[BrainSource], *, title: str = "") -> None:
    """Refuse (`AggregateRefusedError`) unless `body` and `title` keep every promise in the module docstring."""
    if not isinstance(body, dict) or not body.get("pattern"):
        raise AggregateRefusedError("a pattern's body is an object with a `pattern` sentence")
    extra = sorted(set(body) - set(ALLOWED_FIELDS))
    if extra:
        raise AggregateRefusedError(f"a pattern holds only {', '.join(ALLOWED_FIELDS)}; drop {', '.join(extra)} "
                                    "(never evidence, quotes, ids or links)")
    for field, value in body.items():
        if not isinstance(value, str) or len(value) > MAX_FIELD_CHARS:
            raise AggregateRefusedError(f"`{field}` is a string of at most {MAX_FIELD_CHARS} characters")
    for field, value in [("title", title or ""), *body.items()]:
        if _ID_LIKE.search(value):
            raise AggregateRefusedError(f"`{field}` holds a link, path or id; a pattern carries none")

    sessions = [s.session for s in sources if s.session is not None]
    agents = set(Agent.objects.filter(user__isnull=False).values_list("user_id", flat=True))
    starters = {s.created_by_id for s in sessions if s.created_by_id and s.created_by_id not in agents}
    if len(sessions) < MIN_SESSIONS or len(starters) < MIN_PEOPLE:
        raise AggregateRefusedError(
            f"a pattern must hold in at least {MIN_SESSIONS} sessions started by at least {MIN_PEOPLE} different "
            f"people; these {len(sessions)} were started by {len(starters)}. Read more, or emit nothing")

    said = " ".join([title or "", *(str(v) for v in body.values())])
    words = _words(said)
    mine = _shingles(words, MAX_SHARED_WORDS + 1)
    if mine:
        for source in sources:
            for row in _every_row(run, source):
                if mine & _shingles(_words(row.get("text") or ""), MAX_SHARED_WORDS + 1):
                    raise AggregateRefusedError(
                        f"the pattern repeats more than {MAX_SHARED_WORDS} words of a session it read; say it in "
                        "your own words")

    people = set(SourceParticipant.objects.filter(source__in=sources, user__isnull=False)
                 .values_list("user_id", flat=True)) | starters
    said_words = set(words)
    for first, last, email in get_user_model().objects.filter(pk__in=people).values_list(
            "first_name", "last_name", "email"):
        for name in (first, last, (email or "").split("@")[0]):
            for part in _words(name or ""):
                if len(part) >= 3 and part in said_words:
                    raise AggregateRefusedError("the pattern names someone in the sessions it read; describe what "
                                                "happened, never who")
