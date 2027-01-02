"""What a learning run's turn is told about itself: the learner, the target, who it answers to, the run, and the
sessions due. Built by the learning system, never by the turn.

A run's turn is an ordinary full-profile turn of its operator agent (`runs.start`): its entry skill may do anything
the agent's turns may, under the operator's turn mode and rails. What makes it a learning run is this context, put in
two places from one function: the run's first prompt (`runs.prompt`) and the turn's caller envelope
(`harness.caller_context`, key `brain_run`, read with `who_is_asking`). The sessions due are named by source id and
counted, never quoted: their words are read only through `brain_read`, so every read is recorded and eligibility,
consent and the cascade apply. Everything the turn makes in canopy is recorded against what it read (`lineage`).

It names the window the run reads in (`lookback_days`: sessions active in that many days, newest first) and the open
findings its learner already holds for this subject and workspace (`open_findings`, by id, key, title and sightings,
most recently seen first, capped; `findings.open_for`), so a run reuses a key for a problem already found instead of
minting a new one. A faded finding is not among them. And the ones dismissed within the cooldown (`dismissed_findings`,
most recently dismissed first, capped; `findings.dismissed_for`), so a run does not raise them again unless something
changed. Their titles are the learner's own words, already scrubbed.

The context is a typed, versioned document (`schemas.BrainRunContext`, `VERSION`): `document` builds it and checks it
against the type; `runs.start` keeps the one the run was started with (`BrainRun.context`), which the brain page shows
on the run. A new field is additive; a change in meaning is a new `VERSION`."""
from __future__ import annotations

import json

from apps.agents.models import AgentProject
from apps.canopy_sessions import access
from apps.harness.models import Turn

from . import alike, budget, findings, judgment, lanes, modes
from .models import BRAIN_RUN_KEY, BrainRun
from .reading import candidates, projects_read, verdicts
from .schemas import BrainRunContext

#: How many due source ids the envelope names at most; `sessions_due` is the whole count.
MAX_DUE_IDS = 200
#: How many due sessions the context names with their triage verdict (`triage`), best first.
MAX_TRIAGE = 20
#: The most of a person's reason a run's context quotes (`_said`).
WHY_SHOWN = 500
#: The context document's version: bump it when a field changes meaning, never for an added one.
VERSION = 1


def _name(u) -> str:
    return (u.get_full_name() or u.email or u.username) if u is not None else ""


def due(run: BrainRun) -> tuple[int, list[int], list[dict]]:
    """How many sources the run may still read; the first of them, best first (`triage`; past what it triaged, most
    recently active first); and the first `MAX_TRIAGE` sessions' verdicts ({source, score, reason}), best first."""
    qs = candidates(run)
    found = verdicts(run, qs)
    ids = [v.source for v in found][:MAX_DUE_IDS]
    if len(ids) < MAX_DUE_IDS:
        ids += list(qs.exclude(pk__in=ids).values_list("pk", flat=True)[:MAX_DUE_IDS - len(ids)])
    return qs.count(), ids, [{"source": v.source, "score": v.score, "reason": v.reason} for v in found[:MAX_TRIAGE]]


def document(run: BrainRun, *, accountable=None) -> dict:
    """The run's context document, checked against its type (`schemas.BrainRunContext`)."""
    return BrainRunContext.model_validate(block(run, accountable=accountable)).model_dump()


