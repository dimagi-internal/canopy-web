"""Alert source `mailbox_waiting`: mail to an agent's address that started no turn, or whose turns
ended without dealing with it (`apps/harness/mailbox_trigger.py`).

The mail is in the mailbox either way; what would be lost is anybody knowing. Three reasons: the
trigger's daily limit is used up (the mail goes to the next turn, up to a day later), the turns
that had it failed, were cancelled or were refused, or its turn was due long ago and never started. It counts, and never names a sender or a
subject. It closes by itself when a turn takes the mail, the mail goes to Spam or Trash, or the
trigger is switched off. A trigger that may not fire at all is `trigger_stopped`'s.
"""
from __future__ import annotations

from apps.attention.alerts import DISMISS, Action, Raise

from .. import mailbox_trigger, triggers
from ..models import AgentSchedule
from .trigger import triggers_path

KIND = "mailbox_waiting"
SEVERITY = "action"
HANDLER = "agent"
PERSON_WITHOUT_STEWARD = True
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("triggers", DISMISS.id)


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    for trigger in (AgentSchedule.objects.filter(kind=AgentSchedule.MAILBOX, enabled=True, arrivals__turn__isnull=True,
                                                 arrivals__isnull=False)
                    .select_related("agent", "agent__owner", "created_by").distinct()):
        if triggers.refusal(trigger) is not None:
            continue
        stuck = trigger.arrivals.filter(turn__isnull=True, attempts__gte=mailbox_trigger.TRIES).exists()
        full = mailbox_trigger.started_today(trigger, now) >= trigger.daily_limit
        if not stuck and not full and not mailbox_trigger.late(trigger, now):
            continue
        agent, address = trigger.agent, trigger.mailbox_address
        body = (f"{agent.name} was started for it and did not finish. Read the mail yourself, or look at why its last "
                "run ended." if stuck else
                f"{agent.name} has already been started {trigger.daily_limit} times in 24 hours for mail to this "
                "address, which is its limit. The mail is kept, and goes to the next run. If it is real mail, raise "
                "the limit; if it is junk, move it to Spam." if full else
                f"{agent.name} should have been started for it by now, and was not. The mail is kept. Read it "
                "yourself, and tell whoever looks after canopy.")
        out.append(Raise(
            subject_key=f"trigger:{trigger.pk}", workspace=agent.workspace_id,
            title=f"Mail to {address} is waiting", body=body, url=triggers_path(agent.workspace_id, agent.slug),
            scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"),
            fingerprint="undone" if stuck else "limit" if full else "late"))
    return out


def _trigger_of(alert):
    pk = alert.subject_key.rpartition(":")[2]
    if not pk.isdecimal():
        return None
    return (AgentSchedule.objects.select_related("agent")
            .filter(pk=int(pk), agent__workspace_id=alert.workspace_id).first())


def default_person(alert):
    trigger = _trigger_of(alert)
    return trigger.agent.owner if trigger is not None else None


def actions(alert, user) -> list[Action]:
    trigger = _trigger_of(alert) if getattr(user, "is_authenticated", False) else None
    if trigger is None or triggers.may_set_up(user, trigger.agent, kind=trigger.kind) is not None:
        return []
    return [Action("triggers", "Open it", True, href=alert.url or triggers_path(alert.workspace_id, trigger.agent.slug)),
            DISMISS]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"mailbox_waiting has no handler for {action_id!r}")
