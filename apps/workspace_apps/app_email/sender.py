"""The one place app email leaves canopy: claim a row once, call the provider once, write down the answer.

`tick` runs on canopy's clock in every web process. A claim commits `sending` before the provider is called, so
a crash after it leaves a row nobody sends again (`_lost` turns it into `unknown`). Only an answer that proves
nothing was accepted is retried. The provider's events come back through `event` (`/api/mail/ses/events/`),
matched by the tag each send carries.
"""
from __future__ import annotations

import datetime as dt
import html
import logging
from email.message import EmailMessage as Mime
from email.policy import SMTP
from email.utils import formataddr

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from ..models import AppEmail, AppEmailSuppression
from . import control, outbox
from .checks import Reason, links

logger = logging.getLogger(__name__)

TAG = "canopy-app-email"
RETRY_AFTER = (1, 5, 30, 120)  # minutes
LOST_AFTER = dt.timedelta(minutes=10)
BATCH = 50
ERASE_AFTER = dt.timedelta(days=30)
HELD_FOR = dt.timedelta(days=14)
#: The provider answered, and the answer is "not now": nothing was accepted.
_TRY_AGAIN = {"TooManyRequestsException", "ThrottlingException", "Throttling", "LimitExceededException", "SlowDown",
              # This server's own login or settings, not the message: worth another try once they are put right.
              "ExpiredToken", "ExpiredTokenException", "RequestExpired", "UnrecognizedClientException", "InvalidClientTokenId",
              "AccessDenied", "AccessDeniedException", "SendingPausedException", "AccountSuspendedException",
              "MailFromDomainNotVerifiedException"}


class Later(Exception):  # noqa: N818 — an outcome, not an error
    """Nothing was accepted; it can be tried again."""


class Never(Exception):  # noqa: N818 — an outcome, not an error
    """The provider refused it for good."""


# --- the provider --------------------------------------------------------------------------


def _client():
    import boto3  # noqa: PLC0415 — slow to import, and most processes never send
    from botocore.config import Config  # noqa: PLC0415 — as above

    # One attempt: a retry inside the client after a lost answer would send the email twice.
    return boto3.client("sesv2", region_name=settings.CANOPY_SES_REGION,
                        config=Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1}))


def deliver(*, sender: str, to: str, raw: bytes, uid: str) -> str:
    """One call. Returns the provider's id; raises `Later`, `Never`, or anything else for "no answer"."""
    from botocore import exceptions as bx  # noqa: PLC0415 — as above

    try:
        out = _client().send_email(
            FromEmailAddress=sender, Destination={"ToAddresses": [to]}, Content={"Raw": {"Data": raw}},
            ConfigurationSetName=settings.WORKSPACE_APPS_SES_CONFIGURATION_SET,
            EmailTags=[{"Name": TAG, "Value": uid}])
    except (bx.EndpointConnectionError, bx.ConnectTimeoutError, bx.NoCredentialsError, bx.CredentialRetrievalError) as exc:
        raise Later(type(exc).__name__) from exc
    except bx.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in _TRY_AGAIN:
            raise Later(code) from exc
        if 400 <= exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) < 500:
            raise Never(code) from exc
        raise  # a 5xx may have been accepted
    return out["MessageId"]


# --- the message ---------------------------------------------------------------------------


def stop_url(row: AppEmail) -> str:
    token = signing.dumps({"h": row.to_hash, "a": row.app}, salt=STOP_SALT, compress=True)
    return f"{settings.CANOPY_PUBLIC_BASE_URL.rstrip('/')}/api/public-apps/-/email-stop/{token}"


STOP_SALT = "workspace_apps.app_email.stop"


