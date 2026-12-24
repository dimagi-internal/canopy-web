"""What a person wrote stays out of the log, and a credential handed out unrecorded gets into it."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from django.core.mail import EmailMessage

from apps.events import services as events

WORDS = "Yes, pay the invoice for the Kano clinic"


def _down(*a, **k):
    raise RuntimeError("no database")


def test_a_decision_that_could_not_be_recorded_is_logged_without_its_words(monkeypatch, caplog):
    from apps.harness import turn_asker

    monkeypatch.setattr(events, "record", _down)
    ob = SimpleNamespace(decided=[], agent=SimpleNamespace(slug="hal", workspace=None),
                         turn=SimpleNamespace(pk="t-1"), user=SimpleNamespace(email="a@dimagi.com"))
    turn_asker.note(ob, WORDS)
    assert "t-1" in caplog.text and WORDS not in caplog.text


def test_mail_that_was_not_sent_is_logged_without_its_subject_or_address(caplog):
    from apps.common import email

    email.NotConfiguredEmailBackend().send_messages([EmailMessage(WORDS, "b", "x@dimagi.com", ["someone@example.org"])])
    assert "to 1 address" in caplog.text
    assert WORDS not in caplog.text and "example.org" not in caplog.text


def test_credentials_handed_out_without_an_audit_record_are_an_error(monkeypatch, caplog):
    from apps.harness import runner_vault_resolve as rvr

    monkeypatch.setattr(events, "record", _down)
    monkeypatch.setattr(rvr.RunnerCredentialRead.objects, "bulk_create", lambda *a, **k: None, raising=False)
    runner = SimpleNamespace(pk="r-1", name="box", workspace=None)
    rvr._record_read(runner, SimpleNamespace(kid="k", pk=1), [])
    assert [r.levelno for r in caplog.records if "no audit record" in r.getMessage()] == [logging.ERROR]
