"""Which approval rows the settings log may record in full (`apps/events/audit.py::register_recordable`).

Deciding is a `setting=True` route, so the log would keep a request's before and after: its quotes, the approver's
comment and why it could not be done. For a `Kind.browser_only` request those are for its one person's browser, and go
when the words they quote are deleted, while the log is read by tokens and admins and never deleted. It gets the key alone.
"""
from __future__ import annotations

from . import kinds
from .models import ApprovalEvent, ApprovalRequest


def _hidden_kinds() -> list[str]:
    return [k.slug for k in kinds.all_kinds() if k.browser_only]


def recordable_requests(keys: set[str]) -> set[str]:
    rows = ApprovalRequest.objects.filter(pk__in=keys).exclude(kind__in=_hidden_kinds())
    return {str(pk) for pk in rows.values_list("pk", flat=True)}


def recordable_events(keys: set[str]) -> set[str]:
    rows = ApprovalEvent.objects.filter(pk__in=keys).exclude(request__kind__in=_hidden_kinds())
    return {str(pk) for pk in rows.values_list("pk", flat=True)}
