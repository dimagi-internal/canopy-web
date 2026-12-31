"""Where a new turn's agent is pointed before it checks a pull request or finding again: the finding about it.

Two chats each measured the same change live, hours apart: the first had written its result on the learning finding, and
nothing pointed the second to it. When a turn's prompt names a finding, or a pull request that a finding's references,
proof or reason name, or the turn was sent to fix one (`SentToFix`), and a note or proof was written on that finding in
the last day, the envelope names the finding and when (`line_for`). It never says what the note says or that anything was
checked: whether a check happened cannot be told from its words. It tells; it refuses nothing.

* **Only the turn's own agent reads it** at its claim or on its own login or token (`own_turn`); anybody else reading the
  envelope is judged by what they may read themselves, and one who is not known is told nothing.
* **Whose findings**: `outputs.visible_to`'s, asked for the agent as in its own turn (`actor.for_turn`), and also for
  everyone `same_work` asks about and the person who answers for the turn. A learning run's turn is told nothing, nor one
  that gets no login of its agent's, nor one `same_work.is_closed` names. Findings about a person are never told of.
* **Costs** one query for a prompt that names neither, and a fixed number for any other."""
from __future__ import annotations

import datetime as dt
import re

from django.db.models import Q
from django.utils import timezone

from apps.events.models import Event
from apps.harness import same_work, turn_asker
from apps.harness.caller_context import acting_cap
from apps.harness.models import SentToFix, Turn
from apps.workspaces import role_cap
from apps.workspaces import services as wsvc

from . import actor as actor_mod
from . import findings, outputs
from .models import CANOPY_WIDE, PROJECT, BrainOutput

RECENT = dt.timedelta(hours=24)
#: The newest findings and log lines looked through, the ids read from one prompt, and the merges followed.
LOOKED_AT, NAMED, HOPS = 200, 20, 3

#: `finding 12`, `finding=12`, `findings 2 and 1`, `outputs/12`, `output_id=12`.
_FINDING = re.compile(r"\b(?:findings?(?:\s+|=)|outputs/|output_id=)#?(\d{1,9}(?:\s+and\s+#?\d{1,9})*)\b", re.IGNORECASE)
#: Its address, with or without the site, and `repo#41`.
_PULL = re.compile(r"(?<![\w.-])[\w.-]{1,100}/([\w.-]{1,100})/(?:pull|issues)/(\d+)|(?<![\w.-])([\w.-]{1,100})#(\d+)\b", re.IGNORECASE)
#: As agents write it: `canopy-web #41`, `canopy-web PR 41`, `canopy-web pull request 41`.
_SPACED = re.compile(r"(?<![\w.-])([\w.-]{1,100})\s+(?:(?:PR|pull request)\s+#?|#)(\d+)\b", re.IGNORECASE)
_MARKS = re.compile(r"`|\*\*")


def _pulls(text: str) -> tuple[set[str], set[str]]:
    """The pull requests `text` names (`repo#123`): those said outright, and those that may only look like one. "the PR
    #41" reads as `the#41`, so a spaced name with no hyphen in it counts only against one said outright."""
    text = _MARKS.sub("", text or "")
    said = {f"{(m[1] or m[3]).lower()}#{m[2] or m[4]}" for m in _PULL.finditer(text)}
    spaced = {f"{m[1].lower()}#{m[2]}" for m in _SPACED.finditer(text)}
    return said | {s for s in spaced if "-" in s}, {s for s in spaced if "-" not in s}


def _named(turn: Turn) -> tuple[set[int], tuple[set[str], set[str]]]:
    """The findings `turn` names or was sent to fix, and the pull requests it names."""
    ids = [int(n) for m in _FINDING.finditer(_MARKS.sub("", turn.prompt or "")) for n in re.findall(r"\d+", m[1])]
    sent = SentToFix.objects.filter(turn=turn, kind=SentToFix.FINDING).values_list("record_id", flat=True)
    return {*ids[:NAMED], *sent}, _pulls(turn.prompt)


def line_for(turn: Turn, reader=None, *, own_turn: bool = False) -> str:
    """The finding with the newest note about what `turn` names, as one line for its agent ("" for none), unless its own
    session wrote that note. `own_turn`: it is handed to the agent of this very turn; else `reader` is who reads it."""
    if same_work.is_closed(turn) or not (own_turn or reader is not None):
        return ""
    ids, (said, loose) = _named(turn)
    if not (ids or said or loose):
        return ""
    acting, why = actor_mod.for_turn(turn)
    if why in ("brain_run", "not_in_its_turn"):
        return ""
    readable = outputs.visible_to(turn.acting_agent.user, acting=acting).filter(
        kind=findings.FINDING, workspace_id__in=_in_organisation(turn), capability__purpose_class__in=(*CANOPY_WIDE, PROJECT))
    about = _all_may_read(_about(readable, ids, said, loose), turn, reader)
    for pk, at, by_turn in _notes(about):
        if not _in_its_session(by_turn, turn):
            return (f"before you check it again live: finding {pk} is about this and a note was written on it "
                    f"{at:%d %b %H:%M} UTC. Read it first; a new check is right after a later deploy or if asked for")
    return ""


