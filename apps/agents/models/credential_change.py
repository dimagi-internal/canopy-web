"""Agent models: a request to set or delete named values in an agent's own vault, and its outcome.

The rules are `apps/agents/credentials/credential_changes.py`'s module docstring; this row is the
record of one ask. It never holds a secret in plaintext: a value is sealed to the agent's readers
when the request is filed (`sealed`, `zks1`), and that ciphertext is dropped when the request closes.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models

from .agent import Agent


class AgentCredentialChange(models.Model):
    """An agent (or someone who may steer it) asking to set or delete named values in its own vault.

    Filed with an approval request of kind `agent.credential_change` (`approval`), which someone who
    manages the agent's vault approves on its page with a passkey. Approving writes exactly the
    names it sets, as the approver's browser encrypted them under the vault key from `sealed`
    (`zk1`), and removes exactly its deletes, as the approver."""

    PENDING, APPLIED, FAILED, DECLINED, CANCELLED, EXPIRED = (
        "pending", "applied", "failed", "declined", "cancelled", "expired")
    STATUSES = (PENDING, APPLIED, FAILED, DECLINED, CANCELLED, EXPIRED)

    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="credential_changes")
    reason = models.TextField()
    #: What is asked, one entry per name, never a secret value: `{name, action ("set" | "delete"),
    #: existed (set when filed), length, fingerprint, value (only for a name filed as non-secret config)}`.
    changes = models.JSONField(default=list)
    #: `{name: zks1 value}`: each value to set, sealed to the agent's readers at `kv` when filed.
    #: Ciphertext canopy-web cannot open; emptied when the request closes, whatever the outcome.
    sealed = models.JSONField(default=dict, blank=True)
    #: The agent's vault key version the values were sealed at.
    kv = models.PositiveIntegerField(default=0)
    #: The change as a digest (agent, names, actions, value fingerprints): asking again for the same
    #: change while one is pending returns that one.
    digest = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=12, default=PENDING, db_index=True)
    #: The person who asked for the agent; null when the agent's own login asked.
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    approval = models.OneToOneField("approvals.ApprovalRequest", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="credential_change")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    #: Why approving did not apply it (`failed`), shown to whoever asked.
    error = models.TextField(blank=True, default="")
    #: What canopy-web filed it for, when it filed it itself ("" for an agent's own ask):
    #: `canopy_login` (the agent's first login) or `pat_rotation` (a new login replacing the old).
    purpose = models.CharField(max_length=24, blank=True, default="")
    #: The login token canopy-web minted for this request (its value is what `sealed` holds): applying
    #: it retires the old login after the overlap; closing it unapplied revokes this one.
    minted_token = models.ForeignKey("tokens.PersonalToken", null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["agent", "status"])]

    def names(self, action: str | None = None) -> list[str]:
        return [c["name"] for c in self.changes or [] if action is None or c.get("action") == action]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.agent_id}: {', '.join(self.names())} ({self.status})"