def block(run: BrainRun, *, accountable=None) -> dict:
    """The envelope's `brain_run`: everything the run is, by id and name, nothing a session said."""
    cap, t = run.capability, run.target
    count, ids, triaged = due(run) if run.state == BrainRun.OPEN else (0, [], [])
    if accountable is None and run.session_id is not None:
        first = (Turn.objects.filter(chat_session_id=run.session_id).order_by("created_at")
                 .select_related("initiator_user").first())
        accountable = getattr(first, "initiator_user", None)      # a system turn's accountable person
    lim, left = budget.limits(t), (budget.run_left(run) if run.state == BrainRun.OPEN else {"sources": 0, "outputs": 0})
    each, many = lanes.now(run), lanes.asks_many(run)
    total, known = _of_each(each, many, findings.open_for, findings.MAX_OPEN_IN_CONTEXT)
    gone_total, gone = _of_each(each, many, findings.dismissed_for, findings.MAX_DISMISSED_IN_CONTEXT)
    _, others = _of_each(each, many, _others, alike.MAX_TOLD)
    _, marks = _of_each(each, many, _predictions, judgment.MAX_DUE_IN_CONTEXT) if run.state == BrainRun.OPEN else (0, [])
    return {
        "version": VERSION,
        "run": run.pk, "state": run.state, "learner": cap.slug, "learner_name": cap.name,
        "mode": modes.mode_of(cap).slug, "lanes": _lanes(each) if many else [],
        "purpose_class": cap.purpose_class, "purpose": run.purpose, "entry": cap.entry,
        "output_kinds": list(cap.output_kinds or []),
        "subject_type": run.subject_type, "subject": run.subject, "scope": run.scope,
        "target": ({"id": t.pk, "kind": ("project" if t.project_id else "group" if t.group_id else "agent" if t.agent_id
                                         else "person" if t.person_id else "workspace"),
                    "workspace": t.workspace_id, "group": _group(run, t) if t.group_id else None,
                    "project": t.project.handle if t.project_id else "",
                    "agent": t.agent.slug if t.agent_id else "", "schedule_id": t.schedule_id}
                   if t is not None else None),
        "accountable": ({"email": accountable.email, "name": _name(accountable)} if accountable is not None else None),
        "sessions_due": count, "source_ids_due": ids, "triage": triaged, "lookback_days": budget.lookback_days(t),
        "open_findings_total": total, "open_findings": known,
        "dismissed_findings_total": gone_total, "dismissed_findings": gone,
        "others_findings": others,
        "predictions_due": marks,
        "budget": {"max_sources_per_run": lim.max_sources_per_run, "max_outputs_per_run": lim.max_outputs_per_run,
                   "sources_left": left["sources"], "outputs_left": left["outputs"]},
        "how": (MANY if many else "") + ("Read the sessions due only with brain_read (each read is recorded, and only what everyone in a "
                "session agreed to is served). Write findings with brain_emit, citing the sources read, with a "
                "`key` naming what it is so a repeat folds into the open finding. Before you emit, check the open "
                "findings: when one is the same problem, emit with its key (or `same_as` its id) so it folds (more "
                "evidence, seen + 1); mint a new key only for a problem none of them is, and never two findings for "
                "one problem in a run. When one of `others_findings`, what another learner found about the same subject, "
                "is the same problem, emit with `same_as` its id: it is counted there and not filed twice. When a finding "
                "also concerns something besides this run's subject, say so in `body.facts`, {predicate: about, object}: "
                "agent:<slug>, or an `object` from the session's `may_name` (projects it belongs to, a specialty's "
                "skills it loaded). Name a skill only when its method is what went wrong or well, not because it was "
                "loaded. What a finding is ABOUT and what has to CHANGE are two things: when the fix is not this run's "
                "subject's own to make (a fault in a tool it uses, a method it follows, another project), ask brain_places "
                "what it may belong in and put the one you are sure of in `fix_in`; leave it out when none fits or you cannot "
                "tell. When the subject's people have a choice of their own in it, that choice is a finding of its own, "
                "with their question and no `fix_in`. Do not raise a dismissed finding again unless something changed (a repeat "
                "of its key folds into it and stays dismissed). A finding's `why` is what the people it is for said of "
                "it, quoted: apply it to findings like it, not only to that one. What is given here of a finding "
                "(id, key, title, why) is all a run is given: `get_output`, `list_outputs` and `restate_output` are not "
                "for a run, by design, so do not report that as a problem. When what you read shows an open finding is "
                "wrong, emit the corrected finding with `same_as` its id: its words become yours. Every piece of evidence is {source, index, quote}: a "
                "verbatim quote of a message you read, or the emit is refused. A finding carries a `judgment`: how "
                "sure you are and on what basis, the stakes, the route (act, digest, hold or owner) and a prediction "
                "a later run can mark. Pass each page's next_after back as `after` "
                "(that is what counts it as read). If something stops your own reading (an answer that did not reach "
                "you, a read refused, a rail in the way), say so with brain_report, never a finding. Stop at the "
                "budget. Anything else this turn makes in canopy is recorded "
                "against the sessions it read, so a removal can reach it."),
    }


