"""Which sessions are open, and which turns drive a session.

`active` is the one rule for "open sessions": `status="active"` minus `unseen_q`,
which is derived on every read from the binding's sightings and, on a box that
posts no wholesale session report (the cloud runner), from the turns that drive
the session. `driving_turns` / `driving_turns_of` define "the turns that drive a
session" once, for this module, the mode badge (`transcript_read.with_driving_turn`),
the session resolver (`session_state`), placement and the session info page.
`ran_on_its_own` is the one rule for "nobody is waiting on this session".

A migration may import the window constants (data) but must not reuse the
predicates (logic): they read fields a historical model does not have.
"""
from __future__ import annotations

import datetime as dt

from django.apps import apps
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    DateTimeField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import HasKey
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact
from django.utils import timezone

from . import lifecycle

#: How long a DONE turn's transcript rows (the person's line, the agent's reply) may take
#: to land: the runner ships them apart from the finish, and they can trail it by a report
#: or two. Until then a missing row says nothing about whether the message was picked up.
DONE_LANDING_GRACE = dt.timedelta(minutes=2)

# How long a session survives with no sighting from a runner that posts wholesale
# session reports before it drops out of `state=active`. Such a runner re-reports
# its whole open-task set every `session_report_seconds` (10s) and skips the report
# when it could not read emdash, so "seen within the window" is a direct observation
# of what is open on that box. Three minutes is ~18 report cadences: a runner
# restart never retires anything, and a box that went away stops being offered
# promptly. Derived on every read, so a returning runner un-retires its sessions.
SESSION_LIVE_WINDOW = dt.timedelta(minutes=3)

# A box that posts no wholesale reports (the cloud runner) runs each turn as one
# process that exits when the turn ends, so a finished turn says nothing about
# whether the session is done. A session it holds stays open until it is closed or
# archived or its runner is retired, with three exceptions that retire it once
# nothing on it is in flight and no dialog is up:
#   * it ran on its own (`ran_on_its_own`): nobody is waiting on it — unless a person
#     has written in it within CLOUD_CHAT_IDLE (`person_turn_q`): its first turn says
#     how it started, not who is in it now;
#   * it is a person's conversation (a web chat, a Slack thread, mail a member
#     sent: `person_mail_q`, or an agent's work for a person: `for_a_person_q`)
#     started in auto mode, and no turn on it was created or
#     finished within CLOUD_CHAT_IDLE.
# A manual-mode session waits for a person and keeps the open-until-closed rule.
CLOUD_CHAT_IDLE = dt.timedelta(hours=24)

# How long a transferred session stays listed while its new box has not reported it
# yet. The transfer clears the source's identity off the binding and the transfer
# turn is enqueued only once the source packs its work (`handoff.CAPTURE_WAIT`), so
# the last sighting is the source's. Bounded, so a transfer the target never picks
# up still retires like any other quiet session.
TRANSFER_WINDOW = dt.timedelta(minutes=30)


def transferring_q(now=None) -> Q:
    """Moved onto another box recently, and not yet seen there."""
    since = (now or timezone.now()) - TRANSFER_WINDOW
    return (
        Q(runner_binding__transferred_at__isnull=False)
        & Q(runner_binding__transferred_at__gte=since)
        & (
            Q(runner_binding__live_seen_at__isnull=True)
            | Q(runner_binding__live_seen_at__lt=F("runner_binding__transferred_at"))
        )
    )


def is_transferring(binding, now=None) -> bool:
    """`transferring_q` for one binding — the list's "Transferring…" flag."""
    if binding is None or binding.transferred_at is None:
        return False
    if binding.transferred_at < (now or timezone.now()) - TRANSFER_WINDOW:
        return False
    return binding.live_seen_at is None or binding.live_seen_at < binding.transferred_at


