"""Alert source `left_over`: what a fix left broken for people, with the person who can finish it.

A fix resolves its investigation and closes its alert, which tells nobody. When something is still wrong for
someone (work a fix cannot bring back, a step only a person can do), the agent says so as it resolves
(`ResolveInvestigationIn.still_broken`) and `tell` raises this: a separate alert, so the investigation is over and
the failure happening again still counts as a fix that did not hold.

WHO: someone who may already handle the investigation (`auto_debug.can_handle`), nobody new. They are told once, in
the agent's words, which are held to everyday ones (`plain.refuse_jargon`).

The alert itself is the only record, so `reconcile` reports what is open: it stays until its person marks it done,
or the agent that wrote it does after checking.
"""
from __future__ import annotations

from django.utils import timezone

from apps.attention import alerts, plain
from apps.attention.alerts import Action, Raise
from apps.attention.models import Alert

from .. import auto_debug
from ..models import FailureInvestigation

KIND = "left_over"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("done",)


def _person(inv: FailureInvestigation, person):
    person = person or auto_debug.default_person(inv)
    if person is None or not auto_debug.can_handle(person, inv.workspace_id):
        raise ValueError(f"{person.email if person else 'nobody'} cannot be told what is left: name someone who handles "
                         f"investigations in {inv.workspace_id} in `still_broken_with`")
    return person


def tell(inv: FailureInvestigation, text: str, *, to=None) -> Alert:
    """Put `text`, what `inv`'s fix leaves broken, to a person. ValueError when it cannot be."""
    plain.refuse_jargon(text)
    now, person = timezone.now(), _person(inv, to)
    return alerts.raise_now(KIND, Raise(
        subject_key=f"investigation:{inv.pk}:left:{now:%Y%m%d%H%M%S%f}",
        workspace=inv.workspace_id,
        title="A problem was fixed, but part of it still needs you",
        body=text,
        details=f"Left over by investigation {inv.pk}, which is resolved. Its note says what was fixed.",
        url=f"/w/{inv.workspace_id}/investigations/{inv.pk}",
        scopes=(f"workspace:{inv.workspace_id}", *(f"agent:{slug}" for slug in inv.agents or [])),
        handler_user=person.pk,
        ask=text,
    ), now)


def reconcile(now) -> list[Raise]:
    return [Raise(subject_key=a.subject_key, workspace=a.workspace_id, title=a.title, url=a.url, scopes=tuple(a.scopes),
                  body=a.body, details=a.details, fingerprint=a.fingerprint, handler_user=a.handler_user_id)
            for a in Alert.objects.filter(kind=KIND, status=Alert.OPEN)]


def _investigation(alert) -> FailureInvestigation | None:
    return FailureInvestigation.objects.filter(pk=alert.subject_key.split(":")[1]).first()


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    inv = _investigation(alert)
    if alert.handler_user_id != user.pk and not (inv is not None and auto_debug.is_investigator(inv, user)):
        return []
    return [Action("open", "Open it", False, href=alert.url), Action("done", "It is done", True)]


def perform(alert, user, action_id) -> None:
    if action_id != "done":
        raise ValueError(f"left_over has no handler for {action_id!r}")
