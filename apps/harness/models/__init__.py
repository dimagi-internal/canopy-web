"""Agent-execution harness: runner registry, turns, and the turn-event ledger.

Framework tier. A Turn is the execution envelope for one unit of agent work;
Runners are executors that dial out (heartbeat + claim); TurnEvents are the
append-only ledger.

The models live in the submodules; this package re-exports every name so
`from apps.harness.models import X` keeps working.
"""
from __future__ import annotations

from .. import canopy_release, clis  # noqa: F401  (a test patches `models.canopy_release`)

from .agent_state import AgentStateDocument  # noqa: F401
from .credentials import (  # noqa: F401
    RunnerAccessToken,
    RunnerCredential,
    RunnerCredentialRead,
    RunnerAccountList,
    RunnerDeviceKey,
    RunnerLogin,
    RunnerMint,
    SignInRequest,
)
from .fleet import (  # noqa: F401
    INVITATION_TTL,
    PAIRING_APPROVAL_GRACE,
    PAIRING_TTL,
    FleetCharter,
    FleetHold,
    PrivateRunner,
    RunnerFleet,
    RunnerFleetAdmin,
    RunnerFleetMinute,
    RunnerFleetReplacement,
    RunnerFleetTree,
    RunnerInvitation,
    RunnerPairing,
)
from .machine_sample import MachineSample  # noqa: F401
from .repair_agent import RepairAgent  # noqa: F401
from .runner import (  # noqa: F401
    HEARTBEAT_ONLINE_WINDOW,
    SERVES,
    ProjectOptIn,
    Runner,
    RunnerAdmin,
    RunnerAppPreference,
    RunnerAssignment,
    RunnerDrill,
    RunnerEnrollment,
    RunnerFlag,
    RunnerLeave,
    RunnerProjectRequest,
    RunnerSlashCommands,
    WorkspaceRunnerOrder,
    serves_of,
)
from .runner_release_gap import RunnerReleaseGap  # noqa: F401
from .sent_to_fix import ScheduleCheck, SentToFix  # noqa: F401
from .schedule import (  # noqa: F401
    AgentSchedule,
    MailboxArrival,
    _default_notify,
)
from .task_computer import TaskComputer  # noqa: F401
from .turn_mode_rule import TurnModeRule  # noqa: F401
from .turn import (  # noqa: F401
    ActAsGrant,
    CallerToken,
    FailureInvestigation,
    PendingMail,
    Turn,
    MachineAgentToken,
    TurnAgentToken,
    TurnEvent,
    TurnTranscript,
    agent_turns_q,
)
