"""What a cloud runner's machine was doing, minute by minute. Framework tier."""
from __future__ import annotations

from django.db import models

from .runner import Runner


class MachineSample(models.Model):
    """One minute of a CLOUD runner's machine, measured on the box
    (`runner/ec2/cloud_runner.py` § the machine, minute by minute) and kept for
    `machine_samples.KEEP_DAYS`. Numbers and program names only, never content.

    The machine's own facts (memory, processor, disk) are the whole box's; the turn facts
    are this runner's alone. Two runners of different organisations can share a box, each
    with its own rows. A fact the box could not read is NULL, never 0."""

    runner = models.ForeignKey(Runner, on_delete=models.CASCADE, related_name="machine_samples")
    at = models.DateTimeField()

    mem_total_mb = models.PositiveIntegerField(null=True)
    mem_available_mb = models.PositiveIntegerField(null=True)
    #: The least there was in the minute (read every few seconds).
    mem_available_min_mb = models.PositiveIntegerField(null=True)
    swap_used_mb = models.PositiveIntegerField(null=True)
    cpus = models.PositiveSmallIntegerField(null=True)
    cpu_pct = models.FloatField(null=True)
    load1 = models.FloatField(null=True)
    disk_total_mb = models.PositiveIntegerField(null=True)
    disk_free_mb = models.PositiveIntegerField(null=True)
    #: The share of the last minute in which something waited for the processor, memory or
    #: disk (Linux pressure stall, `some avg60`).
    cpu_wait_pct = models.FloatField(null=True)
    memory_wait_pct = models.FloatField(null=True)
    io_wait_pct = models.FloatField(null=True)
    #: Processes the kernel killed for lack of memory since the sample before.
    oom_kills = models.PositiveIntegerField(null=True)

    turns = models.PositiveSmallIntegerField(default=0)
    turn_cap = models.PositiveSmallIntegerField(null=True)
    #: Why the runner was not asking for work (`claim_gate`'s reason); "" while it was.
    not_claiming = models.CharField(max_length=32, blank=True, default="")
    #: What this runner's turns held together, and each: [[turn id, MB], ...].
    turns_mb = models.PositiveIntegerField(null=True)
    turn_memory = models.JSONField(default=list, blank=True)
    #: The largest programs of the runner's own user that no turn holds: [[name, MB], ...].
    outside_turns = models.JSONField(default=list, blank=True)
    #: Where the disk's space is, by agent and session (`machine_disk`): about every half hour,
    #: on the first sample after the box measured it. NULL on every other.
    disk_use = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            # A box sends a sample again when it never heard the answer.
            models.UniqueConstraint(fields=["runner", "at"], name="machinesample_runner_at_uniq"),
        ]
        indexes = [
            models.Index(fields=["at"], name="machinesample_at_idx"),
            models.Index(fields=["runner", "-at"], name="machinesample_disk_use_idx",
                         condition=models.Q(disk_use__isnull=False)),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.runner_id} @ {self.at:%Y-%m-%d %H:%M}"
