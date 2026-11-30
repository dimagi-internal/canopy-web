"""A workspace's admission rules, as its admins manage them.

Every change is written to the workspace event log with who made it, because a
rule decides which turns never run.
"""
from __future__ import annotations

import logging

from django.core.exceptions import ValidationError

from apps.agents.published_profiles import is_read_mode

from .models import AdmissionRule, AdmissionSettings

logger = logging.getLogger(__name__)

#: A rule's channel in a person's words: the run-trigger words of `docs/ui-vocabulary.md`,
#: the same as the frontend's `ruleSourceLabel` (`frontend/src/lib/vocabulary.ts`). A rule
#: can tell ace-web from other API callers, so it says which.
_ORIGIN = {
    "api": "API", "ace_web": "API (ace-web)", "canopy_web_chat": "Web",
    "canopy_scheduler": "Schedule", "email": "Email", "slack": "Slack",
    "local": "Local", "site_message": "Site",
}
_PRINCIPAL = {
    AdmissionRule.MEMBER: "from a member",
    AdmissionRule.CONTACT: "from a contact",
    AdmissionRule.AGENT: "from another agent",
    AdmissionRule.SYSTEM: "from canopy itself",
}
_RUNNER = dict(AdmissionRule.RUNNER_KIND_CHOICES)

#: The fields a create or update writes, beside `agent`.
_FIELDS = ("origin", "principal", "sender", "access", "capability", "turn_mode", "runner_kind",
           "reach", "wait_hours", "kind", "max_turns", "action", "reason", "notify_sender",
           "notify_owner", "enabled")


def summary(rule: AdmissionRule) -> str:
    """One readable line: "Email from a contact, confined, manual, on a Cloud runner"."""
    parts = [f"{_ORIGIN.get(rule.origin, rule.origin)}" if rule.origin else "Any turn"]
    if rule.principal:
        parts.append(_PRINCIPAL.get(rule.principal, rule.principal))
    if rule.sender == AdmissionRule.BLOCKED:
        parts.append("from a blocked sender")
    if rule.agent_id:
        parts.append(f"to {rule.agent.slug}")
    extra = []
    if rule.access == AdmissionRule.NONE:
        extra.append("offered nothing")
    elif rule.access:
        extra.append(rule.access)
    if rule.capability:
        extra.append("read mode" if is_read_mode(rule.capability) else f"host site {rule.capability}")
    if rule.turn_mode:
        extra.append(rule.turn_mode)
    if rule.runner_kind:
        extra.append(f"on a {_RUNNER.get(rule.runner_kind, rule.runner_kind)} runner")
    if rule.reach == AdmissionRule.PAUSED:
        extra.append("every runner that could take it paused indefinitely")
    elif rule.reach == AdmissionRule.OFFLINE:
        extra.append(f"no runner that could take it reachable for {rule.wait_hours}h")
    if rule.kind == AdmissionRule.AGENT_DAILY_TURNS:
        extra.append(f"past {rule.max_turns} turns by the agent in 24 hours")
    text = " ".join(parts)
    return f"{text}, {', '.join(extra)}" if extra else text


def rule_out(rule: AdmissionRule) -> dict:
    return {
        "id": rule.pk,
        "workspace": rule.workspace_id,
        "agent": rule.agent.slug if rule.agent_id else "",
        **{f: getattr(rule, f) for f in _FIELDS},
        "summary": summary(rule),
        "seeded": bool(rule.seed_key),
        "refusal": rule.is_refusal,
        "fired_count": rule.fired_count,
        "last_fired_at": rule.last_fired_at,
        "created_by": rule.created_by.email if rule.created_by_id else "",
        "updated_at": rule.updated_at,
    }


_ACCESS_LABELS = {AdmissionRule.CONFINED: "Confined: answered in read mode or from a host site"}


def choices() -> dict:
    def pairs(items):
        return [{"value": v, "label": label} for v, label in items]

    return {
        "origins": pairs(AdmissionRule.ORIGIN_CHOICES),
        "principals": pairs(AdmissionRule.PRINCIPAL_CHOICES),
        "senders": pairs(AdmissionRule.SENDER_CHOICES),
        # The stored choice's own label stays: changing it would be a migration for a word.
        "access": [{**row, "label": _ACCESS_LABELS.get(row["value"], row["label"])}
                   for row in pairs(AdmissionRule.ACCESS_CHOICES)],
        "turn_modes": pairs(AdmissionRule.TURN_MODE_CHOICES),
        "runner_kinds": pairs(AdmissionRule.RUNNER_KIND_CHOICES),
        "reaches": pairs(AdmissionRule.REACH_CHOICES),
        "kinds": pairs(AdmissionRule.KIND_CHOICES),
        "actions": pairs(AdmissionRule.ACTION_CHOICES),
    }


