"""The hourly database-statistics job: names and counts only, and harmless off Postgres."""
from __future__ import annotations

import logging

import pytest
from django.db import connection

from apps.common import db_stats, ticks

pytestmark = pytest.mark.django_db


def test_it_is_registered_hourly():
    job = ticks.jobs()["db.stats"]
    assert job.interval() == db_stats.EVERY_S


@pytest.mark.skipif(connection.vendor == "postgresql", reason="the no-op branch")
def test_off_postgres_it_does_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="canopy.db_stats"):
        db_stats.log_stats()
    assert caplog.text == ""


@pytest.mark.skipif(connection.vendor != "postgresql", reason="reads Postgres's statistics views")
def test_on_postgres_it_logs_tables_and_never_a_value(caplog, django_user_model):
    django_user_model.objects.create_user(username="u", email="private@example.com")
    with caplog.at_level(logging.WARNING, logger="canopy.db_stats"):
        db_stats.log_stats()
    assert "DB_STATS since=" in caplog.text
    assert "DB_TABLE " in caplog.text
    assert "failed" not in caplog.text
    assert "private@example.com" not in caplog.text