def driving_q(session_pk, agent_id, session_key) -> Q:
    """The turns that drive one session: a chat send names the session
    (`chat_session`), a turn the runner opened a session for names it too
    (`Turn.canopy_session`, written by record-session), and an agent turn carries
    the binding's key (`Turn.session_key`). Takes values or `OuterRef`s, so the
    queryset form and the one-session form are the same predicate."""
    q = Q(chat_session=session_pk) | Q(canopy_session=session_pk)
    if agent_id is not None and session_key != "":
        q |= Q(agent=agent_id, session_key=session_key) & ~Q(session_key="")
    return q


def driving_turns():
    """The turns that drive each session, for use under a Session queryset
    (`driving_q` against the outer row)."""
    Turn = apps.get_model("harness", "Turn")
    return Turn.objects.filter(
        driving_q(OuterRef("pk"), OuterRef("agent"), OuterRef("runner_binding__session_key")))


def driving_turns_of(session):
    """`driving_turns` for one session in hand."""
    Turn = apps.get_model("harness", "Turn")
    binding = getattr(session, "runner_binding", None)
    key = binding.session_key if binding is not None else ""
    return Turn.objects.filter(driving_q(session.pk, session.agent_id, key))


def person_turn_q() -> Q:
    """For a Turn queryset: a turn a PERSON asked for themselves — a chat message, mail a
    member sent, an API call on their own login. Not a schedule's, not an agent's own (or
    its login's: a join, not `started_by_agent_q`'s subquery, so `state=active` pays no
    extra subquery for it), not a contact's, and not a report-back a child relayed into
    the conversation (that is the child talking, not the person)."""
    Turn = apps.get_model("harness", "Turn")
    return (Q(initiator_kind="user") & Q(initiator_user__agent_identity__isnull=True)
            & ~Q(origin=Turn.ORIGIN_CANOPY_SCHEDULER) & ~Q(initiator_via__startswith="report_back")
            # `harness.initiator.WRITTEN_BY`: not theirs, except their own work canopy moves or carries on after a cut
            # (`carry_on.as_run`, `handoff`), which they still wait for. News of an approval stays canopy's then too.
            & (~Q(origin_ref__has_key="written_by")
               | Q(origin_ref__has_any_keys=["continues_turn", "transfer_from"], origin_ref__written_by={"name": "Canopy"})
               & ~Q(initiator_via="act_as_approved")))


def ran_on_its_own(*, mode: str | None, origin: str | None, slack_thread: bool,
                   started_by_agent: bool) -> bool:
    """Nobody is waiting on this session: its first claimed turn ran in `auto` mode,
    and it is not a person's conversation (a web chat or a Slack thread) — or an
    agent started it, whatever channel it came in on. `ran_on_its_own_q` is the
    same rule in SQL. Provenance, not a status: the cloud runner's sessions retire on it
    (`unseen_q`) and housekeeping settles on it, but whose move a session is
    (`feed.attention`) never reads it."""
    Turn = apps.get_model("harness", "Turn")
    if mode != "auto":
        return False
    conversation = origin == Turn.ORIGIN_CANOPY_WEB_CHAT or slack_thread
    return not conversation or started_by_agent


def started_by_agent_q() -> Q:
    """For a Turn queryset: its initiator is an agent, or an agent's own login (an
    agent calling the API as itself records `kind="user"`)."""
    Agent = apps.get_model("agents", "Agent")
    return Q(initiator_kind="agent") | Q(Exists(Agent.objects.filter(user=OuterRef("initiator_user"))))


def turn_started_by_agent(turn) -> bool:
    """`started_by_agent_q` for one turn in hand."""
    Agent = apps.get_model("agents", "Agent")
    if turn.initiator_kind == "agent":
        return True
    return bool(turn.initiator_user_id) and Agent.objects.filter(user_id=turn.initiator_user_id).exists()


def first_driving_turn():
    """The first claimed turn that drove each session (claimed: an unclaimed turn
    has no mode yet), annotated `_by_agent` — what the session's mode, origin and
    `ran_on_its_own` read."""
    return (driving_turns().exclude(turn_mode="").order_by("created_at")
            .annotate(_by_agent=ExpressionWrapper(started_by_agent_q(), output_field=BooleanField())))