def _in_organisation(turn: Turn) -> set[str]:
    """The workspaces of the turn's own organisation, so a finding is never told across two."""
    if not turn.tenant_slug:
        return set()
    roots = set(wsvc.tree_roots({turn.tenant_slug}).values())
    return roots | wsvc.descendant_slugs(roots) | {turn.tenant_slug}


def _about(readable, ids: set[int], said: set[str], loose: set[str]) -> dict[int, BrainOutput]:
    """The findings of `readable` with words written on them that are `ids` or name one of the pull requests."""
    todo, ids = ids, set(ids)
    for _ in range(HOPS):                                   # a merged one's notes are on the one it was merged into
        if not todo:
            break
        todo = set(readable.filter(pk__in=todo, status=findings.DUPLICATE, merged_into__isnull=False)
                   .values_list("merged_into_id", flat=True)) - ids
        ids |= todo
    rows = readable.filter(checked_at__gte=timezone.now() - RECENT).exclude(status=findings.DUPLICATE)
    if not (said or loose):
        rows = rows.filter(pk__in=ids)
    out = {}
    for row in rows.order_by("-checked_at", "-pk")[:LOOKED_AT]:
        proof = str((row.fix_proof or {}).get("checked") or "")
        refs = " ".join(str(r.get("url") or "") for r in row.fix_refs or [] if isinstance(r, dict))
        theirs, theirs_loose = _pulls(f"{refs} {row.status_why} {proof}")
        if (row.status_why or proof) and (row.pk in ids or said & (theirs | theirs_loose) or loose & theirs):
            out[row.pk] = row
    return out


def _all_may_read(about: dict[int, BrainOutput], turn: Turn, reader) -> dict[int, BrainOutput]:
    """Those of `about` that everyone told of the turn's work may read too, each as themselves."""
    asker, *others = same_work.readers_of(turn, reader) or [None]
    if asker is None or not about:
        return {}
    person, cap, pks = turn_asker.accountable_person(turn), acting_cap(turn), set(about)
    for user in {u.pk: u for u in (asker, person) if u is not None}.values():
        acting = None
        if (login_of := actor_mod.agent_of_login(user)) is not None and person is not None:
            # An agent dispatched it: what it may read in a turn the same person answers for.
            acting = actor_mod.Actor(user=user, person=person, agent=login_of, turn=turn)
        role_cap.apply(user, cap)
        pks &= set(outputs.visible_to(user, as_person=acting is None, acting=acting)
                   .filter(pk__in=pks).values_list("pk", flat=True))
    for user in others:             # reading the envelope, by a request not known here: only what needs none
        pks &= set(outputs.visible_to(user).filter(pk__in=pks).values_list("pk", flat=True))
    return {pk: row for pk, row in about.items() if pk in pks}


def _notes(about: dict[int, BrainOutput]) -> list[tuple[int, dt.datetime, str]]:
    """(finding, when, by which turn) of the newest note on each, newest first, from the event log: a status that changed,
    or a reason given. The same status sent again with no words writes none, though it moves `checked_at`."""
    if not about:
        return []
    out: dict[int, tuple[int, dt.datetime, str]] = {}
    for at, said in (Event.objects.filter(workspace_id__in={r.workspace_id for r in about.values()}, source="brain.output",
                                          kind="output.status", last_seen_at__gte=timezone.now() - RECENT,
                                          payload__output__in=list(about))
                     .order_by("-last_seen_at", "-pk").values_list("last_seen_at", "payload")[:LOOKED_AT]):
        if said.get("why") or said.get("from") != said.get("to"):
            out.setdefault(said["output"], (said["output"], at, str(said.get("turn") or "")))
    return list(out.values())


def _in_its_session(by_turn: str, turn: Turn) -> bool:
    """Whether the note was written by a turn of `turn`'s own session."""
    session = turn.home_session
    return bool(by_turn) and (by_turn == str(turn.pk) or session is not None and Turn.objects.filter(
        Q(chat_session=session) | Q(canopy_session=session), pk=by_turn).exists())
