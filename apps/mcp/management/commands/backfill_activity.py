"""Seed the analytics fact log from the history that still exists.

    manage.py backfill_activity [--days 365] [--only turns,sessions,settings,mcp,tasks,findings,initiative,signals,
                                                     reopened]

Idempotent: every fact carries the `ref` its live producer uses (a turn, session,
setting change, MCP call, task history row or finding id), and a (kind, ref) already
present is skipped — so a re-run, or a run after the live producers are deployed,
never double-counts. Each SOURCE below is one method; `--only` names the ones to run.

Board tasks done come from their history (`TaskEvent`, the status becoming done), and Brain
findings from the findings themselves: a finding's first decision is not kept apart from its
latest status, so a decided finding's fact is its status now, at `status_at`. `initiative` puts on
each decided and done finding fact recorded without one how the change was started (`brain.facts.
initiative_of`), from the status change its workspace logged, or `unknown` where that does not say. `signals` puts
on each done finding fact recorded without one the outcome signal its finding is checked by (`brain.facts.fix_meta`:
the one it states, else its `fix_belongs.agent`'s failed runs where that agent exists, `signal_derived`). `reopened`
writes a reopened fact for every logged status change of a finding from done back to open or accepted.
Tokens are not here: each box reports them from its own transcripts
(`harness.usage`). Facts recorded as a person
whose login turns out to be an agent's are reclassified.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.utils.dateparse import parse_datetime

from apps.agents import work
from apps.agents.models import Agent, AgentTask, TaskEvent
from apps.brain import facts, findings
from apps.brain.models import BrainOutput, BrainRun
from apps.canopy_sessions.models import Session
from apps.events import activity
from apps.events.models import Activity, Event, SettingChange
from apps.harness.models import Turn
from apps.mcp.models import MCPAuditLog

#: Every source, in the order a full run reads them.
SOURCES = ("turns", "sessions", "settings", "mcp", "tasks", "findings", "initiative", "signals", "reopened")
#: How far a logged status change may be from the fact it explains (both are written in the same request).
_SAME_CHANGE = dt.timedelta(minutes=2)


class Command(BaseCommand):
    help = ("Backfill Activity facts from existing turns, chats, setting changes, MCP calls, "
            "tasks done and Brain findings.")

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=365)
        parser.add_argument("--only", default="", help=f"comma-separated sources (default all): {', '.join(SOURCES)}")

    def handle(self, *args, days: int, only: str = "", **opts):
        chosen = [s.strip() for s in only.split(",") if s.strip()] or list(SOURCES)
        if unknown := sorted(set(chosen) - set(SOURCES)):
            raise CommandError(f"unknown source(s) {', '.join(unknown)}; choose from {', '.join(SOURCES)}")
        since = timezone.now() - dt.timedelta(days=days)
        self.have = set(Activity.objects.filter(at__gte=since - dt.timedelta(days=1)).values_list("kind", "ref"))
        self.written = {k: 0 for k in activity.KINDS}
        for source in SOURCES:
            if source in chosen:
                getattr(self, f"_{source}")(since)

        if {"turns", "sessions"} & set(chosen):
            self.stdout.write(f"facts reclassified as an agent or system: {activity.reclassify()}")
            self.stdout.write(f"facts given their repository: {self._fill_repositories(since)}")
        for kind, n in self.written.items():
            if n:
                self.stdout.write(f"{kind}: {n} written")

    def _once(self, kind: str, ref: str, fn) -> None:
        """Write the fact `fn` makes unless one of `kind` already names `ref`."""
        if (kind, ref) in self.have:
            return
        if fn() is not None:
            self.have.add((kind, ref))
            self.written[kind] += 1

    # ---- the sources ----------------------------------------------------------------------------------

    def _turns(self, since) -> None:
        turns = (Turn.objects.filter(created_at__gte=since)
                 .select_related("agent", "chat_session", "chat_session__agent", "initiator_user", "enqueued_by")
                 .order_by("created_at"))
        for t in turns.iterator(chunk_size=500):
            ref = str(t.pk)
            self._once(activity.TURN_ENQUEUED, ref, lambda: activity.for_turn(
                activity.TURN_ENQUEUED, t, at=t.created_at))
            if t.status in Turn.TERMINAL and t.finished_at:
                self._once(activity.TURN_FINISHED, ref, lambda: activity.for_turn(
                    activity.TURN_FINISHED, t, at=t.finished_at))
            # A person's send in a chat is a turn on that session with a person behind it.
            if t.chat_session_id and activity.turn_actor(t) is not None:
                self._once(activity.CHAT_MESSAGE, ref, lambda: activity.emit(
                    activity.CHAT_MESSAGE, workspace=t.chat_session.workspace_id,
                    actor=activity.turn_actor(t), agent=t.chat_session.agent, surface=t.origin,
                    ref=ref, at=t.created_at, project=activity.repo_of(session=t.chat_session)))

    def _sessions(self, since) -> None:
        for s in (Session.objects.filter(created_at__gte=since)
                  .select_related("agent", "created_by").iterator(chunk_size=500)):
            self._once(activity.CHAT_SESSION_CREATED, str(s.pk), lambda: activity.emit(
                activity.CHAT_SESSION_CREATED, workspace=s.workspace_id, actor=s.created_by,
                agent=s.agent, surface=s.origin, ref=str(s.pk), at=s.created_at,
                project=activity.repo_of(session=s)))

    def _settings(self, since) -> None:
        for c in (SettingChange.objects.filter(created_at__gte=since, workspace__isnull=False)
                  .select_related("actor").iterator(chunk_size=500)):
            ref = f"sc{c.pk}"
            self._once(activity.SETTING_CHANGED, ref, lambda: activity.emit(
                activity.SETTING_CHANGED, workspace=c.workspace_id, actor=c.actor, surface=c.via,
                ref=ref, meta={"operation": c.operation}, at=c.created_at))

    def _mcp(self, since) -> None:
        for m in (MCPAuditLog.objects.filter(created_at__gte=since).exclude(workspace_slug="")
                  .select_related("user").iterator(chunk_size=500)):
            ref = f"mcp{m.pk}"
            self._once(activity.MCP_CALL, ref, lambda: activity.emit(
                activity.MCP_CALL, workspace=m.workspace_slug, actor=m.user, surface="mcp",
                ref=ref, meta={"tool": m.tool, "ok": m.ok}, at=m.created_at))

    def _tasks(self, since) -> None:
        """`task.done` for every history row where a task's status became done (`work.done_fact`)."""
        rows = (TaskEvent.objects.filter(created_at__gte=since, kind=TaskEvent.FIELD, field="status",
                                         new=AgentTask.DONE, task__recurrence__isnull=True)
                .select_related("task", "task__agent", "by_user", "by_agent").order_by("created_at"))
        for e in rows.iterator(chunk_size=500):
            fact = work.done_fact(e.task, e)
            self._once(activity.TASK_DONE, fact["ref"], lambda: activity.emit(activity.TASK_DONE, **fact))

    def _findings(self, since) -> None:
        """Brain's record (`brain.facts`): every finding raised; one no longer open, decided (its status now, at
        `status_at`: a first decision is not kept apart from the latest); one done, done; each marked prediction; and
        every finished learning run with what it read."""
        rows = (BrainOutput.objects.filter(created_at__gte=since, kind=findings.FINDING)
                .select_related("capability", "status_by").order_by("created_at"))
        for out in rows.iterator(chunk_size=500):
            self._once(activity.BRAIN_FINDING_RAISED, f"brain-output:{out.pk}", lambda: facts.raised(out))
            decided = (findings.ACCEPTED, findings.DISMISSED, findings.DONE, findings.DUPLICATE)
            if out.status in decided and out.status_at:
                self._once(activity.BRAIN_FINDING_DECIDED, f"brain-output:{out.pk}:{out.status}",
                           lambda: facts.decided(out, by=out.status_by))
            if out.status == findings.DONE and out.status_at:
                self._once(activity.BRAIN_FINDING_DONE, f"brain-output:{out.pk}:done:{out.status_at:%Y%m%dT%H%M%S}",
                           lambda: facts.done(out, by=out.status_by))
            for marked in (out.judgment or {}).get("scored") or []:
                at = parse_datetime(str(marked.get("at") or ""))
                if at is not None:
                    ref = f"brain-output:{out.pk}:prediction:{at:%Y%m%dT%H%M%S}"
                    self._once(activity.BRAIN_PREDICTION_CHECKED, ref,
                               lambda: facts.prediction_checked(out, held=bool(marked.get("held")),
                                                                confidence=marked.get("confidence"), at=at))
        runs = (BrainRun.objects.filter(finished_at__gte=since, state__in=(BrainRun.DONE, BrainRun.FAILED))
                .select_related("capability", "target"))
        for run in runs.iterator(chunk_size=200):
            self._once(activity.BRAIN_RUN_FINISHED, f"brain-run:{run.pk}",
                       lambda: facts.run_finished(run, ok=run.state == BrainRun.DONE))

    def _initiative(self, since) -> None:
        """`initiative` on every decided and done finding fact without one. Each status change is logged in the
        finding's workspace naming who made it (`findings._record`: `by_id`, and for an agent its `agent` and `turn`),
        so: a change with an agent and its turn is `asked` or `unprompted` by that turn (`facts.initiative_of`); one
        with no agent, by someone whose login is no agent's, is `person`; anything else (no log line, an agent's login
        with no turn, a turn no longer kept) is `unknown`. Never a guess."""
        rows = list(Activity.objects.filter(kind__in=(activity.BRAIN_FINDING_DECIDED, activity.BRAIN_FINDING_DONE),
                                            at__gte=since).exclude(meta__has_key="initiative")
                    .values_list("pk", "kind", "ref", "at", "meta"))
        def output_of(ref: str) -> int | None:
            parts = ref.split(":")
            return int(parts[1]) if len(parts) > 1 and parts[1].isdecimal() else None

        outputs = {o for _, _, ref, _, _ in rows if (o := output_of(ref)) is not None}
        changes: dict[int, list] = defaultdict(list)
        for at, payload in (Event.objects.filter(source="brain.output", kind__in=("output.status", "output.merged"),
                                                 payload__output__in=sorted(outputs))
                            .values_list("first_seen_at", "payload")):
            if isinstance(payload, dict) and isinstance(payload.get("output"), int):
                changes[payload["output"]].append((at, payload))
        turn_ids = {str(p["turn"]) for got in changes.values() for _, p in got if p.get("agent") and p.get("turn")}
        turns = {str(t.pk): t for t in Turn.objects.filter(pk__in=sorted(turn_ids)).select_related("initiator_user")}
        by_ids = {p["by_id"] for got in changes.values() for _, p in got if isinstance(p.get("by_id"), int)}
        agent_logins = set(Agent.objects.filter(user_id__in=sorted(by_ids)).values_list("user_id", flat=True))
        tally: dict[str, int] = defaultdict(int)
        for pk, kind, ref, at, meta in rows:
            to = findings.DONE if kind == activity.BRAIN_FINDING_DONE else (meta or {}).get("to")
            near = [(abs(e_at - at), p) for e_at, p in changes.get(output_of(ref), ())
                    if p.get("to") == to and abs(e_at - at) <= _SAME_CHANGE]
            how = facts.UNKNOWN
            if near:
                change = min(near, key=lambda x: x[0])[1]
                if change.get("agent"):
                    turn = turns.get(str(change.get("turn") or ""))
                    how = facts.initiative_of(agent=True, turn=turn) if turn is not None else facts.UNKNOWN
                elif isinstance(change.get("by_id"), int) and change["by_id"] not in agent_logins:
                    how = facts.PERSON
            facts.with_initiative(pk, meta, how)
            tally[how] += 1
        for how, n in sorted(tally.items()):
            self.stdout.write(f"initiative {how}: {n} facts")

    def _signals(self, since) -> None:
        """The outcome signal on every done finding fact without one, where its finding has one (`facts.fix_meta`)."""
        rows = list(Activity.objects.filter(kind=activity.BRAIN_FINDING_DONE, at__gte=since)
                    .exclude(meta__has_key="signal").values_list("pk", "meta"))
        outs = {o.pk: o for o in BrainOutput.objects.filter(
            pk__in=sorted({m.get("output") for _, m in rows if isinstance(m.get("output"), int)}))}
        named = derived = 0
        for pk, meta in rows:
            out = outs.get(meta.get("output"))
            got = {k: v for k, v in facts.fix_meta(out).items() if k != "tests"} if out is not None else {}
            if got:
                Activity.objects.filter(pk=pk).update(meta={**meta, **got})
                named += 1
                derived += bool(got.get("signal_derived"))
        self.stdout.write(f"signals: {named} done facts given one ({derived} read from fix_belongs.agent)")

    def _reopened(self, since) -> None:
        """A reopened fact for each logged change of a finding from done back to open or accepted."""
        rows = (Event.objects.filter(source="brain.output", kind="output.status", first_seen_at__gte=since,
                                     payload__from=findings.DONE, payload__to__in=list(findings.FOLDS_INTO))
                .values_list("first_seen_at", "payload"))
        got = [(at, p) for at, p in rows if isinstance(p, dict) and isinstance(p.get("output"), int)]
        outs = {o.pk: o for o in BrainOutput.objects.filter(pk__in=sorted({p["output"] for _, p in got}))
                .select_related("capability")}
        people = {u.pk: u for u in get_user_model().objects.filter(
            pk__in=sorted({p["by_id"] for _, p in got if isinstance(p.get("by_id"), int)}))}
        for at, payload in got:
            out = outs.get(payload["output"])
            if out is None:
                continue
            ref = f"brain-output:{out.pk}:reopened:{at:%Y%m%dT%H%M%S%f}"
            self._once(activity.BRAIN_FINDING_REOPENED, ref, lambda: facts.reopened(
                out, by=people.get(payload.get("by_id")), at=at, to=payload["to"]))

    def _fill_repositories(self, since) -> int:
        """Name the repository on facts recorded before facts carried one: repo
        turns, and sessions no agent runs (`activity.repo_of`)."""
        n = 0
        for t in (Turn.objects.filter(created_at__gte=since, agent__isnull=True)
                  .select_related("chat_session").iterator(chunk_size=500)):
            repo = activity.repo_of(turn=t)
            if repo:
                n += Activity.objects.filter(ref=str(t.pk), project="").update(project=repo)
        for s in Session.objects.filter(agent__isnull=True).exclude(project="").iterator(chunk_size=500):
            n += (Activity.objects.filter(kind=activity.CHAT_SESSION_CREATED, ref=str(s.pk), project="")
                  .update(project=s.project))
        return n
