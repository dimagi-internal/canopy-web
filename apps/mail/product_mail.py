"""A product's own automatic mail: one person, a subject and plain text, with HTML beside it if the
product gives it (`product_html`: what that may hold), sent the moment the product asks.

A website cannot hold a mailbox, so it sends through its workspace's mail domain: an admin of the workspace
that owns the domain turns it on for one product and names the ONE address it sends from (`MailProductSender`).
The product proves itself as it does to report (`products.product_auth`); it can never choose the sender.

What such a message says is a secret (a link that sets a password), so canopy passes it on and keeps none of it:
no thread, no MailMessage, no subject. A `MailProductSend` is when, how it went, and a hint of the address; the
address itself, the message and the caller's idempotency key are kept only as keyed hashes. A reply or a bounce
notice quotes the message, so mail coming IN to a product's address is stripped of what it quotes before anything
is stored or passed on (`without_quotes`).

At most once: the key is claimed in a row that commits BEFORE the provider is called, and the call is never
retried by the client library. When nobody can say whether a message went, the key stays spent.
docs/architecture/mail.md § A product's own mail.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, replace
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, NoCredentialsError
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.agents.models import Agent
from apps.products.models import Product

from . import domains, product_html, ses
from .addresses import header_line, is_address
from .models import MailDomain, MailProductSend, MailProductSender, MailProductSuppression, MailRoute

logger = logging.getLogger(__name__)

DEFAULT_CAP = 50
STALE_SEND = dt.timedelta(minutes=2)
"""A `sending` row older than this was orphaned by a crash: whether it went is unknown."""
RETAIN = dt.timedelta(days=30)
"""How long a send's row, and so its idempotency key, is kept."""
DAY = dt.timedelta(days=1)

#: The provider was never reached, so nothing went and the key may be used again.
_NEVER_LEFT = (NoCredentialsError, EndpointConnectionError, ConnectTimeoutError)


class Refused(Exception):  # noqa: N818 - reads as the condition
    """Nothing was sent (except `outcome_unknown`, which says so). `code` is stable; the message is for a person."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ---- what is kept of an address, a message or a key --------------------------------------------------------------

def _hash(value: str, secret: str | None = None) -> str:
    return salted_hmac("apps.mail.product_mail", value, secret=secret, algorithm="sha256").hexdigest()


def _hashes(value: str) -> list[str]:
    """The hash under today's secret and under each one it replaced, so a rotation forgets no bounce."""
    return [_hash(value), *(_hash(value, s) for s in settings.SECRET_KEY_FALLBACKS)]


def _message(to: str, subject: str, text: str, html: str | None) -> str:
    """One string per distinct message: each part's length first, so no two messages run together the same. HTML is a
    part only when there is some, so a text-only message keeps the hash it always had."""
    return "".join(f"{len(part)}:{part}" for part in (to, subject, text, html) if part is not None)


def hint(address: str) -> str:
    """`p***@example.org`: enough for an admin to recognise an address they are asked about."""
    local, _, host = address.rpartition("@")
    return f"{local[:1]}***@{host}"[:80]


# ---- the setting -------------------------------------------------------------------------------------------------

def products_cap(domain: MailDomain) -> int:
    """What all products together may send in a day: half the domain's cap, so the other half is always there for
    people and agents."""
    return domain.daily_send_cap // 2


