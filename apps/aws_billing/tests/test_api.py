"""/api/aws-billing: superusers read the trend; a superuser or Ada uploads `ada-aws-spend --json`.

A month is replaced only by a report generated the same day or later, and a complete month is
never rolled back to month-to-date.
"""
from __future__ import annotations

import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client, override_settings

from apps.aws_billing.models import AwsBillingMonth, AwsBillingUpload

URL = "/api/aws-billing"


def _window(month, total, canopy=10.0, labs=20.0):
    return {"month": month, "total": total,
            "apps": {"canopy-web": {"direct": canopy, "shared_est": 1.5}, "connect-labs": {"direct": labs, "shared_est": 3.0}},
            "by_pool": {"canopy-web": {"fargate": canopy, "shared": 1.5}},
            "top_lines": [["Amazon RDS", "InstanceUsage:db.t4g.medium", 40.0]]}


def _report(generated, *windows, **extra):
    return {"account": "858923557655", "generated": generated, "windows": list(windows),
            "apps": ["connect-labs", "ace-web", "canopy-web", "canopy-runner"], "tag_key": "app",
            "services": [{"service": "labs-jj-canopy-web", "app": "canopy-web", "desired": 2, "vcpu": 1, "gb": 2}],
            "repos": [], "untagged": [{"resource": "some-bucket", "guess": "shared"}], "stopped": [], "rds": [],
            "weights": {"fargate": {"canopy-web": 1.0}}, **extra}


def _client(email, superuser=False):
    user = get_user_model().objects.create_user(username=email, email=email, password="x")
    user.is_superuser = superuser
    user.save()
    c = Client()
    c.force_login(user)
    return c


def _upload(client, report):
    return client.post(f"{URL}/uploads", json.dumps(report), content_type="application/json")


@pytest.fixture
def su(db):
    return _client("root@dimagi.com", superuser=True)


def test_a_superuser_uploads_and_reads_the_trend(su):
    r = _upload(su, _report("2026-12-17", _window("2026-10", 100.0), _window("2026-11", 120.0),
                            _window("2026-12 (MTD)", 60.0)))
    assert r.status_code == 200, r.content
    assert r.json()["written"] == ["2026-10", "2026-11", "2026-12"]

    body = su.get(URL).json()
    assert [m["month"] for m in body["months"]] == ["2026-10", "2026-11", "2026-12"]
    assert [m["partial"] for m in body["months"]] == [False, False, True]
    assert body["months"][1]["apps"]["canopy-web"] == {"direct": 10.0, "shared_est": 1.5}
    assert body["apps"] == ["connect-labs", "canopy-web"]   # the report's order, only apps with money
    assert body["latest"]["services"][0]["service"] == "labs-jj-canopy-web"
    assert body["latest"]["untagged"] == [{"resource": "some-bucket", "guess": "shared"}]
    assert body["latest"]["uploaded_by"] == "root@dimagi.com"
    # The whole report is kept, extra fields included.
    assert AwsBillingUpload.objects.get().report["weights"] == {"fargate": {"canopy-web": 1.0}}


def test_months_accumulate_across_uploads_and_newer_wins(su):
    _upload(su, _report("2026-11-20", _window("2026-10", 100.0), _window("2026-11 (MTD)", 70.0)))
    r = _upload(su, _report("2026-12-17", _window("2026-11", 120.0), _window("2026-12 (MTD)", 60.0)))
    assert r.json()["written"] == ["2026-11", "2026-12"]
    months = {m.month: m for m in AwsBillingMonth.objects.all()}
    assert set(months) == {"2026-10", "2026-11", "2026-12"}
    assert float(months["2026-11"].total) == 120.0 and not months["2026-11"].partial


def test_an_older_report_never_rolls_a_month_back(su):
    _upload(su, _report("2026-12-17", _window("2026-11", 120.0)))
    r = _upload(su, _report("2026-11-20", _window("2026-11 (MTD)", 70.0), _window("2026-09", 80.0)))
    assert r.json() == {**r.json(), "written": ["2026-09"], "skipped": ["2026-11"]}
    m = AwsBillingMonth.objects.get(month="2026-11")
    assert float(m.total) == 120.0 and not m.partial


@pytest.mark.parametrize("bad", [
    {"account": "", "generated": "2026-12-17", "windows": [_window("2026-11", 1.0)]},
    {"account": "1", "generated": "yesterday", "windows": [_window("2026-11", 1.0)]},
    {"account": "1", "generated": "2026-12-17", "windows": []},
    {"account": "1", "generated": "2026-12-17", "windows": [_window("November", 1.0)]},
])
def test_a_malformed_report_is_refused_and_nothing_is_kept(su, bad):
    assert _upload(su, bad).status_code == 422
    assert not AwsBillingUpload.objects.exists() and not AwsBillingMonth.objects.exists()


def test_a_member_who_is_not_a_superuser_can_neither_read_nor_upload(db):
    c = _client("someone@dimagi.com")
    assert c.get(URL).status_code == 403
    assert _upload(c, _report("2026-12-17", _window("2026-11", 1.0))).status_code == 403
    assert not AwsBillingUpload.objects.exists()


@override_settings(CANOPY_FLEET_HOLDERS=["ada@dimagi-ai.com"])
def test_ada_uploads_but_does_not_read(db):
    ada = _client("ada@dimagi-ai.com")
    assert _upload(ada, _report("2026-12-17", _window("2026-11", 1.0))).status_code == 200
    assert ada.get(URL).status_code == 403


def test_an_empty_trend(su):
    body = su.get(URL).json()
    assert body["months"] == [] and body["latest"] is None and body["can_upload"] is True
