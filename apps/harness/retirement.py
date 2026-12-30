"""Retiring a runner: the one place a runner stops being reachable, and the sweep that keeps
every retired runner that way.

A retired runner's machine is gone (a fleet member whose instance left its group, a box
`down.sh` deleted) or decommissioned by a person. What it could reach must go with it:
vault copies of its keys, its attachment to the vaults that serve it, its place in agents'
and workspaces' runner orders, its access tokens and its turns' logins. Left behind, each of
those is listed as if the machine were still there (a vault's Machines tab counted every
fleet member ever made) and, worse, can be handed on.

So there is ONE `retire` (every path that retires a runner calls it: the retire route,
`fleets._retire_gone`, a computer's runner) and ONE list of what it does to every table that
points at a runner or a runner's device key (`RULES`). `tests/test_runner_retirement.py`
fails for a table that points at either and is not in `RULES`, so a table added later is
decided, never forgotten. And `sweep` (on the off-request clock) applies the same removals
to every retired runner, so whatever a path ever left (or a path added later forgets) goes
within minutes.

What is kept: the runner's identity (device keys, its credential list, admins, flags,
enrollments), so `unretire` can bring it back, and history (reads, alerts, usage, handoffs).
A retired runner signs in as nothing anyway (`runner_auth`, every runner route 404s it).
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from apps.common import ticks

from .models import (
    Runner,
    RunnerAccessToken,
    RunnerAssignment,
    Turn,
    TurnAgentToken,
    WorkspaceRunnerOrder,
)
from .routing import EXECUTING

logger = logging.getLogger(__name__)

#: Live access or routing: removed when the runner retires.
DELETE = "delete"
#: Work on it: a turn pinned to it, or a transfer waiting to move a session onto it, is
#: cancelled; a turn it was running, requeued by the caller that knows its machine is gone
#: (`requeue_executing`).
WORK = "work"
#: Its identity (`unretire` keeps it), or a record of what happened.
KEEP = "keep"

#: Every foreign key to `Runner` or `RunnerDeviceKey`, as `app_label.Model.field`, and what
#: retiring the runner does to the rows that point at it.
RULES: dict[str, str] = {
    # What it could reach, or be routed: gone.
    "harness.RunnerAssignment.runner": DELETE,
    "harness.WorkspaceRunnerOrder.runner": DELETE,
    "agents.VaultAttachment.runner": DELETE,
    "agents.VaultKeyWrap.device_key": DELETE,
    "agents.AgentVaultWrap.device_key": DELETE,
    "agents.VaultKeeperRefusal.runner": DELETE,
    "harness.RunnerAccessToken.runner": DELETE,
    "harness.RunnerAccessToken.device_key": DELETE,
    "harness.TurnAgentToken.runner": DELETE,
    "harness.MachineAgentToken.runner": DELETE,
    "harness.MachineAgentToken.device_key": DELETE,
    # Work: a turn pinned to it is cancelled, as is a transfer waiting to move a session onto
    # it (kept, as the record of the request).
    "canopy_sessions.TransferRequest.to_runner": WORK,
    "harness.Turn.pinned_runner": WORK,
    "harness.Turn.claimed_by": WORK,
    # Identity, so `unretire` brings back the same runner.
    "harness.RunnerDeviceKey.runner": KEEP,
    "harness.RunnerCredential.runner": KEEP,
    "harness.RunnerLogin.runner": KEEP,
    "harness.RunnerAdmin.runner": KEEP,
    "harness.RunnerFlag.runner": KEEP,
    "harness.RunnerEnrollment.runner": KEEP,
    "harness.RunnerSlashCommands.runner": KEEP,
    "harness.PrivateRunner.runner": KEEP,
    "local_apps.LocalAppInstallation.runner": KEEP,
    # History: what happened, and to whom.
    "agents.AgentCredentialRead.runner": KEEP,
    "agents.AgentCredentialAlert.runner": KEEP,
    "agents.AgentGoogleMint.runner": KEEP,
    # A value made for an agent and sealed to this box: a retired box cannot prove itself, so it
    # is never stored, and the mint expiry sweep undoes it within 15 min (agent_mints).
    "agents.AgentVaultMint.device_key": KEEP,
    "harness.RunnerCredentialRead.runner": KEEP,
    "harness.RunnerCredentialRead.device_key": KEEP,
    "harness.RunnerLeave.runner": KEEP,
    "harness.RunnerLeave.to_runner": KEEP,
    "harness.RunnerDrill.runner": KEEP,
    "harness.MachineSample.runner": KEEP,  # pruned by age (`machine_samples.prune`)
    "harness.RunnerProjectRequest.runner": KEEP,
    "harness.TaskComputer.runner": KEEP,  # it waits for nothing now; the card says so (`task_computers`)
    "harness.RunnerMint.runner": KEEP,
    "harness.SignInRequest.runner": KEEP,
    "harness.RunnerInvitation.runner": KEEP,
    "harness.RunnerPairing.runner": KEEP,
    "harness.RunnerPairing.reconnect_runner": KEEP,
    "harness.ActAsGrant.login_runner": KEEP,
    "listen.ListenSession.runner": KEEP,
    "canopy_sessions.RunnerBinding.runner": KEEP,
    "canopy_sessions.RunnerBinding.transferred_from": KEEP,
    "canopy_sessions.TransferRequest.from_runner": KEEP,
    "canopy_sessions.SessionHandoff.source_runner": KEEP,
    "canopy_sessions.SessionHandoff.target_runner": KEEP,
    "events.SessionUsage.runner": KEEP,
    "admission.AdmissionNotice.claimed_by": KEEP,
}


def _leftovers(runner_ids=None) -> dict:
    """{name: queryset} of every row `RULES` says goes, for these runners (None: every
    retired runner). The one list `retire` and `sweep` both remove."""
    from apps.agents.models import (  # noqa: PLC0415 — agents imports harness
        AgentVaultWrap,
        VaultAttachment,
        VaultKeeperRefusal,
        VaultKeyWrap,
    )


    def mine(field: str) -> dict:
        if runner_ids is None:
            return {f"{field}__status": Runner.RETIRED}
        return {f"{field}__in": list(runner_ids)}

    return {
        "assignments": RunnerAssignment.objects.filter(**mine("runner")),
        "workspace_orders": WorkspaceRunnerOrder.objects.filter(**mine("runner")),
        "vault_attachments": VaultAttachment.objects.filter(**mine("runner")),
        "vault_copies": VaultKeyWrap.objects.filter(kind=VaultKeyWrap.DEVICE, **mine("device_key__runner")),
        "agent_vault_copies": AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE,
                                                            **mine("device_key__runner")),
        "keeper_refusals": VaultKeeperRefusal.objects.filter(**mine("runner")),
        "access_tokens": RunnerAccessToken.objects.filter(**mine("runner")),
    }


def _remove(runner_ids=None) -> dict[str, int]:
    """Remove the leftovers (`_leftovers`) and revoke the turns' logins. -> {name: rows}."""
    from apps.canopy_sessions.models import TransferRequest  # noqa: PLC0415 — sessions import harness

    from . import machine_logins  # noqa: PLC0415 — as below
    from .turn_agent_tokens import _revoke  # noqa: PLC0415 — imports the turn stack

    done = {}
    for name, qs in _leftovers(runner_ids).items():
        n = qs.delete()[0] if qs.exists() else 0
        if n:
            done[name] = n
    logins = (TurnAgentToken.objects.filter(runner__status=Runner.RETIRED) if runner_ids is None
              else TurnAgentToken.objects.filter(runner_id__in=list(runner_ids)))
    revoked = _revoke(logins)
    if revoked:
        done["turn_logins"] = revoked
    machine = machine_logins.revoke_for_runners(runner_ids)
    if machine:
        done["machine_logins"] = machine
    waiting = TransferRequest.objects.filter(status__in=TransferRequest.OPEN)
    waiting = (waiting.filter(to_runner__status=Runner.RETIRED) if runner_ids is None
               else waiting.filter(to_runner_id__in=list(runner_ids)))
    cancelled = waiting.update(status=TransferRequest.CANCELLED)
    if cancelled:
        done["transfers_cancelled"] = cancelled
    return done


