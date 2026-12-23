"""On-demand dedicated-capability runner (optional: needs the ``ondemand`` extra).

Not imported by ``canopy_sdk`` itself, so the core stays importable without boto3.
"""
from .ephemeral import (
    LIVE_STATES,
    TAG_BROKER,
    TAG_CAPABILITY,
    TAG_LEASE,
    TAG_OWNER,
    Described,
    EphemeralInstance,
    Invocation,
    LaunchFailed,
)
from .errors import InstanceGone, OnDemandError, SSMFailure, SSMTimeout, StartTimeout
from .instance import OnDemandInstance, Running, Status
from .jobs import Job, JobStore
from .lease import Lease
from .ssm import CommandResult, run_command, send_command
from .wake import WakeOnVisit, wake_on_visit_template

__all__ = [
    "CommandResult", "Described", "EphemeralInstance", "InstanceGone", "Invocation", "Job",
    "JobStore", "LIVE_STATES", "LaunchFailed", "Lease", "OnDemandError", "OnDemandInstance",
    "Running", "SSMFailure", "SSMTimeout", "StartTimeout", "Status", "TAG_BROKER",
    "TAG_CAPABILITY", "TAG_LEASE", "TAG_OWNER",
    "WakeOnVisit", "run_command", "send_command", "wake_on_visit_template",
]
