"""What a product's problems lead to, and the way in for everything that touches one: a report (`ingest`), a decision
(`decide`), the timer (`note_silence`, `drain`) and the end of an investigation (`resolved`). `problems` stores;
`problem_prompt` words it.

What makes work, once each:
  new       a problem canopy has not seen;
  returned  one marked fixed that happened again, unless it was fixed in code the reporting release does not run yet;
  jumped    an ignored one that happens far more often than its usual day;
  silence   the product, or a part of it, stopped reporting.
Everything else only counts.

SEEN ONCE. An error that happened a single time in work nobody is waiting on (`SEEN_ONCE`: a background worker or an
installed copy, never the website) starts no turn of its own. It is on canopy like any other, held by its agent. The
second time starts a turn, whatever the release. So does anything else of the product's that needs one, and it rides
along. Seen only once, it is in the agent's next turn on its waiting alerts (`apps/harness/alert_work.py`).

WHO. A problem that makes work gets a `FailureInvestigation` (one per problem, kept through every return) and that
investigation's alert, held by the product's agent: on canopy, and nobody is told. One turn is started for everything a
report brought. The agent ends each investigation as it ends any other: resolved (fixed) or handed to a person, which is
the one time a person hears of it.

THE BRAKES. A product's turns are at least `APART` apart and `MAX_PER_DAY` in a day, a product that stopped reporting
excepted from the second; what is over them is held and rides along in the next turn allowed (`drain`, on a timer, and
any later report). So one bad release is a few turns, however many problems it brings. A problem's agent gets
`auto_debug.MAX_DEBUG_TURNS` looks; if it comes back after that, or its turn ends with nothing said (`FORGOTTEN`), it
goes to a person.

Starting work can never lose a count: it happens after the report is stored, and swallows its own failures; `drain`
finds what it left.
"""
from __future__ import annotations

import datetime as dt
import logging

from canopy_sdk import errors as wire
from django.db import transaction
from django.db.models import Case, Q, Value, When
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import auto_debug
from apps.harness import initiator as who
from apps.harness.models import FailureInvestigation, Runner, Turn
from apps.harness.services import enqueue_turn
from apps.harness.session_ownership import own
from apps.workspaces import services as wsvc

from . import problem_prompt, problems
from .models import Product, ProductProblem

logger = logging.getLogger(__name__)

APART = dt.timedelta(minutes=30)
MAX_PER_DAY = 4
#: Problems one turn carries.
MOST_IN_A_TURN = 20
#: A turn that ended this long ago without its investigation resolved or handed on is not coming back to it.
FORGOTTEN = dt.timedelta(hours=24)
#: A problem that stayed fixed this long starts over: its agent looks first again.
HELD_FIXED = dt.timedelta(days=30)

Inv = FailureInvestigation
#: An investigation nobody is looking at: it waits for a turn.
WAITING = (Inv.HELD, Inv.DEBUGGER_FAILED)
#: Of those, one that does not start a turn by itself (the module docstring).
SEEN_ONCE = Q(product_problem__kind=ProductProblem.ERROR, product_problem__count=1,
              product_problem__source__in=(wire.WORKER, wire.INSTALLED), triggers=0, resolved_at=None)


def responder(product: Product) -> Agent | None:
    """The agent responsible for the product's problems: the one its managers chose, else the one its organisation named for failures.
    Only an agent of the product's organisation: its problems name its code."""
    agent = product.responder or auto_debug.debugger_for(product.workspace_id)
    return agent if agent is not None and in_organisation(product.workspace_id, agent) else None


def in_organisation(workspace_id: str, agent: Agent) -> bool:
    if not agent.workspace_id:
        return False
    roots = wsvc.tree_roots({workspace_id, agent.workspace_id})
    return roots.get(workspace_id, workspace_id) == roots.get(agent.workspace_id, agent.workspace_id)


# ---- what happens to a problem -----------------------------------------------------


