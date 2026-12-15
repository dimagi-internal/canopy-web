"""A password account always keeps a second factor behind it.

`password_auth.set_password` refuses a password until a factor is enrolled, because a
password with no factor lets whoever first signs in with it enrol THEIR authenticator.
The same hole reopens if the person later removes their last factor, so removal of the
last TOTP / WebAuthn authenticator is refused while the account has a usable password.

allauth asks `can_delete_authenticator` only from the TOTP deactivate form; its WebAuthn
remove view never does, so `remove_webauthn` below puts the same question in front of it.
An admin clearing a locked-out person's factors (allauth.mfa's admin) is deliberate and
not routed through here.
"""
from __future__ import annotations

from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn import views as webauthn_views
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse

SECOND_FACTORS = (Authenticator.Type.TOTP, Authenticator.Type.WEBAUTHN)


def is_last_factor_of_password_account(authenticator: Authenticator) -> bool:
    if authenticator.type not in SECOND_FACTORS:
        return False
    user = authenticator.user
    if not user.has_usable_password():
        return False
    others = Authenticator.objects.filter(user=user, type__in=SECOND_FACTORS).exclude(
        pk=authenticator.pk)
    return not others.exists()


LAST_FACTOR_MESSAGE = ("This is your only second factor, and your account has a password. "
                       "Add another authenticator first: a password always needs a second "
                       "factor behind it.")


class CanopyMFAAdapter(DefaultMFAAdapter):
    error_messages = {**DefaultMFAAdapter.error_messages,
                      "cannot_delete_authenticator": LAST_FACTOR_MESSAGE}

    def can_delete_authenticator(self, authenticator: Authenticator) -> bool:
        return not is_last_factor_of_password_account(authenticator)


def remove_webauthn(request, pk: int):
    """allauth's WebAuthn remove view, refusing the last factor of a password account."""
    if request.method == "POST" and request.user.is_authenticated:
        authenticator = get_object_or_404(
            Authenticator, pk=pk, user=request.user, type=Authenticator.Type.WEBAUTHN)
        if is_last_factor_of_password_account(authenticator):
            messages.error(request, LAST_FACTOR_MESSAGE)
            return HttpResponseRedirect(reverse("mfa_list_webauthn"))
    return webauthn_views.remove_webauthn(request, pk=pk)