def configure(domain: MailDomain, product: Product, *, enabled: bool, local_part: str, daily_cap: int) -> MailProductSender:
    """Turn a product's mail on or off and name its one address. Raises `domains.DomainError`."""
    if product.workspace_id != domain.workspace_id:
        raise domains.DomainError(404, "no such product")
    local = (local_part or "").strip().lower()
    domains.check_local_part(local)
    if local == MailRoute.CATCH_ALL or local == settings.MAIL_DMARC_LOCAL_PART:
        raise domains.DomainError(422, "name one address for the product to send from")
    address = f"{local}@{domain.name}"
    if (Agent.objects.filter(Q(email__iexact=address) | Q(google_account__iexact=address)).exists()
            or MailRoute.objects.filter(domain=domain, local_part=local, auto=True).exists()):
        raise domains.DomainError(409, f"{address} is an agent's own address: give the product another")
    most = products_cap(domain)
    if not 1 <= daily_cap <= most:
        raise domains.DomainError(
            422, f"the daily limit is between 1 and {most}: products together may send at most half of what "
                 f"{domain.name} may ({domain.daily_send_cap} a day)")
    with transaction.atomic():
        MailDomain.objects.select_for_update().get(pk=domain.pk)
        held = MailProductSender.objects.filter(product=product).select_related("domain").first()
        if held is not None and held.domain_id != domain.pk and held.enabled:
            raise domains.DomainError(409, f"{product.name} already sends as {held.address}: turn that off first")
        if (MailProductSender.objects.filter(domain=domain, local_part=local).exclude(product=product).exists()):
            raise domains.DomainError(409, f"another product sends as {address}")
        sender, _ = MailProductSender.objects.update_or_create(
            product=product, defaults={"domain": domain, "local_part": local, "enabled": enabled, "daily_cap": daily_cap})
    return sender


# ---- counting ----------------------------------------------------------------------------------------------------

def sent_today(domain: MailDomain, product: Product | None = None) -> int:
    """What products sent from this domain in the last 24 hours, one product's or all. A send whose outcome is
    unknown counts: it may have gone."""
    rows = MailProductSend.objects.filter(domain=domain, created_at__gte=timezone.now() - DAY)
    return (rows.filter(product=product) if product is not None else rows).count()


# ---- sending -----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Sent:
    status: str
    duplicate: bool
    sent_today: int
    daily_limit: int


def _sender(product: Product) -> MailProductSender:
    sender = MailProductSender.objects.select_related("domain").filter(product=product, enabled=True).first()
    # A product moved to another workspace leaves its sender behind: that workspace's admins never agreed to it.
    if sender is None or sender.domain.workspace_id != product.workspace_id:
        raise Refused(409, "not_enabled", "this product may not send mail: an admin of its workspace turns it on in "
                                          "canopy, under Settings, Email, Product mail")
    return sender


def _check_state(sender: MailProductSender) -> None:
    from . import agent_mail  # noqa: PLC0415 - agent_mail counts this module's sends in the domain's cap

    domain, product = sender.domain, sender.product
    if not settings.MAIL_ENABLED:
        raise Refused(503, "mail_off", "mail is turned off on this deployment")
    if domain.status == MailDomain.SUSPENDED:
        raise Refused(409, "domain_suspended", f"sending from {domain.name} is suspended")
    if domain.status != MailDomain.VERIFIED:
        raise Refused(409, "domain_not_verified", f"{domain.name} is not verified yet")
    if sent_today(domain, product) >= sender.daily_cap:
        raise Refused(429, "daily_limit", f"this product reached its limit of {sender.daily_cap} messages in 24 hours")
    if sent_today(domain) >= products_cap(domain) or agent_mail.sent_today(domain) >= domain.daily_send_cap:
        raise Refused(429, "domain_limit", f"{domain.name} reached what it may send in 24 hours")


def readiness(product: Product) -> tuple[MailProductSender | None, str, str]:
    """Whether a send would be accepted now, sending nothing: the sender, and the refusal's code and words."""
    sender = None
    try:
        sender = _sender(product)
        _check_state(sender)
    except Refused as r:
        return sender, r.code, r.message
    return sender, "", ""


def _repeat(sender: MailProductSender, row: MailProductSend, message: str) -> Sent:
    """What a key already used answers. Never sends."""
    if not any(constant_time_compare(row.message_hash, h) for h in _hashes(message)):
        raise Refused(409, "key_reused", "this idempotency key was already used for a different message")
    if row.status == MailProductSend.SENDING:
        if row.created_at > timezone.now() - STALE_SEND:
            raise Refused(409, "in_progress", "this message is being sent now")
        MailProductSend.objects.filter(pk=row.pk, status=MailProductSend.SENDING).update(status=MailProductSend.UNKNOWN)
        row.status = MailProductSend.UNKNOWN
    if row.status == MailProductSend.UNKNOWN:
        raise Refused(409, "outcome_unknown", "this message may have been sent, so this key will not send again")
    return Sent(row.status, True, sent_today(sender.domain, sender.product), sender.daily_cap)