def ingest(product: Product, raw, *, outdated: bool = False, now: dt.datetime | None = None) -> problems.Taken:
    """Count one report (`problems.record`) and do what it calls for. `problems.ReportRefused` when it is not one."""
    now = now or timezone.now()
    taken = problems.record(product, raw, outdated=outdated, now=now)
    for row in taken.heard:
        try:
            decide(row, ProductProblem.FIXED, note="It is reporting again.", now=now)
        except Exception:  # noqa: BLE001 — the report is stored, and the next one tries again
            logger.exception("product %s: could not close its silence", product.slug)
    if taken.work:
        start(product, taken.work, now=now)
    return taken


def decide(row: ProductProblem, status: str, *, by=None, note: str = "", next_release: bool = False,
           now: dt.datetime | None = None) -> ProductProblem:
    """Mark `row` fixed, ignored or open again (`problems.set_status`), and end or start its investigation to match.
    ValueError when it cannot be."""
    now = now or timezone.now()
    row, was = problems.set_status(row, status, by=by, note=note, next_release=next_release,
                                   running=_installed_releases(row), now=now)
    if status != ProductProblem.OPEN:
        _end_investigation(row, by=by, note=note)
    elif was != ProductProblem.OPEN:
        start(row.product, [row], now=now)
    row.refresh_from_db()
    return row


def _installed_releases(row: ProductProblem) -> set[str]:
    """What canopy's own runners run now, for a problem of theirs: one that never had an error has not been heard from,
    and does not have the fix either. Another product's installed copies are known by their reports alone."""
    if row.source != wire.INSTALLED or not row.product.built_in:
        return set()
    return set(Runner.objects.exclude(status=Runner.RETIRED).exclude(code_sha="").values_list("code_sha", flat=True))


def note_silence(now: dt.datetime | None = None) -> int:
    """Open the silence problem of every product, and every part of one, that has stopped reporting; how many."""
    now = now or timezone.now()
    opened = [row for product, source in problems.silences(now)
              if (row := problems.open_silence(product, source, now)) is not None]
    for row in opened:
        start(row.product, [row], now=now)
    return len(opened)


# ---- starting ----------------------------------------------------------------------


def start(product: Product, rows: list[ProductProblem], *, now: dt.datetime | None = None) -> None:
    """Give `rows` to the product's agent. Never raises."""
    now = now or timezone.now()
    try:
        with transaction.atomic():
            for row in sorted(rows, key=lambda r: r.pk):
                _open(product, row.pk, now)
        with transaction.atomic():   # apart: a turn that cannot start must not take the alert with it
            _send(product, now)
    except Exception:  # noqa: BLE001 — the problems are stored; `drain` tries again
        logger.exception("product %s: could not start work on its problems", product.slug)


def _open(product: Product, problem_id: int, now: dt.datetime) -> None:
    """The problem's investigation, waiting for a turn, or with a person when its agent has had its looks. With no agent
    responsible it waits too, on canopy where the product's managers see it: a person is not sent every new error."""
    agent = responder(product)
    inv, created = Inv.objects.select_for_update().get_or_create(
        fingerprint=auto_debug.fingerprint("product", str(problem_id)),
        defaults={"workspace_id": product.workspace_id, "normalized_note": f"{Inv.PRODUCT_PREFIX}{problem_id}",
                  "first_seen": now, "last_seen": now, "status": Inv.HELD})
    # Read only now that the investigation is ours: somebody may have fixed or ignored it while this waited.
    row = ProductProblem.objects.select_related("product").filter(pk=problem_id, status=ProductProblem.OPEN).first()
    if row is None:
        if created:
            inv.delete()
        return
    ProductProblem.objects.filter(pk=row.pk).update(investigation=inv)
    inv.agent, inv.workspace_id = agent, product.workspace_id
    inv.sample_note, inv.occurrences = problem_prompt.summary(row), max(1, min(row.count, 2**31 - 1))
    inv.first_seen, inv.last_seen = row.first_seen_at, row.last_seen_at
    if not created:
        if inv.resolved_at and now - inv.resolved_at > HELD_FIXED:
            inv.triggers = 0
        inv.recurred_after_resolve = row.why == ProductProblem.RETURNED
        inv.status = Inv.HELD
        inv.handler, inv.ask, inv.found = None, "", ""
    if agent is not None and inv.triggers >= auto_debug.MAX_DEBUG_TURNS:
        _to_person(inv, f"{agent.name or agent.slug} has tried {inv.triggers} times and it keeps happening. Decide "
                        "whether someone else should look at it, or ignore it on the product's page.")
    inv.save()
    auto_debug.sync_alert(inv)


