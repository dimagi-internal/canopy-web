"""Agent models: rotation campaigns (docs/architecture/vault-crypto.md § Rotation campaigns).

A campaign is one admin's decision to give a set of vaults (and, optionally, sensitive
conversations) a fresh key: for an algorithm move, or for any other reason (a compromise,
a person who left). It names the policy the new copies may be written with, a mode, and
optionally a deadline. Every vault or conversation it covers is one `RotationItem`, which
records where that one stands, who it waits for, whom its rotation left out and what has
to be reissued after it. The rules are `credentials/rotation_campaigns.py`.
"""

import uuid

from django.conf import settings
from django.db import models


class RotationCampaign(models.Model):
    WHEN_READY, IMMEDIATE = "when_ready", "immediate"
    MODE_CHOICES = [(WHEN_READY, "When every holder is ready"), (IMMEDIATE, "Now, leaving out who cannot follow")]
    ACTIVE, FINISHED, CANCELLED = "active", "finished", "cancelled"
    STATUS_CHOICES = [(ACTIVE, "Active"), (FINISHED, "Finished"), (CANCELLED, "Cancelled")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reason = models.CharField(max_length=300)
    mode = models.CharField(max_length=12, choices=MODE_CHOICES)
    #: `{"kem": {principal: [alg, …]}}`: what the new copies may be wrapped with.
    target_policy = models.JSONField(default=dict)
    #: `{"vaults": "all" | [vault id, …], "conversations": "none" | "all" | [session id, …]}`,
    #: as asked; the items are what it resolved to when the campaign started.
    scope = models.JSONField(default=dict)
    #: A `when_ready` campaign turns `immediate` here, for every item not done yet.
    deadline = models.DateTimeField(null=True, blank=True)
    escalated_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=ACTIVE, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"rotation campaign {self.pk} ({self.mode}, {self.status})"


class RotationItem(models.Model):
    """One vault or one conversation in a campaign."""

    VAULT, CONVERSATION = "vault", "conversation"
    KIND_CHOICES = [(VAULT, "Vault"), (CONVERSATION, "Conversation")]
    WAITING, READY, ROTATING, DONE, FAILED = "waiting", "ready", "rotating", "done", "failed"
    STATE_CHOICES = [(WAITING, "Waiting for holders"), (READY, "Ready"), (ROTATING, "Rotating"),
                     (DONE, "Done"), (FAILED, "Failed")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(RotationCampaign, on_delete=models.CASCADE, related_name="items")
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    vault = models.ForeignKey("agents.Vault", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="rotation_items")
    session = models.ForeignKey("canopy_sessions.Session", on_delete=models.CASCADE, null=True, blank=True,
                                related_name="rotation_items")
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=WAITING, db_index=True)
    #: The rotation must happen before anything new is written under the old key: set at
    #: once by an `immediate` campaign, at the deadline by a `when_ready` one.
    required = models.BooleanField(default=False)
    escalated = models.BooleanField(default=False)
    #: The key version when the campaign started (a vault's kv, a conversation's key
    #: version) and the one its rotation made.
    start_version = models.PositiveIntegerField(default=0)
    done_version = models.PositiveIntegerField(default=0)
    #: `[{kind, target, label, reason, detail}]`: current holders with no usable key of an
    #: allowed algorithm, and why.
    lacking = models.JSONField(default=list, blank=True)
    #: `[{kind, target, label, reason, detail, restore}]`: holders the rotation left out.
    dropped = models.JSONField(default=list, blank=True)
    #: `[{kind, name, action, status, detail, task}]`: secrets whose plaintext predates the
    #: rotation and must be replaced (`rotation_campaigns.reissue`).
    reissue = models.JSONField(default=list, blank=True)
    #: Names of values the vault still holds sealed under an algorithm the policy leaves out,
    #: which a keeper re-seals (`accounts.keeper_work`).
    reseal = models.JSONField(default=list, blank=True)
    #: What runs it: "keeper:<runner>", "browser:<email>", "cli:<email>".
    claimed_by = models.CharField(max_length=200, blank=True, default="")
    claimed_at = models.DateTimeField(null=True, blank=True)
    executed_by = models.CharField(max_length=200, blank=True, default="")
    error = models.CharField(max_length=500, blank=True, default="")
    #: The post-rotation steps (drops recorded and announced, reissue, reseal) ran.
    settled = models.BooleanField(default=False)
    note = models.CharField(max_length=300, blank=True, default="")
    checked_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "vault"], name="one_rotation_item_per_vault",
                                    condition=models.Q(vault__isnull=False)),
            models.UniqueConstraint(fields=["campaign", "session"], name="one_rotation_item_per_session",
                                    condition=models.Q(session__isnull=False)),
            models.CheckConstraint(condition=(models.Q(kind="vault", vault__isnull=False, session__isnull=True)
                                              | models.Q(kind="conversation", vault__isnull=True,
                                                         session__isnull=False)),
                                   name="rotation_item_names_one_thing"),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.vault_id or self.session_id}: {self.state}"
