"""Whose thing an investigation is about, when it is not a failed turn.

An app that opens investigations of its own (`apps/products`: a product's problems) registers here, so the harness can
tell it that one ended and link to its page, without importing it: the app is built on the harness, not the reverse."""
from __future__ import annotations

from typing import Protocol

from .models import FailureInvestigation


class Subject(Protocol):
    def resolved(self, inv: FailureInvestigation, *, by=None) -> None:
        """`inv` was resolved."""

    def quieting(self, inv: FailureInvestigation) -> str:
        """How to make canopy only count what `inv` is about, for an agent that would close it although it can happen
        again; "" when closing it with nothing changed is right."""

    def name(self, inv: FailureInvestigation) -> str:
        """What the thing `inv` is about is called, for a person."""

    def page_path(self, inv: FailureInvestigation) -> str:
        """The app-relative page of the thing `inv` is about."""


_by_prefix: dict[str, Subject] = {}


def register(prefix: str, subject: Subject) -> None:
    """`subject` answers for the investigations whose `normalized_note` starts with `prefix`."""
    _by_prefix[prefix] = subject


def quieting(inv: FailureInvestigation) -> str:
    """`Subject.quieting` of `inv`; "" when it is about a failed turn."""
    subject = of(inv)
    return subject.quieting(inv) if subject is not None else ""


def of(inv: FailureInvestigation) -> Subject | None:
    note = inv.normalized_note or ""
    return next((s for prefix, s in _by_prefix.items() if note.startswith(prefix)), None)