def _claim(sender: MailProductSender, to: str, message: str, key: str) -> Sent | MailProductSend:
    """Take the key and one of today's sends, in a transaction that ends before the provider is called; or a `Sent`
    (nothing to send) when the key already sent. The domain row's lock serialises it with every other send, so no
    cap is passed."""
    with transaction.atomic():
        domain = MailDomain.objects.select_for_update().get(pk=sender.domain_id)
        sender = MailProductSender.objects.select_related("domain", "product").filter(
            pk=sender.pk, enabled=True, domain=domain).first()
        if sender is None:
            raise Refused(409, "not_enabled", "this product's mail was just turned off")
        MailProductSend.objects.filter(product=sender.product, created_at__lt=timezone.now() - RETAIN).delete()
        prior = MailProductSend.objects.filter(product=sender.product, key_hash__in=_hashes(key)).first()
        if prior is None:
            _check_state(sender)
            if MailProductSuppression.objects.filter(product=sender.product, address_hash__in=_hashes(to)).exists():
                raise Refused(409, "suppressed", "an earlier message to this address bounced or was reported as spam; "
                                                 "an admin can allow it again in canopy")
            return MailProductSend.objects.create(
                domain=domain, product=sender.product, key_hash=_hash(key), message_hash=_hash(message),
                address_hint=hint(to), status=MailProductSend.SENDING)
    # Outside the block: marking a stale row unknown must stand although the call is refused.
    return _repeat(sender, prior, message)


def _build(sender: MailProductSender, to: str, subject: str, text: str, html: str | None) -> bytes:
    msg = EmailMessage()
    msg["From"] = formataddr((header_line(sender.product.name), sender.address))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender.domain.name)
    msg["Subject"] = subject
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def send(product: Product, *, to: str, subject: str, text: str, idempotency_key: str,
         html: str | None = None) -> Sent:
    """Send one message, at most once per key. Raises Refused."""
    sender = _sender(product)
    to = to.strip().lower()
    if not is_address(to):
        raise Refused(422, "bad_recipient", "to is not an email address")
    if html is not None:
        try:
            product_html.check(html)
        except product_html.NotAllowed as exc:
            raise Refused(422, "bad_html", f"html, {exc}") from None
    subject = header_line(subject)
    raw = _build(sender, to, subject, text, html)
    try:
        row = _claim(sender, to, _message(to, subject, text, html), idempotency_key)
    except IntegrityError:  # the same key from two domains' senders at once: the constraint decided
        raise Refused(409, "in_progress", "this message is being sent now") from None
    if isinstance(row, Sent):
        return row
    try:
        ses_id = ses.send_raw(from_addr=sender.address, to=[to], raw=raw, once=True)
    except Exception as exc:  # noqa: BLE001 - every failure must settle the claim it holds
        _failed(row, exc)
    # Only a row still `sending`: a bounce that was reported first stands.
    MailProductSend.objects.filter(pk=row.pk, status=MailProductSend.SENDING).update(
        status=MailProductSend.SENT, ses_message_id=ses_id)
    return Sent(MailProductSend.SENT, False, sent_today(sender.domain, product), sender.daily_cap)


def _failed(row: MailProductSend, exc: Exception):
    """Settle a claim whose send failed, and raise what the product is told. A refusal frees the key; anything that
    leaves the outcome open keeps it spent. Logs the kind of failure only: the exception may quote the message."""
    status = (exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0) if isinstance(exc, ClientError) else 0
    refused = isinstance(exc, (ses.MailOff, *_NEVER_LEFT)) or 400 <= status < 500
    what = exc.response.get("Error", {}).get("Code", "error") if isinstance(exc, ClientError) else type(exc).__name__
    logger.warning("product mail %s: %s (%s)", row.pk, "refused" if refused else "outcome unknown", what)
    if refused:
        row.delete()
        if isinstance(exc, ses.MailOff):
            raise Refused(503, "mail_off", "mail is turned off on this deployment") from None
        raise Refused(502, "provider_refused", f"the mail provider did not take it ({what}); nothing was sent") from None
    MailProductSend.objects.filter(pk=row.pk, status=MailProductSend.SENDING).update(status=MailProductSend.UNKNOWN)
    raise Refused(502, "outcome_unknown", "the mail provider did not answer: it may have been sent, so this key will "
                                          "not send again") from None