def ran_on_its_own_q() -> Q:
    """`ran_on_its_own` under a Session queryset."""
    Turn = apps.get_model("harness", "Turn")
    first = first_driving_turn()
    mode = Coalesce(Subquery(first.values("turn_mode")[:1]), Value(""))
    origin = Coalesce(Subquery(first.values("origin")[:1]), Value(""))
    by_agent = Coalesce(Subquery(first.values("_by_agent")[:1]), Value(False))
    conversation = Q(Exact(origin, Turn.ORIGIN_CANOPY_WEB_CHAT)) | Q(metadata__has_key="slack_thread")
    return Q(Exact(mode, "auto")) & (~conversation | Q(Exact(by_agent, True)))


def unattended_q(person_mail: Q | None = None, for_a_person: Q | None = None) -> Q:
    """Under a Session queryset: nobody was attending it when it ran — it ran on its own
    (`ran_on_its_own_q`), and it is neither mail a member sent (`person_mail_q`) nor an
    agent's work for a person (`for_a_person_q`). The leg the cloud runner's sessions retire
    on (`_predicates`), and what the turn-end settle archives or hands off
    (`housekeeping.settle`). The two Q's may be passed in when the caller already built them."""
    person_mail = person_mail if person_mail is not None else person_mail_q()
    for_a_person = for_a_person if for_a_person is not None else for_a_person_q()
    return ran_on_its_own_q() & ~person_mail & ~for_a_person


def person_mail_q() -> Q:
    """Under a Session queryset: its first claimed turn is mail from a canopy member
    (`initiator_kind="user"`, proven by the message's DMARC alignment). Not a trigger's
    turn (canopy itself), not an agent's mail. Not a contact's either: an outside
    sender has no session list to find it in, and every sender gets a contact row, so
    that kind says nothing about whether anyone here is following the thread.

    Deliberately NOT part of `ran_on_its_own`, which also decides what the feed and
    pushes hold back: such a session is listed like a conversation (`_predicates`),
    but the reply already reaches the person by mail, so it earns no "done" push."""
    Turn = apps.get_model("harness", "Turn")
    first = first_driving_turn()
    origin = Coalesce(Subquery(first.values("origin")[:1]), Value(""))
    kind = Coalesce(Subquery(first.values("initiator_kind")[:1]), Value(""))
    by_agent = Coalesce(Subquery(first.values("_by_agent")[:1]), Value(False))
    return Q(Exact(origin, Turn.ORIGIN_EMAIL)) & Q(Exact(kind, "user")) & ~Q(Exact(by_agent, True))


def worked_in_since_decided_q() -> Q:
    """Under a Session queryset: no sweep ever closed it, or a turn was created in it since one did. A session
    somebody reopened by hand is theirs to read until then, so no sweep closes it again."""
    since = driving_turns().filter(created_at__gt=OuterRef("reaped_at"))
    return Q(reaped_at__isnull=True) | Q(Exists(since))


def answered_mail_q() -> Q:
    """Under a Session queryset: mail a member sent (`person_mail_q`), worked in auto mode, whose
    agent said it finished, and which no person has written in here. Their answer is in their
    inbox, so nothing is left for them in the session (`housekeeping.settle` closes it). Not in
    manual mode, where the reply is a draft waiting for a yes, and not once somebody chats in it:
    then it is a conversation, and idles out like one."""
    Turn = apps.get_model("harness", "Turn")
    mode = Coalesce(Subquery(first_driving_turn().values("turn_mode")[:1]), Value(""))
    wrote_here = driving_turns().filter(person_turn_q()).exclude(origin=Turn.ORIGIN_EMAIL)
    return Q(handback="finished") & Q(Exact(mode, "auto")) & person_mail_q() & ~Q(Exists(wrote_here))


def stale_cutoff(now=None):
    """The live_seen_at floor for `state=active`. A binding last seen before this is
    treated as archived — derived, never written, so it un-archives itself the moment
    the task is reported again."""
    return (now or timezone.now()) - SESSION_LIVE_WINDOW