#: What a run that asks several learners' questions is told before the rest.
MANY = ("This run asks several learners' questions in one reading, listed in `lanes`: everyone in every session it is "
        "served agreed to all of them. Every brain_emit names its `lane`: whose finding it is, which decides its kinds, "
        "who reads it and which open findings it may fold into (each listed one names its `lane`). Where the "
        "rest of this says `this run's subject`, read: the lane's. Each session's `touched` names what it worked with. ")


#: The most findings of one lane looked through for those the run may be told of.
LOOKED_THROUGH = 1000


def _of_each(each, many: bool, ask, most: int) -> tuple[int, list[dict]]:
    """What `ask` answers for the run, at most `most`. For a run with lanes: for each lane, each row naming it, and only
    of findings it may be told of (`alike.tellable`), counted after the rest are left out."""
    if not many:
        return ask(each[0], workspace=each[0].scope or None, limit=most)
    total, rows = 0, []
    for lane in each:
        _, got = ask(lane, workspace=lane.scope or None, limit=LOOKED_THROUGH)
        may = alike.tellable(lane, [r["id"] for r in got])
        got = [{**r, "lane": lanes.name(lane)} for r in got if r["id"] in may]
        total, rows = total + len(got), rows + got[:most]
    return total, rows


def _others(lane, *, workspace, limit) -> tuple[int, list[dict]]:
    got = alike.for_run(lane, workspace=workspace)
    return len(got), got


def _predictions(lane, *, workspace, limit) -> tuple[int, list[dict]]:
    got = judgment.due_for(lane, limit=limit)
    return len(got), got


def _lanes(each) -> list[dict]:
    projects = {str(p.pk): p.name for p in AgentProject.objects.filter(
        pk__in=[x.subject for x in each if x.subject_type == "project"])}
    return [{"lane": lanes.name(x), "learner": x.capability.slug, "purpose": x.purpose, "subject_type": x.subject_type,
             "subject": x.subject, "name": projects.get(x.subject, x.subject) if x.subject_type == "project" else x.subject,
             "output_kinds": list(x.capability.output_kinds or [])} for x in each]


def _group(run: BrainRun, target) -> dict:
    """The learning group a run reads: its own words, and the projects it reads now."""
    g = target.group
    return {"handle": g.handle, "name": g.name, "about": g.about, "projects": [p.handle for p in projects_read(run)]}


def of_turn(turn) -> dict | None:
    """The `brain_run` block for a turn in a run's conversation, or None."""
    conversation = access.turn_conversation(turn)
    if not access.is_brain_conversation(conversation):
        return None
    run_id = (conversation.metadata or {}).get(BRAIN_RUN_KEY)
    run = (BrainRun.objects.select_related("capability", "target", "target__project", "target__group", "target__agent").filter(pk=run_id).first()
           if str(run_id or "").isdecimal() else None)
    return document(run) if run is not None else None


def prompt_lines(run: BrainRun, *, accountable=None, doc: dict | None = None) -> list[str]:
    """The same context, in words, for the run's first prompt; `doc` is its `document` when it is made already."""
    b = doc if doc is not None else document(run, accountable=accountable)
    t = b["target"]
    group = t["group"] if t else None
    where = (f"the project {t['project']} in {t['workspace']}" if t and t["kind"] == "project"
             else f"the learning group {group['handle']} in {t['workspace']}" if group
             else (f"the agent {t['agent']}'s sessions in {t['workspace']} and below: learn how that agent works, and "
                   "name it in each finding's fix_belongs") if t and t["kind"] == "agent"
             else f"one person's own sessions in {t['workspace']} and below" if t and t["kind"] == "person"
             else f"the workspace {t['workspace']} and the workspaces below it" if t else f"scope {run.scope or 'all'}")
    who = b["accountable"]["email"] if b["accountable"] else "nobody named"
    return [f"Learner: {b['learner']} ({b['purpose_class']}, purpose {b['purpose']}); it emits "
            + (f"{', '.join(b['output_kinds']) or 'nothing'}." if not b["lanes"] else "in the lanes below. Mode: "
               f"{b['mode']}."),
            *(f"- lane `{x['lane']}`: {x['learner']} for {x['subject_type']} {x['name']}; it takes "
              f"{', '.join(x['output_kinds'])}" for x in b["lanes"]),
            f"Target: {where}." + (f" It reads the sessions of {', '.join(group['projects'])} together. Emit only what spans "
                                   "two or more of these projects; each project's own run covers the rest."
                                   + (f" What its people want looked for: {group['about']}" if group["about"] else "")
                                   if group else "") + (f" Its schedule is #{t['schedule_id']}." if t else ""),
            f"Accountable: {who}.",
            f"Sessions due: {b['sessions_due']}"
            + (f", active in the last {b['lookback_days']} days" if b["lookback_days"] else "")
            + (", most worth reading first (brain_read serves them in this order; pass `source` to read any due one):"
               if b["triage"] else ", most recent first."),
            *_triage_lines(b),
            *_finding_lines(b),
            f"Budget: at most {b['budget']['max_sources_per_run']} sessions read and "
            f"{b['budget']['max_outputs_per_run']} outputs written this run.",
            b["how"]]