def _to_person(inv: Inv, ask: str) -> None:
    auto_debug.with_person(inv, auto_debug.default_person(inv), ask)


def _turns(product: Product):
    """The turns canopy started for this product. By the initiator, which only canopy sets."""
    return Turn.objects.filter(initiator_kind=who.SYSTEM, initiator_via=auto_debug.PRODUCT_VIA,
                               origin_ref__product=product.slug)


def blocked(product: Product, now: dt.datetime, *, urgent: bool = False) -> str:
    """Which brake stops a turn right now; "" when none does. `urgent`: the product stopped reporting, which does not
    wait for tomorrow behind a day of ordinary bugs."""
    turns = _turns(product)
    if turns.filter(created_at__gt=now - APART).exists():
        return f"one turn per {int(APART.total_seconds() // 60)} minutes"
    if not urgent and turns.filter(created_at__gt=now - dt.timedelta(days=1)).count() >= MAX_PER_DAY:
        return f"{MAX_PER_DAY} a day"
    return ""


def _waiting(product: Product) -> list[Inv]:
    """The investigations a turn could carry, silence first and then the longest waiting, locked. None while nothing
    but `SEEN_ONCE` waits."""
    silence_first = Case(When(product_problem__kind=ProductProblem.SILENCE, then=Value(0)),
                         When(SEEN_ONCE, then=Value(2)), default=Value(1))
    waiting = Inv.objects.filter(product_problem__product=product, product_problem__status=ProductProblem.OPEN,
                                 status__in=WAITING)
    if not waiting.exclude(SEEN_ONCE).exists():
        return []
    return list(waiting.select_for_update(of=("self",)).select_related("product_problem__product")
                .order_by(silence_first, "product_problem__first_seen_at")[:MOST_IN_A_TURN])


def _send(product: Product, now: dt.datetime) -> None:
    """One turn for everything of the product's that waits for one, if the brakes allow."""
    Product.objects.select_for_update().get(pk=product.pk)   # two reports at once must not both pass the brakes
    agent = responder(product)
    waiting = _waiting(product) if agent is not None else []
    if not waiting:
        return
    lead = waiting[0]
    if blocked(product, now, urgent=lead.product_problem.kind == ProductProblem.SILENCE):
        return
    rows = []
    for inv in waiting:
        inv.agent, inv.triggers = agent, inv.triggers + 1
        inv.product_problem.investigation = inv
        rows.append(inv.product_problem)
    turn, _ = enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API,
        # Named by the look before it: the count of looks starts over for a problem that stayed fixed.
        idempotency_key=f"{auto_debug.PRODUCT_VIA}:{lead.pk}:after:{lead.debug_turn_id or 'none'}",
        prompt=problem_prompt.render(product, rows, agent),
        origin_ref={"auto_debug": lead.pk, "carries": [inv.pk for inv in waiting[1:]], "product": product.slug,
                    "session_title": f"{product.name}: {len(rows)} problem{'s' if len(rows) > 1 else ''}"},
        initiator=who.system(via=auto_debug.PRODUCT_VIA, accountable=agent.owner), ownership=own(agent))
    for inv in waiting:
        inv.status, inv.debug_turn = Inv.OPEN, turn
        inv.save(update_fields=["status", "agent", "debug_turn", "triggers", "updated_at"])
        auto_debug.sync_alert(inv)


# ---- the timer ---------------------------------------------------------------------


