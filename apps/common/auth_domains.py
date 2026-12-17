"""Allowed-email-domain helpers.

`AUTH_ALLOWED_EMAIL_DOMAIN` is a comma-separated list of allowed domains.
Single-value usage continues to work (no commas → list of 1). Empty value
disables the check (allow any domain).

An address at an allowlisted domain signs in with its organisation's Google account only
(`must_sign_in_with_google`).
"""
from __future__ import annotations

from allauth.socialaccount.adapter import get_adapter
from django.conf import settings


def allowed_email_domains() -> list[str]:
    """Return the parsed list of allowed email domains, lowercased."""
    raw = (getattr(settings, "AUTH_ALLOWED_EMAIL_DOMAIN", "") or "").strip().lower()
    if not raw:
        return []
    return [d.strip() for d in raw.split(",") if d.strip()]


def email_in_allowlist(email: str) -> bool:
    """True if `email`'s domain matches one of the allowed entries.

    An empty allowlist short-circuits to True (matches the prior behavior
    when AUTH_ALLOWED_EMAIL_DOMAIN was unset or empty).
    """
    allowed = allowed_email_domains()
    if not allowed:
        return True
    _, _, domain = email.rpartition("@")
    return domain.lower() in allowed


def on_allowlisted_domain(email: str) -> bool:
    """`email` is at an allowlisted domain. False with no allowlist (dev): then no domain is
    an organisation's own, unlike `email_in_allowlist`, which then admits everyone."""
    _, _, domain = (email or "").strip().lower().rpartition("@")
    return bool(domain) and domain in allowed_email_domains()


def google_sign_in_configured() -> bool:
    """Google sign-in has a client to sign in with (settings or a SocialApp row)."""
    return any(app.client_id for app in get_adapter().list_apps(None, provider="google"))


def must_sign_in_with_google(email: str) -> bool:
    """An address at an allowlisted domain signs in with its organisation's Google account,
    never a password: no password account from an invite, none set in Settings, no password
    sign-in (one stored before this rule is kept, unused), no reset mail, and a password
    session opened before it is signed out (`mfa_enforcement.is_refused_password_session`).

    Why: when someone leaves, IT disables their Google Workspace account. A password —
    even behind a second factor — would keep working, because the address still passes
    the domain allowlist.

    Only while Google sign-in is configured: without it there is no door to send the
    person to, and refusing the password would lock them out."""
    return on_allowlisted_domain(email) and google_sign_in_configured()


def use_google_message(email: str) -> str:
    """Why an allowlisted address cannot use a password, on every page that refuses one."""
    _, _, domain = (email or "").strip().lower().rpartition("@")
    return (f"@{domain} accounts sign in with their organisation's Google account, not a "
            "password. When someone leaves, turning off their Google account closes canopy "
            "too; a password would stay open.")