def _triage_lines(b: dict) -> list[str]:
    """One line per triaged session: its id, score and why (counts only, never its words)."""
    return [f"- source {v['source']} (score {v['score']}): {v['reason']}" for v in b["triage"]]


def _finding_lines(b: dict) -> list[str]:
    return [*_open_lines(b), *_others_lines(b), *_dismissed_lines(b), *_prediction_lines(b)]


def _prediction_lines(b: dict) -> list[str]:
    due = b.get("predictions_due") or []
    if not due:
        return []
    return ["Predictions to mark now (brain_mark_prediction: did it hold, and what showed it). Check each where it can be "
            "checked, the code or what these sessions show; leave one you cannot check. For one that did not hold, name in "
            "`sources` where you saw it, so what happened before the fix is not counted against it:",
            *(f"- #{p['id']} ({p['status']}, due {p['check_by']}): {p['claim']}" for p in due)]


def _open_lines(b: dict) -> list[str]:
    known = b["open_findings"]
    if not known:
        return ["Open findings already held for this subject: none."]
    more = b["open_findings_total"] - len(known)
    head = (f"Open findings already held for this subject ({b['open_findings_total']}, most recently seen first"
            + (f"; the {more} oldest are not listed" if more > 0 else "") + "); reuse a key when it is the same problem:")
    return [head, *(f"- #{f['id']} key `{f['key'] or '(none)'}`: {f['title']} (seen {f['seen']}, last "
                     f"{f['last_seen_at'][:10]}{_in(f)}){_asks(f)}{_said(f)}" for f in known)]


def _in(f: dict) -> str:
    return f", lane {f['lane']}" if f.get("lane") else ""


def _asks(f: dict) -> str:
    """The question it puts to people, quoted as data."""
    asks = f.get("asks") or ""
    if not asks:
        return ""
    old = ", which is OUT OF DATE (older than its words) and asked of nobody" if f.get("question_out_of_date") else ""
    return (f" It asks people {json.dumps(asks[:WHY_SHOWN], ensure_ascii=False)}{old}: send its `judgment` with a repeat, "
            "the question as it stands now.")


def _others_lines(b: dict) -> list[str]:
    others = b.get("others_findings") or []
    if not others:
        return []
    return ["Open findings of other learners about the same subject; name one with `same_as` when it is the same problem:",
            *(f"- #{f['id']} ({f['learner']}, {f['kind']}{_in(f)}): {f['title']}" for f in others)]


def _said(f: dict) -> str:
    """What people said of a finding, quoted as data; a long one is cut, and says so."""
    why = f.get("why") or ""
    said = why if len(why) <= WHY_SHOWN else f"{why[:WHY_SHOWN]}… (cut; whole in `brain_run`, from who_is_asking)"
    return f" People said: {json.dumps(said, ensure_ascii=False)}" if why else ""


def _dismissed_lines(b: dict) -> list[str]:
    gone = b.get("dismissed_findings") or []
    if not gone:
        return []
    more = b["dismissed_findings_total"] - len(gone)
    head = (f"Dismissed lately ({b['dismissed_findings_total']}, most recently dismissed first"
            + (f"; the {more} oldest are not listed" if more > 0 else "")
            + "), dismissed — don't re-raise unless something changed:")
    return [head, *(f"- #{f['id']} key `{f['key']}`: {f['title']} (dismissed {f['dismissed_at'][:10]}{_in(f)}){_said(f)}" for f in gone)]
