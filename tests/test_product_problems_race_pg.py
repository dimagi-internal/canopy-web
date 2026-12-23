"""Error reports of one product arriving together, and a decision made meanwhile, against real row locks.

SQLite has no row locks, so these interleavings cannot happen in the rest of the suite. What the locking exists for:

* every report is counted: two reports of one problem never overwrite each other's count, and one new problem is one row;
* they start one turn, not one each;
* a person's decision made while reports are being counted stands.

Skipped on SQLite; CI's `Backend pytest (PostgreSQL)` job runs it.
"""
from __future__ import annotations

import threading
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import auto_debug
from apps.harness.models import FailureInvestigation, Turn
from apps.products import problem_work
from apps.products.models import Product, ProductProblem
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]

REPORTERS, REPORTS = 6, 5


@pytest.fixture
def shop():
    owner = get_user_model().objects.create(username="owner", email="owner@x.org")
    acme = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(workspace=acme, user=owner, role="owner")
    keeper = Agent.objects.create(slug="keeper", name="Keeper", workspace=acme, owner=owner)
    return Product.objects.create(slug="shop", name="Shop", workspace=acme, responder=keeper)


def _report(shop):
    at = timezone.now().isoformat()
    problem_work.ingest(shop, {"product": "shop", "report_id": uuid.uuid4().hex, "release": "r1", "problems": [
        {"type": "KeyError", "file": "shop/a.py", "function": "f", "line": 1, "count": 1, "first_at": at,
         "last_at": at, "frames": []}]})


def _together(*work):
    """Run each callable in its own thread and connection, released at once; the first failure is raised here."""
    barrier, failed = threading.Barrier(len(work)), []

    def run(one):
        try:
            barrier.wait(30)
            one()
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            failed.append(e)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(one,)) for one in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads), "a deadlock"
    assert not failed, failed


def test_reports_arriving_together_are_all_counted_and_start_one_turn(shop):
    _together(*[lambda: [_report(shop) for _ in range(REPORTS)]] * REPORTERS)
    assert ProductProblem.objects.get().count == REPORTERS * REPORTS
    assert FailureInvestigation.objects.count() == 1
    assert Turn.objects.filter(initiator_via=auto_debug.PRODUCT_VIA).count() == 1


def test_ignoring_a_problem_while_it_is_reported_stands(shop):
    _report(shop)
    row = ProductProblem.objects.get()
    _together(lambda: [_report(shop) for _ in range(REPORTS)], lambda: [_report(shop) for _ in range(REPORTS)],
              lambda: problem_work.decide(row, ProductProblem.IGNORED))
    row.refresh_from_db()
    assert (row.status, row.count) == (ProductProblem.IGNORED, 1 + 2 * REPORTS)
    assert row.investigation.status == FailureInvestigation.RESOLVED
