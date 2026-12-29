"""The words that keep a yes from travelling on its own (`live_yes`, `kinds.agent_outbound`)."""
from __future__ import annotations

import re

#: Words in a request's title or scope that keep the passkey: deleting, secrets, access, money. Broad on
#: purpose: a false match costs one passkey touch. It reads what the person is TOLD the yes covers; a turn started
#: here is also told its yes never covers these, and canopy's own passkey steps for them stand as before.
RISKY = re.compile(r"\b(?:" + "|".join((
    r"delet\w*", r"eras\w*", r"wip(?:e|es|ed|ing)", r"purg\w*", r"destroy\w*", r"drop(?:s|ped|ping)?", r"remov\w*",
    r"secrets?", r"passwords?", r"passphrases?", r"passkeys?", r"credentials?", r"tokens?", r"keys?", r"vaults?",
    r"access\w*", r"permissions?", r"admins?", r"administrators?", r"owners?", r"ownership", r"roles?", r"members?",
    r"membership", r"invit\w*", r"shar(?:e|es|ed|ing)", r"grant\w*", r"revok\w*",
    r"pay(?:s|ing|ments?)?", r"paid", r"buy(?:s|ing)?", r"bought", r"purchas\w*", r"spend\w*", r"spent", r"money",
    r"bill(?:s|ing)?", r"invoices?", r"refund\w*", r"subscri\w*", r"donat\w*", r"order(?:s|ed|ing)?", r"budgets?",
)) + r")\b", re.IGNORECASE)
