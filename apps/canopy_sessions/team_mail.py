"""Which team email a session came from, so a list can show one email as one bundle.

One email to a team's address (`apps/mail/team_mail.py`) wakes every agent of the team, each on
its own copy and in its own session. The sessions stay separate (each agent reads only its own
thread); this names what they have in common, and the lists group on it.
"""
from __future__ import annotations

import hashlib


def bundle_of(session) -> dict | None:
    """`SessionOut.bundle`, from `transcript_read.with_team_mail`'s annotations (lists only: None
    without them). The key is a digest, so a row never carries the sender's Message-ID."""
    via = getattr(session, "_team_mail_via", None)
    message = getattr(session, "_team_mail_message", None)
    if not via or not message:
        return None
    which_email = "\n".join((session.workspace_id, via.lower(), message))
    return {"key": hashlib.sha256(which_email.encode()).hexdigest()[:20], "address": via,
            "team": getattr(session, "_team_mail_team", None) or via}