def policy_for(workspace, *, can_manage: bool) -> dict:
    rules = AdmissionRule.objects.filter(workspace=workspace).select_related("agent", "created_by")
    return {
        "workspace": workspace.slug,
        "can_manage": can_manage,
        "sender_notices_enabled": AdmissionSettings.sender_notices_on(workspace.pk),
        "rules": [rule_out(r) for r in rules],
        "choices": choices(),
    }


def _agent(workspace, slug: str):
    if not slug:
        return None
    from apps.agents.models import Agent

    agent = Agent.objects.filter(slug=slug, workspace=workspace).first()
    if agent is None:
        raise ValueError(f"no agent '{slug}' in this workspace")
    return agent


def _save(rule: AdmissionRule) -> AdmissionRule:
    try:
        rule.save()
    except ValidationError as exc:
        raise ValueError("; ".join(exc.messages)) from exc
    return rule


def create_rule(workspace, data: dict, *, user) -> AdmissionRule:
    rule = AdmissionRule(workspace=workspace, agent=_agent(workspace, data.get("agent", "")),
                         created_by=user, **{f: data[f] for f in _FIELDS if f in data})
    _save(rule)
    _log(workspace, user, "admission.rule_created", rule)
    return rule


def update_rule(workspace, rule_id: int, data: dict, *, user) -> AdmissionRule:
    """A partial update: only the fields present in `data` change."""
    rule = AdmissionRule.objects.filter(pk=rule_id, workspace=workspace).select_related("agent").first()
    if rule is None:
        raise LookupError(rule_id)
    before = summary(rule)
    if "agent" in data:
        rule.agent = _agent(workspace, data["agent"])
    for f in _FIELDS:
        if f in data:
            setattr(rule, f, data[f])
    if not rule.kind:
        # Only a rule with a kind counts anything; a patch can send no null.
        rule.max_turns = None
    _save(rule)
    _log(workspace, user, "admission.rule_updated", rule, before=before)
    return rule


def delete_rule(workspace, rule_id: int, *, user) -> None:
    rule = AdmissionRule.objects.filter(pk=rule_id, workspace=workspace).select_related("agent").first()
    if rule is None:
        raise LookupError(rule_id)
    _log(workspace, user, "admission.rule_deleted", rule)
    rule.delete()


def _log(workspace, user, kind: str, rule: AdmissionRule, *, before: str = "") -> None:
    """Best-effort: a log write must never fail the change it records."""
    verb = {"admission.rule_created": "added", "admission.rule_updated": "changed",
            "admission.rule_deleted": "removed"}[kind]
    state = "" if rule.enabled else " (disabled)"
    text = f"{user.email} {verb} an admission rule: {rule.action} {summary(rule)}{state}"
    if before:
        text += f" (was: {before})"
    try:
        from apps.events.services import record

        record([{
            "source": "admission", "kind": kind, "level": "info", "summary": text[:500],
            "payload": {"rule_id": rule.pk, "user_id": user.pk, "rule": summary(rule),
                        "action": rule.action, "enabled": rule.enabled, "before": before},
        }], workspace=workspace)
    except Exception:  # noqa: BLE001
        logger.exception("admission: could not record %s for rule %s", kind, rule.pk)


def set_sender_notices(workspace, enabled: bool, *, user) -> bool:
    """Switch the workspace's automatic replies to senders on or off. Logged,
    because it decides whether canopy sends mail as this workspace's agents."""
    row, _ = AdmissionSettings.objects.get_or_create(workspace=workspace)
    before = row.sender_notices_enabled
    row.sender_notices_enabled, row.updated_by = enabled, user
    row.save()
    if before != enabled:
        try:
            from apps.events.services import record

            record([{
                "source": "admission", "kind": "admission.sender_notices", "level": "info",
                "summary": f"{user.email} turned automatic replies to rejected senders "
                           f"{'on' if enabled else 'off'}",
                "payload": {"enabled": enabled, "user_id": user.pk},
            }], workspace=workspace)
        except Exception:  # noqa: BLE001
            logger.exception("admission: could not record the sender-notice switch")
    return enabled
