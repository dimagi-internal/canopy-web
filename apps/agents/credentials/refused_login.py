"""A refused request for an agent's saved logins that came on a PERSON's own login: who is asked
about it, what they are told, and what their two answers do (`apps/agents/alerts_vault_read.py`
raises it).

Only the person whose login was used knows whether it was them, so they are asked, not the agent's
owner. The owner gets one email with nothing to do, and is asked instead when the person has not
answered within `ANSWER_WITHIN`.

* "That was me" closes it, and needs their passkey (`Action.passkey`): whoever holds a stolen login
  must not be able to answer for them. The same request from the same computer is not asked about
  again for `ANSWER_HOLDS`.
* "Not me, cancel this login" cancels the login the request came with and tells the owner. It takes
  no passkey: all it can do is lock a login out, so their AI may press it for them.

`nothing_to_do` is the rule for a refusal nobody can act on. It is asked of the facts kept on each
row, both when the request is refused and at every reconcile, so a rule that changes also closes the
alerts it would no longer raise.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.tokens import kinds

ANSWER_WITHIN = dt.timedelta(days=1)
ANSWER_HOLDS = dt.timedelta(days=1)
WAS_ME, NOT_ME = "was_me", "not_me"

#: On a row's `context`: the login a person can cancel, `{"type", "id", "label"}`. Its presence is
#: what makes the row a question for them.
CREDENTIAL = "credential"
#: On a row's `context`: what `nothing_to_do` judges.
FACTS = "facts"

_COMPUTERS = (("darwin", "a Mac"), ("windows", "a Windows computer"), ("linux", "a Linux computer"))


def nothing_to_do(facts: dict | None) -> bool:
    """A refusal nobody can act on: an approved computer that serves the agent, on its owner's own
    login, whose proof only arrived too late. It slept between signing and sending."""
    facts = facts or {}
    return bool(facts.get("late") and facts.get("own_login") and facts.get("serves"))


def login_to_cancel(agent, request, runner=None) -> dict:
    """The login to put on the row when its person can be asked: their own access token or app
    sign-in, on an agent in a workspace they are in. {} leaves it to the agent's owner: a computer's
    own key, an agent's login, a turn speaking for someone, or a request that names a cloud computer
    (`runner`), whose software uses its owner's login: cancelling that would stop the computer."""
    from apps.harness.models import Runner  # noqa: PLC0415 — agents→harness only here
    from apps.tokens.models import PersonalToken  # noqa: PLC0415 — loads before the app registry
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — loads before the app registry

    from . import login_test_key  # noqa: PLC0415 — loads before the app registry

    user = getattr(request, "user", None)
    cred = getattr(request, "auth_credential", None) or {}
    if (getattr(request, "runner_token", None) is not None
            or (runner is not None and runner.kind == Runner.CLOUD)
            or cred.get("type") not in (kinds.PAT, kinds.OAUTH)
            or not login_test_key.is_person(user) or wsvc.member_role(user, agent.workspace_id) is None):
        return {}
    token = PersonalToken.objects.filter(pk=cred.get("id"), user_id=user.pk).first()
    return {"type": cred["type"], "id": token.pk, "label": token.label} if token is not None else {}


def person_asked(row) -> int | None:
    return row.user_id if (row.context or {}).get(CREDENTIAL) else None


def computer(row) -> str:
    context = row.context or {}
    if context.get("signer"):
        return f"“{context['signer']}”"
    agent = f"{context.get('user_agent', '')} {context.get('client', '')}".lower()
    return next((words for mark, words in _COMPUTERS if mark in agent), "a computer")


def same_request(row) -> tuple:
    """What makes a later request the one they already answered for."""
    context = row.context or {}
    return (context.get("refusal", ""), context.get("signer", ""), computer(row),
            (context.get(CREDENTIAL) or {}).get("id"))


