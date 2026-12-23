"""canopy's runners report their errors with the credential they already have (`runner_errors`)."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.harness import runner_auth
from apps.harness.models import Runner
from apps.products import problem_work, problems, runner_errors
from apps.products.models import ErrorFeed, Product, ProductProblem
from apps.workspaces.models import Workspace

User = get_user_model()
OLD, NOW, NEXT = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture
def world(db, settings):
    settings.RUNNER_CODE_SHA = NOW
    settings.RUNNER_CLOUD_CODE_SHA = ""
    owner = User.objects.create(username="owner", email="owner@x.org")
    acme = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    Product.objects.filter(built_in=True).delete()
    canopy = Product.objects.create(slug="our-canopy", name="Canopy", workspace=acme, built_in=True)
    laptop = Runner.objects.create(name="laptop", kind=Runner.EMDASH, owner=owner, code_sha=NOW)
    return {"owner": owner, "canopy": canopy, "laptop": laptop}


def problem(at=None, **kw):
    at = (at or timezone.now()).isoformat()
    return {"type": "KeyError", "file": "canopy_runner/main.py", "function": "run_once", "line": 7, "count": 2,
            "first_at": at, "last_at": at, "frames": [], **kw}


def send(world, *found, user=None, runner=None, **kw):
    c = Client()
    c.force_login(user or world["owner"])
    return c.post(f"/api/harness/runners/{(runner or world['laptop']).pk}/errors",
                  data=json.dumps({"report_id": uuid.uuid4().hex, "release": NOW, "problems": list(found), **kw}),
                  content_type="application/json")


def test_a_runners_error_is_a_problem_of_canopys_from_an_installed_copy(world):
    r = send(world, problem())
    assert r.status_code == 200 and r.json()["product"] == "our-canopy", r.content
    row = ProductProblem.objects.get()
    assert (row.product, row.source, row.count, row.last_release) == (world["canopy"], "installed", 2, NOW)
    assert problems.state_of(ErrorFeed.objects.get()) == problems.NEVER          # a laptop is not canopy running


def test_a_runner_speaks_for_nothing_else(world):
    assert runner_auth.reaches("POST", f"/api/harness/runners/{world['laptop'].pk}/errors", world["laptop"].pk)
    assert not runner_auth.reaches("POST", f"/api/harness/runners/{uuid.uuid4()}/errors", world["laptop"].pk)
    for more in ({"product": "shop"}, {"source": "web"}, {"host": "pats-laptop"}):
        assert send(world, problem(), **more).status_code == 422
    assert send(world, problem(message="no such key: pat")).status_code == 422
    stranger = User.objects.create(username="s", email="s@y.org")
    assert send(world, problem(), user=stranger).status_code == 404
    assert not ProductProblem.objects.exists()


def test_where_canopy_does_not_keep_its_own_errors_there_is_no_route(world):
    Product.objects.update(built_in=False)
    assert send(world, problem()).status_code == 404


def test_one_runner_cannot_flood_it(world, monkeypatch):
    monkeypatch.setattr(runner_errors, "MOST_AN_HOUR", 1)
    assert [send(world, problem()).status_code for _ in range(2)] == [200, 429]
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, owner=world["owner"])
    assert send(world, problem(), runner=other).status_code == 200


def test_a_fix_is_judged_by_the_copies_that_can_have_it(world):
    """Fixed in a PR while laptops run NOW. No copy running NOW can have the fix, whether or not it had reported before;
    a copy left on OLD never will. Only the release after is a test of it."""
    send(world, problem())
    row = ProductProblem.objects.get()
    Runner.objects.create(name="cloud", kind=Runner.CLOUD, owner=world["owner"], code_sha=NEXT[:-1] + "d")
    problem_work.decide(row, ProductProblem.FIXED, next_release=True)
    later = timezone.now() + dt.timedelta(minutes=1)

    def after(release):
        problem_work.ingest(world["canopy"], {"product": "our-canopy", "source": "installed", "release": release,
                                              "report_id": uuid.uuid4().hex, "problems": [problem(at=later)]}, now=later)
        return ProductProblem.objects.get().status

    assert [after(NOW), after(NEXT[:-1] + "d"), after(NEXT)] == ["fixed", "fixed", "open"]


def test_a_copy_that_is_behind_only_counts_against_a_fix(world):
    send(world, problem())
    problem_work.decide(ProductProblem.objects.get(), ProductProblem.FIXED)
    at = timezone.now()
    assert send(world, problem(at=at), release=OLD).status_code == 200
    assert (ProductProblem.objects.get().status, ProductProblem.objects.get().count) == ("fixed", 4)
    send(world, problem(at=at))
    assert ProductProblem.objects.get().status == "open"
