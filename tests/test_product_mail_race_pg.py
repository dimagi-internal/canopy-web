"""One product's mail asked for from several requests at the same moment, against real row locks (`apps/mail/product_mail.py`).

SQLite has no row locks, so these interleavings cannot happen in the rest of the suite. What the locking exists for:

* one idempotency key sends once, however many requests carry it at once;
* a daily limit is never passed.

Skipped on SQLite; CI's `Backend pytest` job runs it.
"""
from __future__ import annotations

import threading
import time

import pytest
from django.db import connection, connections

from apps.mail import product_mail, ses
from apps.mail.models import MailDomain, MailProductSend, MailProductSender
from apps.products.models import Product
from tests.fixtures.accounts import owned_workspace, user_named

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]

ASKERS, LIMIT = 8, 3


@pytest.fixture
def asked(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    ws = owned_workspace("marsh", user_named("olive"))
    product = Product.objects.create(slug="games", name="Games", workspace=ws)
    domain = MailDomain.objects.create(workspace=ws, name="marsh.org", status="verified", daily_send_cap=20)
    MailProductSender.objects.create(product=product, domain=domain, local_part="games", enabled=True, daily_cap=LIMIT)
    sent = []

    def send_raw(**kw):
        time.sleep(0.2)                                           # long enough for every other request to arrive
        sent.append(kw["to"])
        return f"ses-{len(sent)}"

    monkeypatch.setattr(ses, "send_raw", send_raw)

    def together(key):
        """`ASKERS` requests released at once; returns what each got: a status, or a refusal's code."""
        barrier, got = threading.Barrier(ASKERS), []

        def ask(i):
            try:
                barrier.wait(30)
                got.append(product_mail.send(product, to="pat@home.example", subject="s", text="t",
                                             idempotency_key=key(i)).status)
            except product_mail.Refused as r:
                got.append(r.code)
            except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
                got.append(repr(e))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=ask, args=(i,)) for i in range(ASKERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not any(t.is_alive() for t in threads), "a deadlock"
        return sorted(got), sent

    return together


def test_one_key_carried_by_many_requests_at_once_sends_once(asked):
    got, sent = asked(lambda i: "reset-0001")
    assert len(sent) == 1 and MailProductSend.objects.count() == 1
    assert "sent" in got and set(got) <= {"sent", "in_progress"}


def test_many_requests_at_once_never_pass_the_daily_limit(asked):
    got, sent = asked(lambda i: f"reset-{i:04d}")
    assert len(sent) == LIMIT
    assert got == ["daily_limit"] * (ASKERS - LIMIT) + ["sent"] * LIMIT
