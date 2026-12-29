"""Whether a machine says it cannot read the mailbox an email turn came from.

An email turn reads and answers its mail with the agent's Google sign-in on the machine it runs on, and
that sign-in can expire there while another machine's still works. A runner that found out (Google refused
its token, or it holds none) names the address in `HeartbeatIn.mailboxes_unreadable`, kept in
`capabilities["mail_unreadable"]`; the claim, the ranked list and the explanations of a waiting turn all ask
`refusal` here, so none of them can disagree. A machine that says nothing is asked nothing: being absent
from `Runner.mailboxes_readable` alone is no statement, since a box only looks at the mailboxes it was told of.

A machine can only refuse work for itself, so its own word is enough. Reads the runner's row, never a query.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from .models import Runner, Turn

#: The key in `Runner.capabilities`: written by the heartbeat alone.
UNREADABLE = "mail_unreadable"
#: A box that beats on but has not said what it reads for this long no longer says it (older code, a restart).
SILENT_AFTER = dt.timedelta(minutes=15)
#: A box that is off keeps its last word for this long, so a fleet does not start it for mail it cannot read;
#: after it the box is unknown again, so mail does not wait on what was true before a sign-in was renewed.
BELIEVED_FOR = dt.timedelta(hours=6)


def mailbox_of(turn: Turn) -> str:
    """The Google mailbox an email turn came from, or "" (no email, or mail canopy hosts, which needs no sign-in)."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    box = ref.get("mailbox")
    if turn.origin != Turn.ORIGIN_EMAIL or ref.get("backend") == "ses" or not isinstance(box, str):
        return ""
    return box.strip().lower()


def cannot_read(runner: Runner, mailbox: str) -> bool:
    if not mailbox or mailbox not in ((runner.capabilities or {}).get(UNREADABLE) or []):
        return False
    return _still_says(runner)


def reads(runner: Runner, mailbox: str) -> bool:
    """Whether it says, and still does, that it reads this mailbox."""
    return bool(mailbox) and mailbox in (runner.mailboxes_readable or []) and _still_says(runner)


def _still_says(runner: Runner) -> bool:
    said, beat = runner.mailboxes_checked_at, runner.last_heartbeat_at
    if said is None or beat is None:
        return False
    return beat - said <= SILENT_AFTER and timezone.now() - said <= BELIEVED_FOR


def refusal(runner: Runner, turn: Turn) -> str | None:
    """Why `runner` is not given this email turn, or None."""
    box = mailbox_of(turn)
    return f"this box reports that it cannot read {box}" if cannot_read(runner, box) else None


def said(turn: Turn, blind: list[Runner]) -> str:
    """Why an email waits that only machines that cannot read its mailbox would take, and what ends the wait."""
    mailbox = mailbox_of(turn)
    held = ("was sent to that machine only" if turn.pinned_runner_id else
            "belongs to a conversation kept on that machine" if turn.chat_session_id and getattr(
                getattr(turn.chat_session, "runner_binding", None), "runner_id", None) else "")
    if held:
        return (f"{blind[0].name} reports that it cannot read {mailbox} (its Google sign-in there is missing or was "
                f"refused), and this email {held}, so no other machine takes it. It starts by itself once that one can: "
                f"sign in again for that mailbox in the agent's Settings, under External accounts")
    names = ", ".join(sorted(r.name for r in blind))
    one = len(blind) == 1
    return (f"{names} report{'s' if one else ''} that {'it' if one else 'they'} cannot read {mailbox} (its Google sign-in "
            f"there is missing or was refused), so this email is not given to {'it' if one else 'them'}, and no other "
            f"machine that could take it is online. It starts by itself once one can: sign in again for that mailbox in "
            f"the agent's Settings, under External accounts, or add a machine that reads it to the agent's runners")
