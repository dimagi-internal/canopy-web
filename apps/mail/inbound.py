# apps/mail/inbound.py
"""One SES receipt notification → one outcome per recipient.

Order matters: verdicts first (spam/virus never reach a person or an agent),
then each recipient independently through domains.resolve.

Retry discipline (SNS retries any 5xx for ~40 min): only TRANSIENT failures may
surface as `Transient`; a deterministic bug is recorded as `error:<Type>` and
the notification is acknowledged. Deliver/forward dedupe makes redelivery safe
for the recipients that already succeeded.
"""
from __future__ import annotations

import logging
import random
from datetime import timedelta
from email.utils import getaddresses

from botocore.exceptions import BotoCoreError, ClientError
from django.db import InterfaceError, OperationalError
from django.utils import timezone

from . import domains, parse, product_mail, ses, team_mail
from .models import MailInboundLog, MailRoute

logger = logging.getLogger(__name__)

TRANSIENT = (ClientError, BotoCoreError, OperationalError, InterfaceError)


class Transient(Exception):  # noqa: N818 - carries the outcomes of a notification to redeliver
    def __init__(self, outcomes: list[dict]):
        super().__init__("transient failure; redeliver")
        self.outcomes = outcomes


def _agent_mail():
    from . import agent_mail  # the harness it pulls in stays out of this module's import

    return agent_mail


def deliver_agent(route, parsed, raw_key: str, *, verdicts: dict | None = None, raw_size: int = 0,
                  via: MailRoute | None = None) -> str:
    agent_mail = _agent_mail()
    return agent_mail.deliver(route, parsed, raw_key, verdicts=verdicts, raw_size=raw_size, via=via)


def deliver_forward(route, parsed, raw: bytes, recipient: str) -> str:
    from . import forward

    return forward.forward(route, parsed, raw, recipient)


def _object_key(notification: dict) -> str:
    action = (notification.get("receipt") or {}).get("action") or {}
    if action.get("objectKey"):
        return action["objectKey"]
    prefix = action.get("objectKeyPrefix") or ""
    message_id = (notification.get("mail") or {}).get("messageId") or ""
    return f"{prefix}{message_id}" if message_id else ""


_VERDICTS = {"spf": "spfVerdict", "dkim": "dkimVerdict", "dmarc": "dmarcVerdict",
             "spam": "spamVerdict", "virus": "virusVerdict"}


def receipt_verdicts(receipt: dict) -> dict[str, str]:
    """The receipt's verdict statuses, lowercase name → status (only those present)."""
    out = {}
    for name, k in _VERDICTS.items():
        status = (receipt.get(k) or {}).get("status")
        if isinstance(status, str) and status:
            out[name] = status[:32]
    return out


def plan(rcpt: str) -> tuple[str, MailRoute | None]:
    """Where one recipient's copy goes: (kind, route) for a live agent/forward route,
    else (`dropped:<why>`, None). Shared by delivery and the replay dry run."""
    domain, route = domains.resolve(rcpt)
    if domain is None:
        return "dropped:unknown-domain", None
    if route is None:
        return "dropped:no-route", None
    if route.kind in (MailRoute.AGENT, MailRoute.FORWARD, MailRoute.TEAM):
        return route.kind, route
    return "dropped:drop-route", None


def _route_one(rcpt: str, parsed, raw: bytes, key: str, verdicts: dict) -> str:
    kind, route = plan(rcpt)
    if route is None:
        return kind
    if kind == MailRoute.AGENT:
        return deliver_agent(route, parsed, key, verdicts=verdicts, raw_size=len(raw))
    if kind == MailRoute.TEAM:
        return _deliver_team(route, parsed, key, verdicts, len(raw))
    if route.keep_copy:
        _keep_copy(route, parsed, key, verdicts, len(raw))
    return deliver_forward(route, parsed, raw, rcpt)


