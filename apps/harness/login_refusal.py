"""Is a failed turn's note an agent's own Google login being refused?

One revoked login ends every turn that needs it, and each command words it its own way: a Drive
URL cut short, gog's "Google refused …", a tool's "run 'gog auth add'". By their text they are many
faults; there is one login to reconnect. So `auto_debug` files them under `fault_key`, one per agent,
and `turn_failure` and `stuck_message` say "Google login" instead of quoting the command.
"""
from __future__ import annotations

import re

#: `turn_abort.abort_note` around the canopy plugin's credential guard ("<tool> failed on the
#: agent's credentials: <error>"): only what the guard judged a refusal is read any further.
_REFUSED = re.compile(r"failed on the agent's credentials: (?P<error>.+)", re.S)
#: What only the Google login's own commands say. `invalid_grant` alone is any OAuth service's.
_GOOGLE = re.compile(r"\bgoogleapis\.com\b|\bgoogle refused\b|\bgog (?:auth|login)\b", re.I)


#: How `turn_abort.abort_note` starts, and where the reason begins.
ABORTED = "Aborted by canopy: the turn could not do its work"


def aborted(note: str) -> bool:
    return (note or "").startswith(ABORTED)


def gave_up(note: str) -> str:
    """The reason the agent itself gave for aborting its turn; "" when it did not, or when a tool's own error did."""
    return "" if not aborted(note) or _REFUSED.search(note) else note.removeprefix(ABORTED).partition(". ")[2].strip()


def google_login_refused(note: str) -> bool:
    m = _REFUSED.search(note or "")
    return bool(m and _GOOGLE.search(m.group("error")))


def fault_key(note: str, agent_slug: str) -> str:
    """The fingerprint text of `agent_slug`'s refused Google login; "" for any other failure."""
    return f"google-login-refused:{agent_slug}" if agent_slug and google_login_refused(note) else ""
