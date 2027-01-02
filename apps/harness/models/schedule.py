"""Agent schedules.

Framework tier. Split from the former models.py; `apps.harness.models` re-exports.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models

from .turn import Turn


def _default_notify() -> list:
    """Callable default — a mutable literal would be shared across rows."""
    return ["inbox"]


class AgentSchedule(models.Model):
    """An agent's TRIGGER: something that starts a turn on this agent, with the
    authority of the person who set it up. Three kinds (`kind`):

    * `cron` — a recurring (or one-off) turn: "Echo's weekly manager report,
      Fridays 9am ET". Everything below about slots, supersede and nags is this kind.
    * `inbound_mail` — aligned mail from `sender_address` (subject matching
      `subject_pattern`) to this agent's mailbox fires it: AWS CloudWatch alarm mail
      to Hal. See `apps/harness/triggers.py` and `channels/email.arrive`.
    * `mailbox` — new mail to `mailbox_address`, one of the agent's own hosted
      addresses, whoever wrote it. See `apps/harness/mailbox_trigger.py`.

    The model keeps its historical name (schedules were the first trigger kind);
    the concept, the UI and `/api/agents/{slug}/triggers/` say trigger. A trigger's
    turn runs with no more authority than its creator has on the agent, and one
    whose creator lost that right stops firing, loudly (`triggers.refusal`,
    `alerts.trigger`).

    Config lives here (server-side, so it is visible and editable in the Agent
    UI); canopy-web fires it itself (schedule_clock.py, a loop in the web
    process), and a laptop runner may too (it syncs these rows, evaluates the
    cron locally, and POSTs back a slot) — both collapse on the slot key. Either
    way the server materializes a normal harness Turn via services.enqueue_turn — the scheduler is a producer
    of turns, not a second execution engine.

    The Turn IS the occurrence (origin=cron, origin_ref={schedule_id, slot},
    idempotency_key="sched:<id>:<slot>"); there is deliberately no occurrence
    table.

    An unattended (grace-released) occurrence raises a real Item (kind=review)
    whose `implement` re-runs the schedule's prompt — see
    services._raise_schedule_nag. There is no projection: the nag is a row.

    No workspace FK: a schedule is agent-owned and derives its tenant via
    agent.workspace, exactly as Turn does.
    """

    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="schedules")
    # WHO set this up / last changed it. Distinct from `agent` (which agent it fires)
    # and from tenancy (agent.workspace): a schedule is a person's standing request,
    # so the calendar can show "my schedules" and a MISSED occurrence can notify the
    # human who created it. Nullable — SET_NULL so a departed user doesn't cascade the
    # schedule away, and null for pre-attribution rows.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="schedules_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="schedules_updated",
    )
    # The agent that set it up FOR `created_by`, in that person's own turn
    # (`schedule_services.create_schedule`). Null: `created_by` set it up themselves,
    # or an agent set it up for itself (then `created_by` is its own login).
    created_via_agent = models.ForeignKey(
        "agents.Agent", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="schedules_set_up_for_people",
    )
    CRON, INBOUND_MAIL, MAILBOX = "cron", "inbound_mail", "mailbox"
    KIND_CHOICES = [(CRON, "Schedule"), (INBOUND_MAIL, "Inbound mail"), (MAILBOX, "Mail to an address")]
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=CRON, db_default=CRON)
    name = models.CharField(max_length=200, help_text='e.g. "Weekly manager report"')
    prompt = models.TextField(
        blank=True,
        help_text="What the turn is seeded with, e.g. /echo:manager-report. Optional for "
        "inbound_mail: when set it leads the mail turn's own prompt.")
    # A PLAIN JOB: run this named command of the repo's `.canopy/jobs.yaml` on a cloud
    # box, with no model, instead of seeding a prompt. Both or neither. The turn it
    # fires carries both and an empty prompt, and goes only to a box that can run it.
    job = models.CharField(max_length=64, blank=True, default="", db_default="")
    job_repo = models.CharField(max_length=140, blank=True, default="", db_default="")
    # What a plain job may do on canopy while it runs: `{"read_mail": [address], "run_now":
    # [schedule id]}`; empty is nothing (`apps/harness/job_access.py`). An agent admin's to give.
    job_access = models.JSONField(default=dict, blank=True, db_default={})
    cron = models.CharField(max_length=120, blank=True,
                            help_text="5-field cron expression, e.g. '0 9 * * 5' (cron kind only)")
    # inbound_mail only: the sender this trigger answers to. Mail from it fires the
    # trigger only when THIS message is aligned (DMARC, or DKIM signed by the From:
    # domain) on our own receiver's verdict — an automated address such as
    # no-reply@sns.amazonaws.com is every AWS customer's, so the address alone
    # proves nothing; the binding is the agent's decision about some of its mail.
    sender_address = models.CharField(max_length=254, blank=True, default="", db_default="")
    # A Python regex (`re.search`, case-sensitive) narrowing the sender's mail to
    # what is actually this trigger's. Blank matches any subject.
    subject_pattern = models.CharField(max_length=300, blank=True, default="", db_default="")
    # mailbox only: the agent's own address whose new mail starts it, lowercase, and the
    # most turns it may start in 24 hours. Mail over that waits (`MailboxArrival`).
    mailbox_address = models.CharField(max_length=320, blank=True, default="", db_default="")
    daily_limit = models.PositiveIntegerField(default=5, db_default=5)
    # "" = the agent's routing decides (bounded by the creator); manual | auto. Auto
    # holds only while the creator is an agent admin (turn_mode.trigger_posture).
    turn_mode = models.CharField(max_length=8, blank=True, default="", db_default="")
    # inbound_mail only: after a turn on a mail thread finishes, a further message on
    # it waits this long before it starts another turn, and that turn carries every
    # message since (apps/harness/mail_coalesce.py). 0 = no wait. CloudWatch re-fires
    # every evaluation period; without it one incident was six full turns.
    mail_quiet_minutes = models.PositiveIntegerField(
        default=30, db_default=30,
        help_text="inbound_mail: minutes a thread stays quiet after a turn on it finishes "
        "before further mail on it starts another turn (0 = immediately).")
    # A ONE-OFF: set, and the schedule fires exactly once, at this instant, then
    # disables itself. `cron` is still stored — derived from this in `timezone`
    # (schedule_services.one_off_cron) — so a runner that predates the field keeps
    # firing it correctly; `fire_after` is pinned just before this instant so the
    # derived cron's yearly repeats can never come due. Null = recurring.
    run_once_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Fire once at this instant, then disable. Null for a recurring schedule.",
    )
    timezone = models.CharField(max_length=64, default="UTC", help_text="IANA tz, e.g. America/New_York")
    enabled = models.BooleanField(default=True, help_text="Pause without deleting.")
    # Paused until this instant, then back on its own timing with nobody touching it: no slot
    # before it is ever owed (`schedule_turns.fire_after_of`). A repeating schedule's only.
    paused_until = models.DateTimeField(null=True, blank=True)
    routing = models.CharField(max_length=15, choices=Turn.ROUTING_CHOICES, default=Turn.PREFER_LOCAL)
    grace_minutes = models.PositiveIntegerField(
        default=120,
        help_text="How long an unattended fired turn may run before it is released as "
        "MISSED. Bounds an abandoned session that would otherwise occupy a runner "
        "indefinitely.",
    )
    always_run = models.BooleanField(
        default=False,
        help_text="Run a slot however late it is claimed. Off: a slot not claimed "
        "within LATE_SLOT_WINDOW_MINUTES of its time is skipped as MISSED, so a "
        "laptop reopened after a day away does not fire every schedule at once.",
    )
    # A slot that comes due while the last run is still at work (executing, carried on after a cut,
    # being moved, or waiting to be woken) starts nothing: that run is let finish (up to
    # `grace_minutes`) instead of being superseded. For work that a run picks up from where the
    # last one left it, where cutting one off loses what it was doing.
    finish_first = models.BooleanField(default=False, db_default=False)
    # Whether each run's session closes itself (`canopy_sessions/close_policy.py`): True once its agent says it
    # finished, in manual mode too; False only when a person closes it; None as canopy decides for any session.
    # A cron trigger's that runs an agent: a plain job opens no session, and mail's conversation is its sender's.
    close_when_finished = models.BooleanField(null=True, blank=True)
    # A new run closes the sessions of the earlier ones that are over (`canopy_sessions/schedule_takeover.py`). One
    # still going is taken over and closed whatever this says.
    close_previous = models.BooleanField(default=False, db_default=False)
    notify = models.JSONField(
        default=_default_notify, blank=True,
        help_text='Channel ids resolved through the notify registry, e.g. ["inbox"].',
    )
    # Each run may post one result to the chat this was set up in (`canopy_sessions/schedule_results.py`).
    # The chat is the one of the turn that created it, worked out by the server; an edit by anybody but its
    # person ends it. True with no chat: the chat was deleted.
    report_to_chat = models.BooleanField(default=False, db_default=False)
    report_session = models.ForeignKey("canopy_sessions.Session", null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")
    # The agent CLI its turns run on (`clis.refusal` checks it is one the agent is
    # set up for); "" = the agent's default, as for any turn that names none.
    cli = models.CharField(max_length=32, blank=True, default="", db_default="")
    last_slot = models.DateTimeField(
        null=True, blank=True,
        help_text="Newest slot fired. The supersede + no-backfill anchor.",
    )
    # The newest slot that was used up and started nothing for a reason that stood then (nothing to do, or the
    # creator's right was gone). Equal to `last_slot`: no start was lost at it.
    excused_slot = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["agent", "enabled"])]
        constraints = [
            models.UniqueConstraint(fields=["agent", "name"], name="uniq_agent_schedule_name"),
            models.UniqueConstraint(fields=["agent", "mailbox_address"], condition=models.Q(kind="mailbox"),
                                    name="uniq_agent_mailbox_trigger"),
            # A cron trigger has a cron and no sender; a mail trigger the reverse.
            models.CheckConstraint(
                condition=(
                    (models.Q(kind="cron") & ~models.Q(cron="") & models.Q(sender_address="")
                     & models.Q(mailbox_address=""))
                    | (models.Q(kind="inbound_mail") & models.Q(cron="")
                       & ~models.Q(sender_address="") & models.Q(mailbox_address=""))
                    | (models.Q(kind="mailbox") & models.Q(cron="") & models.Q(sender_address="")
                       & ~models.Q(mailbox_address=""))
                ),
                name="agent_trigger_kind_shape",
            ),
            # Both or neither, and only a cron trigger runs one.
            models.CheckConstraint(
                condition=(
                    models.Q(job="", job_repo="")
                    | (~models.Q(job="") & ~models.Q(job_repo="") & models.Q(kind="cron"))
                ),
                name="agent_trigger_job_shape",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{'sched' if self.kind == self.CRON else 'trigger'}:{self.agent.slug}:{self.name}"

    @property
    def agent_slug(self) -> str:
        return self.agent.slug


class MailboxArrival(models.Model):
    """One message that reached a `mailbox` trigger's address, until a turn has dealt with it
    (`apps/harness/mailbox_trigger.py`). `turn` null: it waits for one. Which thread, never who
    wrote it or what it says."""

    trigger = models.ForeignKey(AgentSchedule, on_delete=models.CASCADE, related_name="arrivals")
    # The message, as the mail app names it: a redelivery is no new arrival.
    key = models.CharField(max_length=200)
    thread_id = models.CharField(max_length=64, db_index=True)
    turn = models.ForeignKey(Turn, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # How many turns were started with it. One that failed gives it back (`take_back`).
    attempts = models.PositiveSmallIntegerField(default=0)
    arrived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["arrived_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["trigger", "key"], name="uniq_mailbox_arrival")]
