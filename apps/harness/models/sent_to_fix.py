"""The record a turn was sent to fix or to check."""
from __future__ import annotations

from django.conf import settings
from django.db import models

from .schedule import AgentSchedule
from .turn import Turn


class SentToFix(models.Model):
    """`turn` was sent to fix, or to check the fix of (`to_check`), ONE record, by someone who may manage it. Written by
    canopy as the turn is made (`services.enqueue_turn`, `sent_to_fix.carry_on`) and by nothing else; what it opens is
    `sent_to_fix`'s docstring."""

    FINDING, INVESTIGATION = "finding", "investigation"
    KINDS = [(FINDING, "A learning finding"), (INVESTIGATION, "A failure investigation")]

    turn = models.OneToOneField(Turn, on_delete=models.CASCADE, related_name="sent_to_fix")
    kind = models.CharField(max_length=16, choices=KINDS)
    #: The finding's or the investigation's id. Not a foreign key: findings live in an app above this one.
    record_id = models.PositiveBigIntegerField()
    #: The login that dispatched it, a person's or an agent's: it must still be able to manage the record at each use.
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: The person who answers for the dispatch, when one does (a finding's always has one).
    answers_for = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                                    related_name="+")
    #: A schedule sent it to say whether the fix holds (`ScheduleCheck`), not to fix it.
    to_check = models.BooleanField(default=False, db_default=False)
    #: The link of the turn a check's schedule started, on every later turn that goes on with the same check. Null on
    #: that first link itself.
    first = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="later")
    #: When the check recorded its one result: kept on its first link only.
    result_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"sent-to-fix:{self.kind}:{self.record_id}"


class ScheduleCheck(models.Model):
    """The ONE finding `schedule` checks the fix of: each turn its clock starts gets a `SentToFix` from this
    (`sent_to_fix.of_schedule`). Written when the schedule is made, by the rule of a dispatch, and dropped or renewed
    when it is edited (`schedule_services`). Not fields of the schedule: with its sender gone, the link goes too."""

    schedule = models.OneToOneField(AgentSchedule, on_delete=models.CASCADE, related_name="finding_check")
    kind = models.CharField(max_length=16, choices=SentToFix.KINDS)
    record_id = models.PositiveBigIntegerField()
    #: As on `SentToFix`.
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    answers_for = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                                    related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"schedule-check:{self.kind}:{self.record_id}"