def _one_line(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def sender_name(row: AppEmail) -> str:
    if row.installation is None:
        return "Canopy app email check"
    return _one_line(f"{row.installation.name}, {row.installation.workspace.display_name} (via Canopy)")[:120]


def footer(row: AppEmail) -> str:
    inst = row.installation
    where = f"the {inst.name} app of {inst.workspace.display_name}"
    lines = [f"Sent by {where}, through Canopy (canopy.dimagi.com).",
             f"You got this because {row.why}." if row.why else "",
             "Reply to this email to reach a person there." if reply_to(row) else "",
             f"Stop these emails: {stop_url(row)}"]
    return "\n".join(_one_line(line) for line in lines if line)


def reply_to(row: AppEmail) -> str:
    if row.kind == AppEmail.TEST and row.actor_id:
        return row.to
    ctl = control.app_row(row.installation) if row.installation else None
    return ctl.reply_to if ctl else ""


def mime(row: AppEmail) -> bytes:
    """The message as it goes. `EmailMessage` refuses a line break in a header; each header is one line already."""
    msg = Mime(policy=SMTP)
    msg["From"] = formataddr((sender_name(row), settings.WORKSPACE_APPS_FROM_ADDRESS))
    msg["To"] = row.to
    msg["Subject"] = _one_line(("[Test] " if row.kind == AppEmail.TEST else "") + row.subject)
    msg["Auto-Submitted"] = "auto-generated"
    text = row.body
    if row.installation is not None:
        back = reply_to(row)
        if back:
            msg["Reply-To"] = back
        stop = stop_url(row)
        msg["List-Unsubscribe"] = f"<{stop}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        text = f"{row.body}\n\n-- \n{footer(row)}\n"
    msg.set_content(text)
    # The same words as HTML, escaped: many mail apps make a plain text's links hard to press on a phone.
    msg.add_alternative('<div style="white-space:pre-wrap;font-family:sans-serif;font-size:15px">'
                        + _linked(text) + "</div>", subtype="html")
    if row.ics:
        method = "CANCEL" if row.ics_cancel else "REQUEST"
        msg.add_attachment(row.ics.encode(), maintype="text", subtype="calendar", filename="invite.ics",
                           params={"method": method, "charset": "utf-8"})
    return msg.as_bytes()


def _linked(text: str) -> str:
    out, rest = [], text
    for link in links(text):
        head, found, rest = rest.partition(link)
        if not found:
            break
        href = link if "://" in link else f"https://{link}"
        out.append(f'{html.escape(head)}<a href="{html.escape(href, quote=True)}">{html.escape(link)}</a>')
    return "".join(out) + html.escape(rest)


# --- claiming ------------------------------------------------------------------------------


@transaction.atomic
def claim(now=None) -> AppEmail | None:
    """The next due row, now `sending` and this process's alone, or None. Rows the rules stop are settled on the way."""
    now = now or timezone.now()
    control.lock_server()
    while True:
        row = (AppEmail.objects.select_for_update(of=("self",)).select_related("installation__workspace")
               .filter(state=AppEmail.QUEUED, send_at__lte=now).order_by("send_at", "pk").first())
        if row is None:
            return None
        state, reasons = outbox.recheck(row)
        if state == AppEmail.QUEUED:
            row.state, row.claimed_at, row.attempts = AppEmail.SENDING, now, row.attempts + 1
            row.save(update_fields=["state", "claimed_at", "attempts"])
            return row
        row.state, row.reasons = state, [r.out() for r in reasons]
        if state != AppEmail.HELD:
            row.ended_at = now
        row.save(update_fields=["state", "reasons", "ended_at"])


def _settle(row: AppEmail, **values) -> None:
    """Write the provider's answer, unless its own event already told us more."""
    AppEmail.objects.filter(pk=row.pk, state=AppEmail.SENDING).update(**values)


def send(row: AppEmail) -> str:
    """Send a claimed row. Returns the state it was left in. Never raises."""
    now = timezone.now()
    try:
        raw = mime(row)
    except Exception as exc:  # noqa: BLE001 — a message that cannot be built is refused, not retried
        logger.warning("app email %s could not be built: %s", row.pk, type(exc).__name__)
        _settle(row, state=AppEmail.FAILED, ended_at=now, reasons=[Reason("failed", "it could not be written as an email").out()])
        return AppEmail.FAILED
    try:
        found = deliver(sender=settings.WORKSPACE_APPS_FROM_ADDRESS, to=row.to, raw=raw, uid=str(row.uid))
    except Later as exc:
        if row.attempts <= len(RETRY_AFTER):
            _settle(row, state=AppEmail.QUEUED, claimed_at=None,
                    send_at=now + dt.timedelta(minutes=RETRY_AFTER[row.attempts - 1]))
            return AppEmail.QUEUED
        said = f"the mail provider was not reachable after {row.attempts} tries ({exc})"
    except Never as exc:
        said = f"the mail provider refused it ({exc})"
    except Exception as exc:  # noqa: BLE001 — no answer: it may have gone, so it is never sent again
        logger.warning("app email %s: no answer from the provider: %s", row.pk, type(exc).__name__)
        _settle(row, state=AppEmail.UNKNOWN, ended_at=now)
        return AppEmail.UNKNOWN
    else:
        _settle(row, state=AppEmail.SENT, ended_at=now, provider_id=found[:120])
        return AppEmail.SENT
    _settle(row, state=AppEmail.FAILED, ended_at=now, reasons=[Reason("failed", said).out()])
    return AppEmail.FAILED


def _lost(now) -> int:
    """A process died between the claim and the answer: nobody knows, so nobody sends it again."""
    return AppEmail.objects.filter(state=AppEmail.SENDING, claimed_at__lt=now - LOST_AFTER).update(
        state=AppEmail.UNKNOWN, ended_at=now)


def tick() -> dict:
    counts: dict[str, int] = {}
    now = timezone.now()
    lost = _lost(now)
    if lost:
        counts[AppEmail.UNKNOWN] = lost
    if not AppEmail.objects.filter(state=AppEmail.QUEUED, send_at__lte=now).exists():
        return counts
    for _ in range(BATCH):
        row = claim()
        if row is None:
            break
        state = send(row)
        counts[state] = counts.get(state, 0) + 1
    return counts


# --- the provider's events -----------------------------------------------------------------

_KINDS = {"Delivery": "delivered", "Bounce": "bounced", "Complaint": "complained", "Reject": "rejected"}
_RANK = {"": 0, "delivered": 1, "rejected": 2, "bounced": 2, "complained": 3}


def event(raw: dict) -> bool:
    """One provider event. False when it is not about app email. Safe to hear twice, or out of order."""
    tags = (raw.get("mail") or {}).get("tags") or {}
    uid = (tags.get(TAG) or [""])[0] if isinstance(tags, dict) else ""
    if not uid:
        return False
    kind = raw.get("eventType") or raw.get("notificationType") or ""
    paused = ""
    with transaction.atomic():
        server = control.lock_server()
        try:
            row = AppEmail.objects.select_for_update(of=("self",)).filter(uid=uid).first()
        except (ValueError, TypeError):
            row = None
        except Exception as exc:  # a uid that is not one: Django raises its own ValidationError
            if type(exc).__name__ != "ValidationError":
                raise
            row = None
        if row is None:
            return True
        # An event about it means the provider took it, whatever this process thought.
        if row.state in (AppEmail.SENDING, AppEmail.UNKNOWN) and kind in ("Send", *_KINDS):
            row.state, row.ended_at = AppEmail.SENT, row.ended_at or timezone.now()
            row.provider_id = row.provider_id or str((raw.get("mail") or {}).get("messageId") or "")[:120]
        soft = kind == "Bounce" and (raw.get("bounce") or {}).get("bounceType") != "Permanent"
        said = _KINDS.get(kind, "")
        news = bool(said) and not soft and _RANK[said] > _RANK[row.delivery]
        if news:
            row.delivery, row.delivery_at = said, timezone.now()
        row.save()
        if row.kind == AppEmail.PROBE:
            if said == "bounced" and not soft:
                server.events_heard_at = timezone.now()
                server.save(update_fields=["events_heard_at"])
            return True
        if news and said in ("bounced", "complained"):
            control.suppress(row.to_hash, AppEmailSuppression.BOUNCED if said == "bounced" else AppEmailSuppression.COMPLAINED)
            if row.kind == AppEmail.APP:
                paused = control.judge(row)
    if paused:
        from . import notices  # noqa: PLC0415 — reads this module

        notices.paused(row, paused)
    return True


def probe(user) -> AppEmail:
    """A canopy admin's check that a bounce reaches canopy: one email to the provider's own bouncing address."""
    no = control.server_off(probe=True)
    if no:
        raise outbox.NotNow(no.text)
    to = "bounce@simulator.amazonses.com"
    return AppEmail.objects.create(kind=AppEmail.PROBE, to=to, to_hash=control.to_hash(to), actor=user, name="Bounce check",
                                   subject="Canopy app email check", body="Checking that a bounce reaches Canopy.",
                                   send_at=timezone.now())


# --- housekeeping --------------------------------------------------------------------------


def tidy(now=None) -> dict:
    """Discard what nobody released, and erase the words of what ended long enough ago."""
    now = now or timezone.now()
    stale = AppEmail.objects.filter(state=AppEmail.HELD, created_at__lt=now - HELD_FOR, send_at__lt=now).update(
        state=AppEmail.DISCARDED, ended_at=now,
        reasons=[Reason("expired", f"nobody released it in {HELD_FOR.days} days").out()])
    old = AppEmail.objects.filter(erased_at__isnull=True, ended_at__lt=now - ERASE_AFTER)
    n = outbox.forget(old.filter(pk__in=list(old.values_list("pk", flat=True)[:2000])))
    return {"discarded": stale, "erased": n}