def _deliver_team(route, parsed, key: str, verdicts: dict, raw_size: int) -> str:
    """A team address: a copy to each of the team's agents but the sender, each exactly as if it had
    been addressed to that agent (`team_mail`). One agent's failure costs the others nothing; a
    transient one is raised after them all, and the redelivery is deduped for those that had theirs."""
    outcomes, transient = [], None
    for r in team_mail.recipients(route, parsed.from_addr):
        try:
            outcomes.append(deliver_agent(r, parsed, key, verdicts=verdicts, raw_size=raw_size, via=route))
        except ses.MailOff:
            raise
        except TRANSIENT as exc:
            logger.warning("mail %s -> %s via %s transient failure: %r", parsed.message_id, r.address,
                           route.address, exc)
            transient = transient or exc
        except Exception as exc:  # noqa: BLE001 - isolate one agent from the rest
            logger.exception("mail %s -> %s via %s failed", parsed.message_id, r.address, route.address)
            outcomes.append(f"error:{type(exc).__name__}")
    if transient is not None:
        raise transient
    return team_mail.summary(outcomes)


def _keep_copy(route, parsed, key: str, verdicts: dict, raw_size: int) -> None:
    """The reader's own copy of a forwarded message. It is a safety net, so a failure to
    store it must never stop the forward itself."""
    try:
        _agent_mail().keep_forwarded(route, parsed, key, verdicts=verdicts, raw_size=raw_size)
    except Exception:  # noqa: BLE001
        logger.exception("mail %s: could not keep a copy for %s", parsed.message_id, route.address)


def record(rcpt: str, outcome: str, *, message_id: str = "", sender: str = "", subject: str = "",
           verdicts: dict | None = None) -> None:
    """Write one inbound-ledger row. Never raises: a ledger problem must not change delivery."""
    try:
        local, _, host = rcpt.rpartition("@")
        domain = domains._domain_for(host)
        held = MailRoute.objects.filter(domain=domain, local_part=local.lower()).first() if domain else None
        MailInboundLog.objects.create(
            domain=domain, workspace_id=held.workspace_id if held else None, recipient=rcpt[:320], message_id=message_id[:998],
            original_from=sender[:320], subject=subject[:998], outcome=outcome[:80],
            verdicts=dict(verdicts or {}))
        if random.random() < 0.01:  # amortised pruning, no scheduler needed
            MailInboundLog.objects.filter(
                created_at__lt=timezone.now() - timedelta(days=MailInboundLog.RETENTION_DAYS)).delete()
    except Exception:  # noqa: BLE001
        logger.exception("mail inbound ledger: could not record %s -> %s", rcpt, outcome)


def _common(notification: dict) -> dict:
    """The sender, subject and message id the receipt notification carries, for mail we
    drop before fetching it."""
    headers = (notification.get("mail") or {}).get("commonHeaders") or {}
    frm = headers.get("from") or []
    return {"message_id": str(headers.get("messageId") or (notification.get("mail") or {}).get("messageId") or ""),
            "sender": str(frm[0]) if frm else str((notification.get("mail") or {}).get("source") or ""),
            "subject": str(headers.get("subject") or "")}


def valid_key(key: str) -> bool:
    """Only SES's own `incoming/` objects are ever read: never `kept/`, never a traversal."""
    return key.startswith("incoming/") and ".." not in key


def blocked(verdicts: dict) -> str | None:
    """`spam` or `virus` when SES failed the message: it never reaches a person or an agent."""
    if verdicts.get("spam") == "FAIL":
        return "spam"
    if verdicts.get("virus") == "FAIL":
        return "virus"
    return None


