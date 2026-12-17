"""Password accounts: made only from a live invite, and a password only behind a second factor.

The policy (one gate behind every way in; the gate itself is `auth_adapter`):

- **An invite can make a NEW account, never touch an existing one.** `invite_signup` opens
  allauth's signup form to the browser holding a live invite's link, with the address fixed
  to the invite's (`InviteSignupForm`). An address that already has an account is refused —
  its person signs in the way they already do and adds a password from Settings. Accepting
  the invite stays the separate, explicit step it always was (`invites.accept_invite`).
- **The mailbox is proved in the browser that signed up**: a code mailed to the address
  (`ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED`), not a link. An invite's token is not that
  proof: the workspace's admins can read it.
- **No password at all for an allowlisted address** (`auth_domains.must_sign_in_with_google`):
  no account from an invite, none set or changed here. Those people sign in with their
  organisation's Google account; a password would be a door around its `hd` check, and
  would outlive IT turning their Google account off when they leave.
- **Adding a password needs a second factor first** (`set_password`). A password with no
  factor behind it would let whoever first signs in with it enrol THEIR authenticator.
"""
from __future__ import annotations

import logging

from allauth.account.forms import SignupForm
from allauth.account.internal.flows.login import record_authentication
from allauth.account.views import password_change as allauth_password_change
from allauth.account.views import password_set as allauth_password_set
from allauth.core import context
from allauth.mfa.adapter import get_adapter as get_mfa_adapter
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import get_script_prefix, reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode

from apps.workspaces.invites import invite_status, mailbox_key
from apps.workspaces.models import WorkspaceInvite

from .auth_domains import must_sign_in_with_google, use_google_message

logger = logging.getLogger(__name__)

#: The invite a browser came through to make a password account (its token).
SIGNUP_INVITE_SESSION_KEY = "canopy_signup_invite"

# Why an invite cannot make a password account, for `account/invite_signup_refused.html`.
UNAVAILABLE = "unavailable"   # not live: accepted, revoked, expired, unknown
USE_GOOGLE = "use_google"     # an allowlisted address: sign in with its Google account
HAS_ACCOUNT = "has_account"   # the address already has an account


def account_exists_for(email: str) -> bool:
    """An account already answers to this mailbox (case, and Gmail's dots, folded)."""
    email = (email or "").strip().lower()
    if not email:
        return False
    users = get_user_model().objects
    if users.filter(email__iexact=email).exists():
        return True
    key = mailbox_key(email)
    if key != email:  # a Gmail address: compare every spelling of it
        return any(mailbox_key(e) == key for e in users.filter(
            email__iregex=r"@(gmail|googlemail)\.com$").values_list("email", flat=True))
    return False


def refusal_for(invite: WorkspaceInvite | None) -> str | None:
    """Why `invite` cannot make a password account now, or None when it can."""
    if invite is None or invite_status(invite) != "pending" or invite.workspace.is_team:
        return UNAVAILABLE
    if must_sign_in_with_google(invite.email):
        return USE_GOOGLE
    if account_exists_for(invite.email):
        return HAS_ACCOUNT
    return None


def _invite(token: str | None) -> WorkspaceInvite | None:
    if not token:
        return None
    return WorkspaceInvite.objects.select_related("workspace").filter(token=token).first()


def signup_invite(request) -> WorkspaceInvite | None:
    """The live invite this browser may make a password account from, or None — which
    closes allauth's signup (`CustomAccountAdapter.is_open_for_signup`)."""
    session = getattr(request, "session", None)
    invite = _invite(session.get(SIGNUP_INVITE_SESSION_KEY) if session is not None else None)
    return invite if invite is not None and refusal_for(invite) is None else None


def _invite_page(token: str) -> str:
    return f"{get_script_prefix().rstrip('/')}/invite/{token}"


def invite_signup(request, token: str):
    """`/accounts/invite/<token>/`: make a password account to accept this invite."""
    invite = _invite(token)
    if request.user.is_authenticated:
        return HttpResponseRedirect(_invite_page(token))
    refusal = refusal_for(invite)
    if refusal is not None:
        return render(request, "account/invite_signup_refused.html", {
            "reason": refusal, "email": invite.email if invite else "",
            "invite_page": _invite_page(token),
        }, status=403 if refusal == UNAVAILABLE else 200)
    request.session[SIGNUP_INVITE_SESSION_KEY] = token
    return HttpResponseRedirect(f"{reverse('account_signup')}?{urlencode({'next': _invite_page(token)})}")


class InviteSignupForm(SignupForm):
    """allauth's signup form, for exactly the invited address."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.invite = signup_invite(context.request) if context.request is not None else None
        if "email" in self.fields:
            # Disabled: the posted value is ignored and the invite's address used, so the
            # form can never make an account at any other address.
            self.fields["email"].disabled = True
            self.initial["email"] = self.invite.email if self.invite else ""

    def clean_email(self):
        if self.invite is None:
            raise forms.ValidationError("This invite can no longer make an account.")
        email = self.invite.email.strip().lower()
        if account_exists_for(email):
            raise forms.ValidationError(
                "An account for this address already exists. Sign in the way you usually do, "
                "then add a password from Settings → Security.")
        self.account_already_exists = False
        return email


def on_signed_up(sender, request=None, user=None, **kwargs):
    """A password signup is a password sign-in: record it, so the session it opens is held
    to a second factor like any other (`mfa_enforcement.session_needs_second_factor`)."""
    if request is None or user is None or "sociallogin" in kwargs:
        return
    request.session.pop(SIGNUP_INVITE_SESSION_KEY, None)
    record_authentication(request, user, method="password", signup=True)


def has_second_factor(user) -> bool:
    """An authenticator app or a passkey: asked of the MFA adapter, which knows canopy's
    passkeys (`apps/passkeys/second_factor.py`; this layer never imports apps.passkeys)."""
    return get_mfa_adapter().has_second_factor(user)


def use_google_page(request, email: str, *, next_url: str = ""):
    """No password for this address: say why, and offer the way it does sign in (403)."""
    return render(request, "account/use_google.html", {
        "email": email, "message": use_google_message(email), "next": next_url,
        "settings_url": f"{get_script_prefix().rstrip('/')}/settings/security#sign-in",
    }, status=403)


@login_required
def set_password(request):
    """allauth's "set a password" page, behind a second factor already enrolled — and never
    for an address that signs in with its organisation's Google account."""
    if must_sign_in_with_google(request.user.email):
        return use_google_page(request, request.user.email)
    if not request.user.has_usable_password() and not has_second_factor(request.user):
        messages.info(request, "Add a passkey or an authenticator app first: a password "
                               "always needs a second factor behind it.")
        return HttpResponseRedirect(reverse("mfa_index"))
    return allauth_password_set(request)


@login_required
def change_password(request):
    """allauth's "change password" page, refused like `set_password` to an address that
    signs in with Google (a password stored before that rule is kept, unused)."""
    if must_sign_in_with_google(request.user.email):
        return use_google_page(request, request.user.email)
    return allauth_password_change(request)


@login_required
def reauthenticate_with_google(request):
    """Re-authenticate a person who signs in with Google by a fresh Google sign-in, then
    return to `next` (`CustomAccountAdapter.get_reauthentication_methods`)."""
    nxt = request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        nxt = reverse("mfa_index")
    query = urlencode({"process": "login", "next": nxt,
                       "auth_params": "prompt=select_account"})
    return HttpResponseRedirect(f"{reverse('google_login')}?{query}")
