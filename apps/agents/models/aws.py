"""Agent models: an agent's request for a fenced AWS role, and the grant a person's yes makes it.

The rules are `apps/agents/api_aws.py`'s module docstring; this row is the record of one ask.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone

from .agent import Agent


class AgentAwsRoleRequest(models.Model):
    """An agent asking for a fenced AWS role (`settings.CANOPY_AWS_ROLE_AGENTS`) for a while.

    It is filed with an approval request of kind `agent.aws_role` (`approval`). A workspace owner
    of the agent's workspace, or a canopy superuser, approves it on the approval's page with a
    passkey; approving makes it a grant that lasts `minutes` from then (`expires_at`). Until
    then, or once it is declined, withdrawn, expired or revoked, `aws-credentials` refuses the
    role to the agent.

    The request and its grant belong to the one conversation that asked (`asked_from`, `session`, `turn`;
    `apps/agents/aws_askers.py`), worked out from its login: no other conversation of the agent may use it."""

    #: Who a request belongs to. "" is one filed before this was recorded: it is nobody's.
    CONVERSATION, PERSON = "conversation", "person"
    PENDING, APPROVED, DECLINED, CANCELLED, EXPIRED, REVOKED = (
        "pending", "approved", "declined", "cancelled", "expired", "revoked")
    STATUSES = (PENDING, APPROVED, DECLINED, CANCELLED, EXPIRED, REVOKED)
    #: How the keys reach the agent. `custodial`: canopy-web assumes the role with its own task
    #: role (`aws-credentials`). `sealed`: the approver's browser opens the role's sealed key
    #: (`AwsSealedKey`), makes the session itself and seals it to the agent's machines
    #: (`sealed_session`); canopy-web never holds a usable key (`apps/agents/aws_sealed.py`).
    CUSTODIAL, SEALED = "custodial", "sealed"
    DELIVERIES = (CUSTODIAL, SEALED)

    DEFAULT_MINUTES = 60
    MIN_MINUTES = 15  # STS's shortest session: a grant that ends sooner could not be vended in full
    MAX_MINUTES = 8 * 60
    #: How long one set of keys lasts at most: an hour, or two when the request says the work is long-running.
    KEYS_MINUTES, LONG_KEYS_MINUTES = 60, 120

    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="aws_role_requests")
    role = models.CharField(max_length=64)
    reason = models.TextField()
    minutes = models.PositiveIntegerField(default=DEFAULT_MINUTES)
    status = models.CharField(max_length=12, default=PENDING, db_index=True)
    #: The person who asked for the agent; null when the agent's own login asked.
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    asked_from = models.CharField(max_length=16, blank=True, default="", db_default="")
    #: The conversation that asked, when it was known then, and the turn it asked in.
    session = models.ForeignKey("canopy_sessions.Session", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    turn = models.ForeignKey("harness.Turn", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    approval = models.OneToOneField("approvals.ApprovalRequest", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="aws_role_request")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    #: When the grant ends: `approved_at + minutes`. Null until approved.
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    delivery = models.CharField(max_length=10, default=CUSTODIAL)
    #: The asker said one step of the work runs past an hour, so each set of keys may last `LONG_KEYS_MINUTES`. The
    #: approver reads it (`kinds/agent_aws_role.py`); only a sealed grant may have it.
    long_running = models.BooleanField(default=False, db_default=False)
    #: The AWS calls its keys are held to, made from the actions the request named (`aws_limits.limits_for`): the approver
    #: reads them, and every set of keys carries them as an STS session policy. [] is none named: the whole role.
    limits = models.JSONField(default=list, blank=True, db_default=[])
    #: A sealed grant's AWS session (`zks1`, sealed in the approver's browser to the agent's
    #: machines, binding `aws_sealed.session_binding`): ciphertext canopy-web cannot open.
    sealed_session = models.TextField(blank=True, default="")
    #: When that session's keys end (AWS's `Expiration`), as the approver's browser reported it.
    sealed_session_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["agent", "role", "status"])]

    @property
    def keys_minutes(self) -> int:
        return self.LONG_KEYS_MINUTES if self.long_running else self.KEYS_MINUTES

    def is_live(self, now=None) -> bool:
        """An approved grant that has not ended and was not revoked."""
        now = now or timezone.now()
        return (self.status == self.APPROVED and self.revoked_at is None
                and self.expires_at is not None and self.expires_at > now)

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.agent_id}:{self.role} ({self.status})"


class AwsSealedKey(models.Model):
    """A labs role's OWN AWS access key, sealed in a person's browser (`zks1`) so canopy-web
    stores only ciphertext it cannot open (`apps/agents/aws_sealed.py`).

    `agent` null: the key a fenced role's APPROVERS hold, sealed to their vault keys; an
    approver's browser opens it on a passkey touch, makes one session and seals that to the
    agent's machines. `agent` set: the key for an agent STANDING for the role
    (`settings.CANOPY_AWS_ROLE_AGENTS`), sealed to the machines that run it, which open it
    and make their own sessions. The key's IAM user may assume only its role."""

    role = models.CharField(max_length=64)
    agent = models.ForeignKey(Agent, null=True, blank=True, on_delete=models.CASCADE,
                              related_name="aws_sealed_keys")
    #: The key's id: not secret, shown so a person can match the key to its IAM user.
    access_key_id = models.CharField(max_length=32)
    value_zk = models.TextField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["role", "agent_id"]
        constraints = [
            models.UniqueConstraint(fields=["role"], condition=models.Q(agent__isnull=True),
                                    name="aws_sealed_key_one_for_approvers"),
            models.UniqueConstraint(fields=["role", "agent"], condition=models.Q(agent__isnull=False),
                                    name="aws_sealed_key_one_per_agent"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.role}@{self.agent_id or 'approvers'}"