def deliver(parsed, raw: bytes, key: str, recipients: list[str], *, verdicts: dict) -> list[dict]:
    """One parsed message → one outcome per recipient, each isolated from the others.
    Raises Transient (carrying every outcome) if any recipient failed transiently."""
    if product := product_mail.product_addresses([*recipients, *parsed.to, *parsed.cc]):
        # No copy may hold what a product wrote: not the text, not the raw message, not a forward.
        parsed, key = product_mail.without_quotes(parsed, product), ""
        raw = product_mail.as_raw(parsed)
    out: list[dict] = []
    transient = False
    for rcpt in recipients:
        try:
            outcome = _route_one(rcpt, parsed, raw, key, verdicts)
        except ses.MailOff:
            outcome = "dropped:mail-off"
        except TRANSIENT as exc:
            logger.warning("mail %s -> %s transient failure: %r", parsed.message_id, rcpt, exc)
            outcome, transient = f"error:{type(exc).__name__}", True
        except Exception as exc:  # noqa: BLE001 - isolate one recipient from the rest
            logger.exception("mail %s -> %s failed", parsed.message_id, rcpt)
            outcome = f"error:{type(exc).__name__}"
        out.append({"recipient": rcpt, "outcome": outcome})
        record(rcpt, outcome, message_id=parsed.message_id, sender=parsed.from_addr,
               subject=parsed.subject, verdicts=verdicts)
    logger.info("mail %s: %s", parsed.message_id, out)
    if transient:
        raise Transient(out)
    return out


def _unique(addrs) -> list[str]:
    return list(dict.fromkeys(a.strip().lower() for a in addrs if a and a.strip()))


def _spam(notification: dict, recipients: list[str], verdicts: dict, meta: dict) -> list[dict]:
    """Mail SES failed as spam reaches no person's inbox and wakes no agent. A mailbox that
    stores mail (an agent's, or a forward that keeps a copy) holds it in its Spam folder, since
    SES can be wrong; every other recipient has it dropped. Spam is never worth a redelivery:
    any problem here is a drop."""
    parsed = None
    key = _object_key(notification)
    try:
        if valid_key(key):
            parsed = parse.parse(ses.get_object(key))
            if product := product_mail.product_addresses([*recipients, *parsed.to, *parsed.cc]):
                parsed = product_mail.without_quotes(parsed, product)
    except Exception:  # noqa: BLE001
        logger.warning("mail spam %s could not be read; dropping it", key, exc_info=True)
    out = []
    for rcpt in recipients:
        outcome = "dropped:spam"
        if parsed is not None:
            try:
                kind, route = plan(rcpt)
                if kind == MailRoute.TEAM:
                    # Each agent's Spam folder, as for spam to its own address.
                    kept = [_agent_mail().keep_spam(r, parsed, verdicts=verdicts)
                            for r in team_mail.recipients(route, parsed.from_addr)]
                    outcome = "stored:spam" if "stored:spam" in kept else ("duplicate" if kept else outcome)
                elif route is not None and (kind == MailRoute.AGENT or route.keep_copy):
                    outcome = _agent_mail().keep_spam(route, parsed, verdicts=verdicts)
            except Exception:  # noqa: BLE001
                logger.exception("mail spam for %s could not be stored; dropping it", rcpt)
        out.append({"recipient": rcpt, "outcome": outcome})
        record(rcpt, outcome, verdicts=verdicts, **meta)
    logger.info("mail spam: %s", out)
    return out


def handle(notification: dict) -> list[dict]:
    receipt = notification.get("receipt") or {}
    recipients = _unique(receipt.get("recipients") or [])
    kind = notification.get("notificationType")
    if (kind is not None and kind != "Received") or not recipients:
        return []
    verdicts = receipt_verdicts(receipt)
    reason = blocked(verdicts)
    meta = _common(notification)
    if product_mail.product_addresses(recipients):
        meta["subject"] = product_mail.without_links(meta["subject"])

    def dropped(why: str) -> list[dict]:
        for r in recipients:
            record(r, f"dropped:{why}", verdicts=verdicts, **meta)
        return [{"recipient": r, "outcome": f"dropped:{why}"} for r in recipients]

    if reason == "spam":
        return _spam(notification, recipients, verdicts, meta)
    if reason:
        logger.info("mail dropped (%s) for %s", reason, recipients)
        return dropped(reason)
    key = _object_key(notification)
    if not key:
        return []
    if not valid_key(key):
        logger.warning("mail inbound refused object key %r", key)
        return dropped("bad-key")
    try:
        raw = ses.get_object(key)
    except ses.MailOff:
        logger.warning("mail inbound ignored: MAIL_ENABLED is off")
        return dropped("mail-off")
    return deliver(parse.parse(raw), raw, key, recipients, verdicts=verdicts)