def drain(now: dt.datetime | None = None) -> None:
    """Give a person what an agent's turn left lying, and start what the brakes held or a failure lost."""
    now = now or timezone.now()
    for pk in Inv.objects.filter(normalized_note__startswith=Inv.PRODUCT_PREFIX,
                                 status__in=[Inv.OPEN, Inv.DEBUGGER_FAILED]).values_list("pk", flat=True):
        with transaction.atomic():
            _pass_on_if_left(pk, now)
    never_given = Q(investigation=None) | Q(investigation__status=Inv.RESOLVED)
    lost: dict[int, list[ProductProblem]] = {}
    for row in ProductProblem.objects.filter(never_given | Q(investigation__status__in=WAITING),
                                             status=ProductProblem.OPEN).select_related("investigation"):
        unseen = row.investigation is None or row.investigation.status == Inv.RESOLVED
        lost.setdefault(row.product_id, []).extend([row] if unseen else [])
    for product in Product.objects.filter(pk__in=lost):
        start(product, lost[product.pk], now=now)


def _pass_on_if_left(pk: int, now: dt.datetime) -> None:
    inv = (Inv.objects.select_for_update(of=("self",)).select_related("debug_turn", "agent", "workspace")
           .filter(pk=pk).first())
    if inv is None:
        return
    name = (inv.agent.name or inv.agent.slug) if inv.agent else "The agent"
    turn = inv.debug_turn
    if inv.status == Inv.DEBUGGER_FAILED and inv.triggers >= auto_debug.MAX_DEBUG_TURNS:
        ask = f"{name}'s turns to look at it failed."
    elif inv.status == Inv.OPEN and (turn is None or (turn.finished_at and now - turn.finished_at > FORGOTTEN)):
        ask = f"{name} was given it and neither fixed it nor passed it on."
    else:
        return
    _to_person(inv, f"{inv.sample_note}. {ask}")
    inv.save()
    auto_debug.sync_alert(inv)


# ---- ending ------------------------------------------------------------------------


def _end_investigation(row: ProductProblem, *, by=None, note: str = "") -> None:
    """The problem was marked fixed or ignored on the product's page (or fixed itself): its investigation ends too."""
    inv = row.investigation
    if inv is None or inv.status == Inv.RESOLVED:
        return
    how = "Marked fixed" if row.status == ProductProblem.FIXED else "Ignored"
    auto_debug.resolve(inv, note=note or f"{how} on the product's page.", by=by)


# What the harness asks of the app an investigation belongs to (`apps/harness/investigation_subjects.py`).


def resolved(inv: Inv, *, by=None) -> None:
    """Its investigation was resolved: the problem is fixed. In code not yet running when the agent named a PR or a
    commit, and the product says which release it runs."""
    row = ProductProblem.objects.filter(investigation=inv).first()
    if row is None or row.status != ProductProblem.OPEN:
        return
    try:
        decide(row, ProductProblem.FIXED, by=by, note=inv.resolution_note,
               next_release=bool(inv.fix_pr or inv.fix_commit))
    except ValueError:
        decide(row, ProductProblem.FIXED, by=by, note=inv.resolution_note)


def quieting(inv: Inv) -> str:
    """How an agent makes canopy only count this error. "" for a silence: starting to report again is what ends it."""
    row = ProductProblem.objects.select_related("product").filter(investigation=inv).first()
    if row is None or row.kind == ProductProblem.SILENCE or row.status != ProductProblem.OPEN:
        return ""
    return (f"mark it ignored (MCP `decide_product_problem`, slug `{row.product.slug}`, problem_id {row.pk}, status "
            "`ignored`, with a `note` saying why): it is then only counted, until it happens far more than usual")


def name(inv: Inv) -> str:
    row = ProductProblem.objects.select_related("product").filter(investigation=inv).first()
    return row.product.name if row is not None else "A product"


def page_path(inv: Inv) -> str:
    row = ProductProblem.objects.select_related("product").filter(investigation=inv).first()
    return f"/w/{inv.workspace_id}/products/{row.product.slug}" if row is not None else f"/w/{inv.workspace_id}/pulse"