def unseen_q() -> Q:
    """Sessions no runner is currently reporting — the derived half of `state=active`.

    Where a chat was STARTED says nothing about whether it is still open. Once a web
    chat has been sent, a runner holds an emdash session for it and re-reports it every
    ~10s exactly like a runner-discovered one, so absence from that report is the same
    direct observation for both. Scoping the rule to `origin="runner"` would list
    week-old phone chats as live whose emdash tasks had been deleted days earlier —
    indistinguishable, in the list, from a chat you could continue.

    But staleness needs an OBSERVER, and that is what origin was standing in for badly.
    Two things have to be true before absence means anything: a runner holds this
    session, and that runner is one that posts wholesale reports. An unbound web chat
    fails the first (no runner yet) and is retired only by an explicit archive. A
    cloud-held chat fails the second, so it has its own observation: whether a turn
    on it is in flight.

    Being wrong in the archiving direction is cheap and self-healing — the rule is
    derived on every read, so one report brings a session back — but it is not free:
    the failure is a live chat vanishing from the list, so the gates above are real.
    """
    p = _predicates()
    # `p.cloud_retired` once, not once per leg: it carries most of this query's
    # subqueries, and the list runs it on every read. Only a held session can be
    # `unobserved`, so every origin reaches that rule and it needs no origin of its own.
    return (p.runner_quiet | p.web_quiet | p.cloud_retired) & ~p.transferring


def cloud_held_q() -> Q:
    """Held by a box that posts no wholesale session report (the cloud runner), so whether
    the session is open is not observed: it stays open until closed, archived or retired
    by `_predicates`' cloud rules (`unobserved` there)."""
    return Q(runner_binding__runner__kind="cloud") & Q(
        runner_binding__runner__sessions_reported_at__isnull=True
    )


class _Predicates:
    """The named checks `unseen_q` is built from, so `open_reason` can say which
    one holds a session open without restating any of them."""


def for_a_person_q() -> Q:
    """Under a Session queryset: its first claimed turn was started by an agent working
    for a person (`origin_ref.on_behalf_of`, which only the server stamps: the turn
    login's verified asker, `turn_asker`). That person asked for it and is waiting on
    its answer, so it is listed like their conversation (`_predicates`). Like
    `person_mail_q`, deliberately NOT part of `ran_on_its_own`: the feed and pushes
    still treat an agent's dispatch as work that ran on its own."""
    first = first_driving_turn().annotate(
        _for_a_person=ExpressionWrapper(Q(origin_ref__on_behalf_of__user_id__isnull=False),
                                        output_field=BooleanField()))
    return Q(Exact(Coalesce(Subquery(first.values("_for_a_person")[:1]), Value(False)), True))