# ---- what became of it -------------------------------------------------------------------------------------------

_BAD = {"Bounce": ("bounce", "bouncedRecipients"), "Complaint": ("complaint", "complainedRecipients")}


def on_event(domain: MailDomain, kind: str, event: dict, *, source: str, ses_id: str, hard: bool, status: str) -> None:
    """An SES event for this domain: keep how a product's message went, and stop writing to an address that bounced
    for good or complained. Found by the address it was sent FROM, so a bounce reported before `send` has stored
    SES's id still counts."""
    if ses_id:
        MailProductSend.objects.filter(domain=domain, ses_message_id=ses_id).update(status=status)
    if kind not in _BAD or (kind == "Bounce" and not hard):
        return
    sender = MailProductSender.objects.filter(domain=domain, local_part=source.rpartition("@")[0].lower()).first()
    if sender is None:
        return
    part, people = _BAD[kind]
    for r in (event.get(part) or {}).get(people) or []:
        address = str((r or {}).get("emailAddress") or "").strip().strip("<>").lower()
        if is_address(address):
            MailProductSuppression.objects.get_or_create(
                product=sender.product, address_hash=_hash(address),
                defaults={"address_hint": hint(address), "reason": status})


# ---- mail coming in to a product's address -----------------------------------------------------------------------

REMOVED = "[removed by canopy]"
_LINK = re.compile(r"(?:https?://|www\.)\S+|\S+\.[A-Za-z]{2,}/\S+", re.IGNORECASE)
_WORD = re.compile(r"\S{20,}")
_ORIGINAL = re.compile(r"^\s*-{2,}.*-{2,}\s*$")


def without_links(text: str) -> str:
    """Links go, and so does any long word with a digit in it: the rest of a link a mail program wrapped."""
    return _WORD.sub(lambda m: REMOVED if any(c.isdecimal() for c in m.group(0)) else m.group(0), _LINK.sub(REMOVED, text))


def product_addresses(addresses) -> set[str]:
    """Which of these are a product's, switched on or not: replies outlive the switch."""
    wanted = {(a or "").strip().lower() for a in addresses}
    locals_ = {a.rpartition("@")[0] for a in wanted if "@" in a}
    return {s.address for s in MailProductSender.objects.filter(local_part__in=locals_).select_related("domain")} & wanted


def _own_words(text: str, addresses: set[str]) -> str:
    """What the person wrote: quoted lines go, and everything after the line that introduces a quote (it names the
    product's address, in any language, or is a mail program's `--- Original message ---`)."""
    kept = []
    for line in text.splitlines():
        if line.lstrip().startswith((">", "|")):
            continue
        if _ORIGINAL.match(line) or any(a in line.lower() for a in addresses):
            break
        kept.append(line)
    return without_links("\n".join(kept)).strip()


def without_quotes(parsed, addresses: set[str]):
    """`parsed` with only its writer's own words: no quoted text, no link, no HTML, no attachment (a bounce notice
    attaches the whole message)."""
    dropped = len(parsed.attachments)
    text = _own_words(parsed.text, addresses)
    note = f"[canopy left out what this message quoted{', and its attachments' if dropped else ''}: it may hold a private link]"
    return replace(parsed, text=f"{text}\n\n{note}".strip(), html="", attachments=[], subject=without_links(parsed.subject))


def as_raw(parsed) -> bytes:
    """`without_quotes`' message as mail again, for a route that forwards it to a person."""
    msg = EmailMessage()
    if parsed.from_addr:
        msg["From"] = formataddr((header_line(parsed.from_name), parsed.from_addr))
    msg["To"] = ", ".join(header_line(a) for a in parsed.to)
    msg["Subject"] = header_line(parsed.subject)
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = parsed.message_id
    if parsed.automated:
        msg["Auto-Submitted"] = "auto-replied"
    msg.set_content(parsed.text)
    return msg.as_bytes()
