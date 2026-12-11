"""Proving that a second email address is yours: a link mailed to it, opened while
signed in to the account that added it.

Until then a `PersonAddress` is a label you typed. Confirming records the address as a
VERIFIED allauth `EmailAddress` of your account: the same record your sign-in address
has, and the one `services.user_for_verified_email` reads. So mail from it resolves to you
by the same rule as mail from your sign-in address, including that rule's own demand that
THIS message be DMARC- or DKIM-aligned. Nothing else asks whether an address is secondary.

It never becomes a way to sign in, and never replaces `User.email`.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.html import escape

from apps.agents import mailbox
from apps.agents.models import Agent
from apps.common.rate_limit import over
from apps.workspaces import notifications
from apps.workspaces.links import base_url

from .models import Contact, PersonAddress

logger = logging.getLogger(__name__)

SALT = "contacts.address-proof"
LINK_LIFETIME = timedelta(hours=24)
#: One address is mailed at most once a minute; one person's links, to any address, per day.
RESEND_AFTER = timedelta(seconds=60)
LINKS_PER_DAY = 20


class ProofRefused(Exception):
    """The address is not confirmed; the message says why, `status` is the HTTP answer."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def is_an_agents(address: str) -> bool:
    """An address some agent receives mail at. Whoever can read an agent's mailbox could
    open a link sent there, and the agent's mail would then be that person's."""
    from apps.agents.agent_login import is_agent_address  # noqa: PLC0415 — cycle: agents.services imports contacts.people

    address = address.strip().lower()
    return is_agent_address(address) or any(
        address == a["address"] for agent in Agent.objects.all() for a in mailbox.addresses(agent))


def _refuse_if_taken(user, address: str) -> None:
    if is_an_agents(address):
        raise ProofRefused("That address belongs to an agent, so it can't be yours.", 409)
    others = (EmailAddress.objects.filter(email__iexact=address, verified=True).exclude(user=user).exists()
              or get_user_model().objects.filter(email__iexact=address).exclude(pk=user.pk).exists())
    if others:
        raise ProofRefused("Another canopy account already uses that address.", 409)


def send_link(row: PersonAddress) -> str:
    """Mail `row`'s address its link: `sent` | `throttled` | `not_configured` | `failed`."""
    user = row.person.user
    if row.kind != PersonAddress.EMAIL:
        raise ProofRefused("Only an email address is confirmed by a link.")
    if row.confirmed_at is not None:
        raise ProofRefused("That address is already confirmed.", 409)
    # Claimed before the send, in one statement, so two clicks cannot send two links.
    now = timezone.now()
    before = row.link_sent_at
    claimed = (PersonAddress.objects.filter(pk=row.pk)
               .exclude(link_sent_at__gt=now - RESEND_AFTER).update(link_sent_at=now))
    if not claimed or over(f"contacts:address-link:{user.pk}", LINKS_PER_DAY, 86400):
        return "throttled"
    token = signing.dumps({"address": row.pk, "user": user.pk, "value": row.value}, salt=SALT)
    link = f"{base_url()}/settings/account?confirm_address={token}#contact-details"
    outcome = notifications._send(
        "Confirm this email address for Canopy",
        f"The Canopy account {user.email} added {row.value} as one of its email addresses.\n\n"
        f"If that was you, open this link while signed in to Canopy as {user.email}:\n{link}\n\n"
        "After that, email you send from this address counts as you, exactly like your main address.\n\n"
        "The link works for 24 hours. If this wasn't you, ignore this email and nothing changes.\n",
        f"<p>The Canopy account <strong>{escape(user.email)}</strong> added "
        f"<strong>{escape(row.value)}</strong> as one of its email addresses.</p>"
        f"<p>If that was you, open this link while signed in to Canopy as {escape(user.email)}.</p>"
        f"{notifications._button(link, 'Confirm this address')}"
        "<p>After that, email you send from this address counts as you, exactly like your main address.</p>"
        "<p>The link works for 24 hours. If this wasn't you, ignore this email and nothing changes.</p>",
        row.value)
    if outcome != "sent":
        PersonAddress.objects.filter(pk=row.pk).update(link_sent_at=before)  # nothing went: let them retry
    return outcome


def confirm(user, token: str) -> PersonAddress:
    """The link was opened by `user`. Opening it again is harmless."""
    try:
        claim = signing.loads(token, salt=SALT, max_age=LINK_LIFETIME)
    except signing.SignatureExpired:
        raise ProofRefused("That link has expired. Send a new one from Contact details.") from None
    except signing.BadSignature:
        raise ProofRefused("That link isn't valid. Send a new one from Contact details.") from None
    if claim.get("user") != user.pk:
        raise ProofRefused("That link is for a different canopy account. Sign in to the account that "
                           "added the address, then open it again.", 403)
    try:
        with transaction.atomic():
            row = (PersonAddress.objects.select_for_update()
                   .filter(pk=claim.get("address"), person__user=user, kind=PersonAddress.EMAIL,
                           value=claim.get("value")).first())
            if row is None:
                raise ProofRefused("That address is no longer on your account. Add it again to get a new link.", 404)
            if row.confirmed_at is not None:
                return row
            _refuse_if_taken(user, row.value)
            # A leftover unverified row of theirs, in any letter case, becomes this one.
            EmailAddress.objects.filter(user=user, email__iexact=row.value, verified=False).delete()
            EmailAddress.objects.get_or_create(
                user=user, email=row.value, defaults={"verified": True, "primary": False})
            row.confirmed_at = timezone.now()
            row.save(update_fields=["confirmed_at"])
    except IntegrityError:  # allauth's one-verified-holder constraint: someone else got there first
        raise ProofRefused("Another canopy account already uses that address.", 409) from None
    logger.info("person address %s confirmed by user %s", row.pk, user.pk)
    _tell_main_address(user, row.value)
    return row


def _tell_main_address(user, value: str) -> None:
    """Their sign-in address hears about it: if a stranger in their browser did this, they find out."""
    if not user.email:
        return
    link = f"{base_url()}/settings/account#contact-details"
    notifications._send(
        "An email address was added to your Canopy account",
        f"{value} is now confirmed on your Canopy account. Email from it counts as you.\n\n"
        f"If this wasn't you, remove it here:\n{link}\n",
        f"<p><strong>{escape(value)}</strong> is now confirmed on your Canopy account. "
        "Email from it counts as you.</p><p>If this wasn't you, remove it:</p>"
        f"{notifications._button(link, 'Review your addresses')}",
        user.email)


def remove(row: PersonAddress) -> None:
    """Delete the address, and everything confirming it gave: from here its mail is a stranger's.
    Never touches the address the account signs in with."""
    user = row.person.user
    with transaction.atomic():
        if row.confirmed_at is not None and row.value != (user.email or "").strip().lower():
            EmailAddress.objects.filter(user=user, email__iexact=row.value, primary=False).delete()
            # `member_behind_email` linked the sender's contact to this account on proven mail.
            theirs = Contact.objects.filter(source=Contact.SOURCE_EMAIL, email__iexact=row.value, user=user)
            theirs.filter(person=row.person).update(person=None)
            theirs.update(user=None)
        row.delete()
