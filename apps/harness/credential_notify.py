"""Tell the people who run a box that its Claude credentials stopped working.

A cloud box posts four credential alerts to `POST /api/events/`: a credential
that needs signing in again (`claude_auth_required`), every credential at its
usage cap (`claude_usage_exhausted`), a credential whose account is out of
credit (`claude_credit_exhausted`), and the step onto the metered API key
(`claude_api_key_fallback`). Recording one tells nobody — only the admin-only
event log reads `runner.credential` rows — so a box could sit dead for a day
with its alert filed where no one looks. The events API calls `notify` for an
item that is news today (`events.services.record`'s `first_today`).

The two that never fix themselves are ALERTS: `claude_auth_required` and
`claude_credit_exhausted` go through the unified `runner_credential` alert
(`alerts/runner_credential.py`), never a mail of this module's own. Where a probe
check already raises it, there is nothing to do; elsewhere — a laptop, an
inconclusive probe, a runner with no workspace — the report is recorded on the
runner and raised now (`record_report`, `residue_raise`, `alerts.raise_now`).

The other two are NOTICES — a usage cap resets on its own, a fallback is money
being spent, not work stopped — and stay a mail + Web Push to the runner's
approvers (`device_key_notify.approvers`: its owner and explicit runner admins),
deep-linking to that runner's page. BEST-EFFORT throughout: a failed notice never
fails the recording.
"""
from __future__ import annotations

import logging
from html import escape

from django.conf import settings
from django.utils import timezone

from apps.attention.alerts import raise_now

from .alerts import runner_credential as source
from .alerts.runner_credential import runner_path

logger = logging.getLogger(__name__)

#: The NOTICES a box posts about its own Claude credentials, and the subject each mail
#: carries. The ALERTS (`source.REPORT_KINDS`) are the unified `runner_credential`.
NOTICE_KINDS = {
    "claude_usage_exhausted": "{name} is out of Claude usage",
    "claude_api_key_fallback": "{name} is on the metered API key",
}


def alert_covers(runner, kind: str = source.AUTH_REQUIRED) -> bool:
    """Does a probe check already raise the `runner_credential` alert for this report
    (`source.covered`)? Where it does not, `notify` raises it from the report."""
    return source.covered(runner, kind)


def runner_url(runner) -> str:
    """`runner_path` on this deployment's public base URL."""
    base = (getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or "").rstrip("/")
    return f"{base}{runner_path(runner)}"


def _raise(runner, kind: str, item: dict, result: dict) -> dict:
    """Record the box's report and raise its `runner_credential` alert now, where no
    probe check does. No mail: the alert's blocking notice tells the closers."""
    result["unified"] = source.KIND
    try:
        source.record_report(runner, kind, str(item.get("summary") or ""))
        raised = source.residue_raise(runner, kind, timezone.now())
        if raised is not None:
            raise_now(source.KIND, raised)
        result["raised"] = raised is not None
    except Exception:  # noqa: BLE001
        logger.exception("credential alert failed for runner %s", getattr(runner, "pk", "?"))
        result["error"] = True
    return result


def notify(runner, item: dict) -> dict:
    """A NOTICE: mail + push each approver. An ALERT: the unified alert. Never raises."""
    from django.core.mail import EmailMultiAlternatives

    from .device_key_notify import approvers

    result: dict = {"emailed": [], "failed": [], "pushed": 0}
    kind = str((item or {}).get("kind") or "")
    if kind in source.REPORT_KINDS:
        return _raise(runner, kind, item, result)
    if kind not in NOTICE_KINDS:
        return result
    try:
        link = runner_url(runner)
        subject = "Canopy · " + NOTICE_KINDS[kind].format(name=runner.name)
        detail = str(item.get("summary") or "").strip() or subject
        foot = "You are getting this because you administer this runner."
        text = f"{detail}\n\nOpen {runner.name}'s credentials: {link}\n\n{foot}\n"
        html = (f"<p>{escape(detail)}</p>"
                f"<p><a href=\"{escape(link)}\">Open {escape(runner.name)}'s credentials</a></p>"
                f"<p style=\"color:#78716c;font-size:13px\">{escape(foot)}</p>")
        rel = runner_path(runner)
        for person in approvers(runner):
            if person.email:
                message = EmailMultiAlternatives(subject=subject, body=text, to=[person.email])
                message.attach_alternative(html, "text/html")
                try:
                    if message.send():
                        result["emailed"].append(person.email)
                except Exception:  # noqa: BLE001
                    logger.exception("credential notice email failed: user=%s", person.pk)
                    result["failed"].append(person.email)
            try:
                from apps.push.services import send_to_user

                result["pushed"] += send_to_user(person, subject.removeprefix("Canopy · "),
                                                 detail[:180], rel)
            except Exception:  # noqa: BLE001
                logger.exception("credential notice push failed: user=%s", person.pk)
    except Exception:  # noqa: BLE001
        logger.exception("credential notice failed for runner %s", getattr(runner, "pk", "?"))
        result["error"] = True
    return result
