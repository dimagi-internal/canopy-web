"""Django-free ACP (Agent Client Protocol) client for canopy's runners.

ACP is the open standard canopy hand-rolled: emdash drives Claude through
`@agentclientprotocol/claude-agent-acp` wrapping `@anthropic-ai/claude-agent-sdk`,
and the protocol already specifies tool-call lifecycle, streamed reply text,
thinking, usage and rate limits.

Same precedent as `canopy_cron` and `canopy_transcript`: shared by the server
and the runners so a behaviour can't exist in two versions.
"""
from .client import (
    ADAPTER_PACKAGE,
    ADAPTER_VERSION,
    CLAUDE_MIN_VERSION,
    AcpAgent,
    AcpConnection,
    CredentialRefused,
    Pending,
    PermissionDecision,
    adapter_status,
    allow_first_option,
    artifacts_env,
    claude_cli_status,
    find_adapter,
    is_held_delete,
    install_adapter,
    standing_yes,
)
from .menus import (
    elicitation_answer,
    menu_from_elicitation,
    menu_from_permission_request,
    option_id_for,
)
from .turn import TurnError, TurnRefused, TurnResult, adopt_turn, drive_turn
from .updates import TERMINAL_STATUSES, ToolCall, UpdateReducer

__all__ = [
    "AcpAgent", "AcpConnection", "CredentialRefused", "Pending", "PermissionDecision",
    "TERMINAL_STATUSES", "ToolCall", "UpdateReducer",
    "TurnError", "TurnRefused", "TurnResult", "adopt_turn", "drive_turn",
    "ADAPTER_PACKAGE", "ADAPTER_VERSION", "CLAUDE_MIN_VERSION", "artifacts_env", "claude_cli_status", "adapter_status", "allow_first_option", "find_adapter", "install_adapter", "is_held_delete",
    "elicitation_answer", "menu_from_elicitation", "menu_from_permission_request",
    "option_id_for", "standing_yes",
]