def cloud_finished_by_first_turn(idle_cutoff) -> Q:
    """Under a Session queryset: the part of `cloud_finished` its first claimed turn decides —
    it ran on its own (`unattended_q`), or it is an auto-mode conversation no driving turn was
    created or finished in since `idle_cutoff`. The SAME rule `_predicates` spells out leg by leg
    for `open_reason`, asked as ONE correlated subquery: each leg there is its own subquery of the
    first turn (nine of them), which the database runs once per row for every cloud-held session
    of every list read, and which the ORM builds and compiles again on every read. Here the first
    turn is found once and every leg is a column of that row (`tests/test_unseen_q_first_turn.py`
    pins the two spellings to the same answer)."""
    Turn = apps.get_model("harness", "Turn")
    by_agent = started_by_agent_q()
    web_chat = Q(origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    slack_thread = Q(HasKey(OuterRef("metadata"), "slack_thread"))
    person_mail = Q(origin=Turn.ORIGIN_EMAIL, initiator_kind="user") & ~by_agent
    for_a_person = Q(origin_ref__on_behalf_of__user_id__isnull=False)
    own = ~(web_chat | slack_thread) | by_agent
    ran_on_its_own = own & ~person_mail & ~for_a_person
    conversation = web_chat | slack_thread | person_mail | for_a_person
    driven = driving_q(OuterRef(OuterRef("pk")), OuterRef(OuterRef("agent")),
                        OuterRef(OuterRef("runner_binding__session_key")))
    recent = Turn.objects.filter(driven, Q(created_at__gte=idle_cutoff) | Q(finished_at__gte=idle_cutoff))
    # It started on its own, but a person has written in it since: theirs now, so it is
    # retired like their conversation (`person_turn_q` within CLOUD_CHAT_IDLE).
    person_since = Turn.objects.filter(driven, person_turn_q(), created_at__gte=idle_cutoff)
    finished = Case(
        When(~Q(turn_mode="auto"), then=Value(False)),
        When(ran_on_its_own, then=~Exists(person_since)),
        When(conversation, then=~Exists(recent)),
        default=Value(False), output_field=BooleanField())
    first = driving_turns().exclude(turn_mode="").order_by("created_at").annotate(_finished=finished)
    return Q(Exact(Coalesce(Subquery(first.values("_finished")[:1]), Value(False)), True))


def _predicates(*, legs: bool = False) -> _Predicates:
    """The checks `unseen_q` is built from. `legs`: also each first-turn leg on its own
    (`first_mode`, `first_origin`, `person_mail`, `for_a_person`, `cloud_finished_by_legs`),
    which `open_reason` names one by one and `unseen_q` does not need: it asks the first turn
    once (`cloud_finished_by_first_turn`)."""
    p = _Predicates()
    # Its binding stopped being reported. `live_seen_at__isnull=True` also covers
    # having no binding at all (the LEFT JOIN yields NULL), which is why the web leg
    # below requires one explicitly.
    quiet = Q(runner_binding__live_seen_at__lt=stale_cutoff()) | Q(
        runner_binding__live_seen_at__isnull=True
    )

    # A runner-discovered session could only have come from a report, so absence —
    # of a sighting or of a binding entirely — is staleness with no further
    # qualification.
    #
    # Except on the cloud runner, which records a session per turn and never reports
    # it again: there the rule is `cloud_done` (the note above CLOUD_CHAT_IDLE). Gated
    # on the runner's KIND, not on its never having reported: a laptop that never
    # stamped `sessions_reported_at` is retired by the quiet rule. A session with no
    # binding, or whose binding lost its runner, keeps the rule above.
    unobserved = cloud_held_q()
    Runner = apps.get_model("harness", "Runner")
    cloud_gone = Q(runner_binding__runner__status=Runner.RETIRED)
    # A cloud-held session that ran on its own is done once nothing on it is in
    # flight. Its mode is the FIRST claimed turn's — the same turn `with_driving_turn`
    # badges — and a later turn still queued or running keeps it open, as does a
    # dialog that is up.
    Turn = apps.get_model("harness", "Turn")
    # Idle: no driving turn created or finished within CLOUD_CHAT_IDLE. Turn times,
    # not the binding's: a cloud binding's `live_seen_at` is stamped per turn and
    # its `last_interacted_at` is never reported.
    idle_cutoff = timezone.now() - CLOUD_CHAT_IDLE
    in_flight = Exists(driving_turns().filter(status__in=Turn.NON_TERMINAL))
    no_dialog = Q(runner_binding__pending_question__isnull=True) | Q(
        runner_binding__pending_question={}
    )
    slack_thread = Q(metadata__has_key="slack_thread")
    # It told its parent it is blocked: open until it reports the decision or the end of the work, which
    # clear the stamp (`blocked.py`). The column alone, so an open list pays no subquery for it.
    p.blocked = Q(blocked_at__isnull=False)
    cloud_finished = cloud_finished_by_first_turn(idle_cutoff) & ~Q(in_flight) & no_dialog & ~p.blocked
    # A person has written in it within CLOUD_CHAT_IDLE (what keeps a run that started on
    # its own open, inside `cloud_finished_by_first_turn`; `open_reason` names it).
    p.person_joined = Q(Exists(driving_turns().filter(person_turn_q(), created_at__gte=idle_cutoff)))
    cloud_done = cloud_gone | cloud_finished

    if legs:
        driving = first_driving_turn()

        # Coalesced: a session with no claimed turn yet must compare FALSE, not NULL —
        # `state=active` EXCLUDES this predicate, and NOT(NULL) would drop the row.
        def first(field):
            return Coalesce(Subquery(driving.values(field)[:1]), Value(""))

        auto = Q(Exact(first("turn_mode"), "auto"))
        # A conversation: a person's web chat, a session bound to a Slack thread, the
        # work session of mail a member sent, or an agent's work for a person.
        person_mail = person_mail_q()
        for_a_person = for_a_person_q()
        conversation = (Q(Exact(first("origin"), Turn.ORIGIN_CANOPY_WEB_CHAT)) | slack_thread
                        | person_mail | for_a_person)
        ran_on_its_own = unattended_q(person_mail, for_a_person)
        recent = driving_turns().filter(Q(created_at__gte=idle_cutoff) | Q(finished_at__gte=idle_cutoff))
        chat_idle = auto & conversation & ~Q(Exists(recent))
        p.first_mode, p.first_origin = first("turn_mode"), first("origin")
        p.person_mail, p.for_a_person = person_mail, for_a_person
        p.cloud_finished_by_legs = (ran_on_its_own & ~p.person_joined) | chat_idle

    runner_quiet = Q(origin="runner") & ~unobserved & quiet
    cloud_retired = unobserved & cloud_done

    # A web chat once a runner holds it: going quiet means the same thing as for a
    # runner-discovered session, but only on a box that posts wholesale reports
    # (`sessions_reported_at` set — see Runner for why it is `isnull` rather than a
    # freshness window). On the cloud runner `live_seen_at` is a per-turn stamp and
    # its age is not evidence, so the cloud rule (`cloud_done`) applies instead.
    web_quiet = (
        ~Q(origin="runner")
        & Q(runner_binding__isnull=False)
        & Q(runner_binding__runner__sessions_reported_at__isnull=False)
        & quiet
    )

    # A session mid-transfer is unseen by design (see TRANSFER_WINDOW), not gone.
    p.quiet, p.unobserved, p.cloud_gone = quiet, unobserved, cloud_gone
    p.slack_thread = slack_thread
    p.in_flight, p.no_dialog = in_flight, no_dialog
    p.runner_quiet, p.web_quiet, p.cloud_retired = runner_quiet, web_quiet, cloud_retired
    p.transferring = transferring_q()
    return p


# Why an open session is open: one fixed label per leg of `unseen_q` that can keep
# a session out of it, checked in this order, first match wins. Each is a condition
# on stored rows (no inference), so the same data always gives the same reason.
OPEN_REASONS = (
    "transferring",       # moved to another box within TRANSFER_WINDOW, not seen there yet
    "reported_recently",  # a reporting runner named it within SESSION_LIVE_WINDOW
    "turn_running",       # cloud: a turn that drives it is queued, claimed or running
    "dialog_up",          # cloud: a question is waiting for an answer
    "blocked",            # cloud: it told its parent it is blocked, and has not reported since (`blocked.py`)
    "manual_turn",        # cloud: its first claimed turn ran in manual mode
    "person_started",     # cloud: a person's chat, Slack thread, member's mail or work for a person; a turn
                          # within CLOUD_CHAT_IDLE
    "person_joined",      # cloud: it started on its own, a person has written in it since, and a turn
                          # on it is within CLOUD_CHAT_IDLE
    "no_turn_found",      # cloud: no claimed turn drives it, so nothing can finish it
    "unbound",            # a web chat no runner has picked up yet
    "unobservable",       # held by a box that has never sent a session report
)
#: An open session no reason above matches: the rule and this explanation disagree.
UNCLASSIFIED = "unclassified"


def open_reason():
    """An expression for `.annotate()` on an `active()` queryset: which of
    OPEN_REASONS holds each session open. Built from `_predicates()`, the same
    checks `unseen_q` excludes on, so the two cannot drift; UNCLASSIFIED means they
    have (`tests/test_open_session_reasons.py` pins that it never happens)."""
    Turn = apps.get_model("harness", "Turn")
    p = _predicates(legs=True)
    runner = Q(origin="runner")
    reporting = (runner & ~p.unobserved) | (
        ~runner & Q(runner_binding__runner__sessions_reported_at__isnull=False)
    )
    cloud = p.unobserved & ~p.cloud_gone
    bound = Q(runner_binding__isnull=False)
    whens = [
        When(p.transferring, then=Value("transferring")),
        When(reporting & bound & ~p.quiet, then=Value("reported_recently")),
        When(cloud & Q(p.in_flight), then=Value("turn_running")),
        When(cloud & ~p.no_dialog, then=Value("dialog_up")),
        When(cloud & p.blocked, then=Value("blocked")),
        When(cloud & Q(Exact(p.first_mode, "manual")), then=Value("manual_turn")),
        When(cloud & (Q(Exact(p.first_origin, Turn.ORIGIN_CANOPY_WEB_CHAT)) | p.slack_thread
                      | p.person_mail | p.for_a_person),
             then=Value("person_started")),
        When(cloud & p.person_joined, then=Value("person_joined")),
        When(cloud & Q(Exact(p.first_mode, "")), then=Value("no_turn_found")),
        When(~runner & ~bound, then=Value("unbound")),
        When(~runner & bound & ~reporting & ~p.unobserved, then=Value("unobservable")),
    ]
    return Case(*whens, default=Value(UNCLASSIFIED), output_field=CharField())


def active(sessions, *, unseen: Q | None = None):
    """`state=active`: open, and still being observed — the ONE rule for "open
    sessions", read by the session list and the per-runner count alike. `unseen`: an
    `unseen_q()` already built for this request, for a list that asks it once per organisation."""
    return sessions.filter(status="active").exclude(unseen_q() if unseen is None else unseen)


def finished_q() -> Q:
    """Under a Session queryset: canopy has closed it, by hand, by its own housekeeping or because nothing holds it any
    more: whatever `active` leaves out. The one rule for "this session is over", for anything that works on a whole
    conversation. An agent's `finished` handback is not it: its person may still answer, and that is part of it."""
    return ~Q(status="active") | unseen_q()


def open_on_box(sessions, *, unseen: Q | None = None):
    """Sessions already narrowed to ONE runner that are open on it: `active`, plus, when the box
    has stopped reporting, those its last report still named. `active` drops them because nobody
    can continue them there, but they are what emptying that box has to move. One closed before
    the box went quiet had left its reports by then, so it is not among them."""
    last_named = Q(runner_binding__live_seen_at__gte=ExpressionWrapper(
        F("runner_binding__runner__sessions_reported_at") - SESSION_LIVE_WINDOW,
        output_field=DateTimeField()))
    unseen = unseen_q() if unseen is None else unseen
    return sessions.filter(status="active").filter(~unseen | last_named)


def archive_stale_sessions(session_model) -> int:
    """WRITE the derived rule down: archive every session `unseen_q` currently matches.
    Returns the number of rows changed.

    Not needed for the list to read correctly — `unseen_q` is applied on every read, so
    a stale session is already excluded without this. It exists as a repair/one-shot
    utility. Takes the model class rather than importing one, so a caller can hand it a
    historical model; note that only works while the predicate stays within fields that
    model has (see the module docstring — migration 0009 no longer uses this).
    """
    rows = session_model.objects.filter(status="active").filter(unseen_q())
    ids = list(rows.values_list("pk", flat=True))
    changed = session_model.objects.filter(pk__in=ids).update(status="archived")
    if session_model is apps.get_model("canopy_sessions", "Session"):   # a historical one writes no log
        lifecycle.record_many(lifecycle.ARCHIVED, ids, by="system", reason="not seen by any runner",
                              change={"field": "status", "before": "active", "after": "archived"})
    return changed