# --- Replay (manage.py mail_replay): the same path, from an object still in S3.

_HEADER_VERDICTS = {"spam": "x-ses-spam-verdict", "virus": "x-ses-virus-verdict"}


def header_verdicts(parsed) -> dict[str, str]:
    """The spam/virus verdicts SES writes into the stored message's headers (the receipt
    notification, which also carried spf/dkim/dmarc, is gone by the time of a replay)."""
    found: dict[str, str] = {}
    for k, v in parsed.headers:
        found.setdefault(k.lower(), v)  # the FIRST: SES prepends its own; a sender's copy sits below
    return {name: found[h].strip()[:32] for name, h in _HEADER_VERDICTS.items() if found.get(h, "").strip()}


def default_recipients(parsed) -> list[str]:
    """To, Cc and Delivered-To addresses on one of our mail domains (Bcc recipients are not
    in the message: name them explicitly)."""
    delivered = [a for _, a in getaddresses([v for k, v in parsed.headers if k.lower() == "delivered-to"])]
    return [a for a in _unique([*parsed.to, *parsed.cc, *delivered])
            if "@" in a and domains._domain_for(a.rpartition("@")[2]) is not None]


def _clear_dropped_forward(rcpt: str, parsed) -> bool:
    """Remove a DROPPED forward claim (never a FORWARDED one) so a replay can forward it."""
    from .models import MailForwardLog

    kind, route = plan(rcpt)
    if kind != MailRoute.FORWARD:
        return False
    n, _ = MailForwardLog.objects.filter(domain=route.domain, message_id=parsed.message_id, recipient=rcpt,
                                         status=MailForwardLog.DROPPED).delete()
    return bool(n)


def replay(key: str, recipients: list[str] | None = None, *, dry_run: bool = False,
           reforward: bool = False) -> list[dict]:
    """Re-handle a raw `incoming/` object. Raises ValueError for a refused key or no
    recipients, ses.MailOff when mail is off, and Transient like `deliver`. With
    `reforward`, a forward that was logged as DROPPED is cleared first so it is retried;
    an already-FORWARDED copy is never sent again."""
    if not valid_key(key):
        raise ValueError(f"refused key {key!r}: only incoming/ objects, no '..'")
    raw = ses.get_object(key)
    parsed = parse.parse(raw)
    rcpts = _unique(recipients or []) or default_recipients(parsed)
    if not rcpts:
        raise ValueError("no recipient on one of our domains: name one with --recipient")
    verdicts = header_verdicts(parsed)
    reason = blocked(verdicts)
    if reason:
        return [{"recipient": r, "outcome": f"dropped:{reason}"} for r in rcpts]
    if reforward and not dry_run:
        for r in rcpts:
            if _clear_dropped_forward(r, parsed):
                logger.info("mail replay cleared the dropped forward of %s to %s", parsed.message_id, r)
    if dry_run:
        out = []
        for r in rcpts:
            kind, route = plan(r)
            if route is None:
                target = ""
            elif kind == MailRoute.TEAM:
                target = " " + ",".join(r.agent.slug for r in team_mail.recipients(route, parsed.from_addr))
            else:
                target = f" {route.agent.slug}" if kind == MailRoute.AGENT else f" to {route.forward_to.email}"
            out.append({"recipient": r, "outcome": f"would:{kind}{target}"})
        return out
    return deliver(parsed, raw, key, rcpts, verdicts=verdicts)