def cancel_logins(rows) -> list[str]:
    """Cancel every login `rows` came with; the labels of those that still worked."""
    from apps.tokens.models import PersonalToken  # noqa: PLC0415 — loads before the app registry

    cancelled = []
    asked = {(r.user_id, r.context[CREDENTIAL]["id"]) for r in rows if person_asked(r)}
    for user_id, pk in sorted(asked):
        token = PersonalToken.objects.select_related("oauth_grant").filter(pk=pk, user_id=user_id).first()
        if token is None:
            continue
        if token.oauth_grant_id:
            if token.oauth_grant.revoked_at is None:
                token.oauth_grant.revoke()
                cancelled.append(token.label)
        elif token.revoked_at is None:
            token.revoked_at = timezone.now()
            token.save(update_fields=["revoked_at"])
            cancelled.append(token.label)
    return cancelled


# --- the words -------------------------------------------------------------


def _happened(row, name: str, whose: str) -> str:
    at = f"{row.last_seen_at.day} {row.last_seen_at:%B at %H:%M} UTC"
    return (f"On {at}, {computer(row)} used {whose} Canopy login to ask for {name}'s saved logins. "
            "Canopy refused, so nothing was given out.")


def title(name: str) -> str:
    return f"Was this you? Your login was used to ask for {name}'s saved logins"


def body(row, name: str) -> str:
    return (f"{_happened(row, name, 'your')}\n\n"
            "Was it you, or an AI working for you?\n\n"
            "• Yes: press “That was me”, then confirm with your passkey.\n"
            "• No, or you're not sure: press “Not me, cancel this login”. That locks out whoever has it. You may have "
            "to sign in to Canopy again on your own computer. Nothing else is lost.")


def owner_title(name: str, email: str) -> str:
    return f"{email} hasn't said whether they asked for {name}'s saved logins"


def owner_body(row, name: str, email: str) -> str:
    return (f"{_happened(row, name, email + chr(39) + 's')} {email} was asked if it was them, and hasn't answered.\n\n"
            f"Ask them to open this page and answer. If you already know it was them, press Dismiss. If you can't "
            f"reach them, put {name} on hold, which stops its new work until you release it.")


def owner_notice(row, name: str, email: str) -> tuple[str, str]:
    """The one email the agent's owner gets while the person is asked: title, body."""
    return (f"For your information: a request for {name}'s saved logins was refused",
            f"There is nothing for you to do. {_happened(row, name, email + chr(39) + 's')}\n\n"
            f"Canopy asked {email} if it was them. If they don't answer within a day, you will be asked.")


def cancelled_notice(name: str, email: str, cancelled: bool) -> tuple[str, str]:
    done = "Canopy cancelled that login, so it no longer works." if cancelled else "That login had already stopped working."
    return (f"{email} says they did not ask for {name}'s saved logins",
            f"Someone used {email}'s login to ask for {name}'s saved logins. Canopy refused, so nothing was given "
            f"out. {done}\n\nThere is nothing you need to do. If you are worried, ask {email} to look at their "
            "other logins under Settings, then Connections.")


def details_for(row, name: str) -> str:
    """For the AI they ask: how to help, what each button does, and what is theirs alone."""
    login = (row.context or {}).get(CREDENTIAL) or {}
    return "\n".join([
        "For an AI assistant helping with this:",
        f"- Find out with them whether they, or an AI working for them, were using {name} at that time. The command, "
        "client and session above say what asked. If you run on their computer, look for that session there.",
        "- Don't decide for them. If they can't tell, cancelling is the safe answer.",
        "- was_me (\"That was me\") needs their passkey, so you can't press it: give them this alert's page link.",
        f"- not_me cancels their login \"{login.get('label', '')}\" ({login.get('type', '')} {login.get('id', '')}). "
        "Everything signed in with it stops until they sign in again. Once they say so, you may press it with "
        "act_on_alert, signed in as them (create_act_as_request when you have your own login).",
        "- If it was them and the computer is still refused, it has not proved itself to Canopy: run "
        "`canopy doctor` on it.",
    ])