def retire(runner, *, now: dt.datetime | None = None, note: str | None = None, power: str | None = None,
           requeue_executing: bool = False) -> dict[str, int]:
    """Retire `runner` and remove everything `RULES` says goes with it, in one transaction.
    A turn pinned to it is cancelled (nothing else may take a pin); with `requeue_executing`
    (its machine is gone, so nothing will finish them) what it was running is queued again.
    Idempotent. -> what was removed, by kind."""
    from . import services  # noqa: PLC0415 — services imports the harness stack

    now = now or timezone.now()
    with transaction.atomic():
        fields = {"status": Runner.RETIRED}
        if note is not None:
            fields["status_note"] = note
        if power is not None:
            fields.update(power=power, power_changed_at=now)
        Runner.objects.filter(pk=runner.pk).update(**fields)
        for k, v in fields.items():
            setattr(runner, k, v)
        done = _remove([runner.pk])
    if requeue_executing:
        from .fleets import requeue_lost  # noqa: PLC0415 — fleets imports this module
        from .turn_close import close_turn  # noqa: PLC0415 — closing imports the services stack

        for turn in Turn.objects.filter(claimed_by=runner, status__in=list(EXECUTING)):
            if not requeue_lost(turn):
                close_turn(turn, Turn.LOST, from_states=EXECUTING, event={"reason": "fleet_member_gone"},
                           riders=False, drill_summary="runner lost the turn (its machine is gone)",
                           auto_debug=False)
    cancelled = 0
    for turn in Turn.objects.filter(status=Turn.QUEUED, pinned_runner=runner):
        services.finish_turn(turn, status=Turn.CANCELLED, allow_queued=True,
                             result_note=f"cancelled: {runner.name}, the runner it was pinned to, was retired")
        cancelled += 1
    if cancelled:
        done["pinned_turns_cancelled"] = cancelled
    logger.info("retired runner %s: %s", runner.name, done or "nothing left to remove")
    return done


def sweep() -> dict[str, int]:
    """Remove what any retired runner still has (`RULES`): whatever a retirement before this
    module left, or a path ever forgets. Never raises."""
    try:
        done = _remove(None)
    except Exception:  # noqa: BLE001 — the clock runs on; the next pass tries again
        logger.exception("retired-runner sweep failed")
        return {}
    if done:
        logger.info("retired-runner sweep removed %s", done)
    return done


SWEEP_EVERY_S = 300


def register() -> None:
    ticks.register("harness.retired_runner_sweep", sweep, SWEEP_EVERY_S)
