"""allauth.mfa's two pages, taught canopy's one passkey list (`apps/passkeys`).

- **The challenge** (`/accounts/2fa/authenticate/`, `authenticate`): a password sign-in by
  a person with a second factor stops here (`mfa_enforcement.PasswordSecondFactorStage`).
  They answer with a code from their authenticator app (or a recovery code) — allauth's own
  form — or with one of their passkeys, by the same WebAuthn ceremony a step-up uses
  (`apps.passkeys.services.begin_assertion` / `finish_assertion`, for the person being
  signed in rather than `request.user`, who is nobody yet). A verified passkey is recorded
  as allauth records a code (`record_authentication(method="mfa")`), so
  `session_needs_second_factor` sees the session complete.
- **The index** (`/accounts/2fa/`, `index`): the person's passkeys — the same ones Settings →
  Security lists — beside the authenticator app and recovery codes, with "Add a passkey".
  That button runs `/api/passkeys/register/*`, the two API calls an unfinished session may
  make (`mfa_enforcement._ALLOWED_EXACT`); registering completes the session
  (`mfa_enforcement.record_passkey_enrolment`). Recovery codes are offered once the person
  has either factor (`second_factor.CanopyMFAAdapter.is_mfa_enabled`), a passkey included.
- **Deactivating the authenticator app** (`deactivate_totp`) keeps the recovery codes while
  a passkey remains for them to back up.
"""
from __future__ import annotations

import json
import logging

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.internal.decorators import login_stage_required
from allauth.account.internal.flows.login import record_authentication
from allauth.account.internal.flows.reauthentication import raise_if_reauthentication_required
from allauth.mfa import signals
from allauth.mfa.base import views as mfa_views
from allauth.mfa.models import Authenticator
from allauth.mfa.stages import AuthenticateStage
from allauth.mfa.totp import views as totp_views
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.urls import get_script_prefix, reverse
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView

from apps.common.mfa_enforcement import PASSKEY, after_second_factor_url, request_needs_second_factor
from apps.passkeys import services, stepup
from apps.passkeys.models import Passkey
from apps.passkeys.second_factor import has_second_factor

logger = logging.getLogger(__name__)

#: The challenge form's field carrying a passkey assertion (WebAuthn JSON).
PASSKEY_FIELD = "passkey_credential"


def _prefixed(path: str) -> str:
    return f"{get_script_prefix().rstrip('/')}{path}"


@method_decorator(
    login_stage_required(stage=AuthenticateStage.key, redirect_urlname="account_login"),
    name="dispatch",
)
class AuthenticateView(mfa_views.AuthenticateView):
    """allauth's challenge, answered by a code or by a passkey."""

    def dispatch(self, request, *args, **kwargs):
        self.stage = request._login_stage
        self.user = self.stage.login.user
        self.passkey_error = ""
        # allauth's own check knows only its authenticators; a passkey counts too.
        if not has_second_factor(self.user):
            return HttpResponseRedirect(reverse("account_login"))
        if request.method == "POST" and PASSKEY_FIELD in request.POST:
            return self._answer_with_passkey(request)
        self.form = self._build_forms()
        return TemplateView.dispatch(self, request, *args, **kwargs)

    def _build_forms(self):
        # allauth's code form only: its WebAuthn form is for a registry canopy does not use.
        self.webauthn_form = None
        self.auth_form = self.get_form_class()(
            user=self.user, data=self.request.POST if self.request.method == "POST" else None)
        return self.auth_form

    def _answer_with_passkey(self, request):
        try:
            credential = json.loads(request.POST.get(PASSKEY_FIELD) or "")
            if not isinstance(credential, dict):
                raise services.CeremonyError("not a passkey response")
            passkey = services.finish_assertion(request, credential, user=self.user)
        except (ValueError, services.CeremonyError) as exc:  # a JSON error is a ValueError
            logger.warning("passkey sign-in failed: user=%s: %s", self.user.pk, str(exc)[:200])
            self.passkey_error = "That passkey could not be verified. Try again."
            self.webauthn_form = None
            self.auth_form = self.get_form_class()(user=self.user)
            return self.render_to_response(self.get_context_data())
        record_authentication(request, self.user, method="mfa", type=PASSKEY, passkey=passkey.pk)
        return self.stage.exit()

    def get_context_data(self, **kwargs) -> dict:
        ret = super().get_context_data(**kwargs)
        types = set(Authenticator.objects.filter(user=self.user).values_list("type", flat=True))
        ret.update({
            # A recovery code answers in the same box as the app's code, and for a person
            # whose only factor is a passkey it is the one way in without it.
            "has_code": bool(types & {Authenticator.Type.TOTP, Authenticator.Type.RECOVERY_CODES}),
            "has_totp": Authenticator.Type.TOTP in types,
            # Issues a fresh challenge (in the session) on every render; None: no passkey.
            "passkey_options": services.begin_assertion(self.request, user=self.user),
            "passkey_error": self.passkey_error,
            "passkey_field": PASSKEY_FIELD,
        })
        return ret


authenticate = AuthenticateView.as_view()


class IndexView(mfa_views.IndexView):
    """allauth's two-factor page, with the person's passkeys on it."""

    def get_context_data(self, **kwargs) -> dict:
        ret = super().get_context_data(**kwargs)
        needs = request_needs_second_factor(self.request)
        ret.update({
            "passkeys": list(Passkey.objects.filter(user=self.request.user)),
            "needs_second_factor": needs,
            "passkey_config": {
                "begin": _prefixed("/api/passkeys/register/begin"),
                "finish": _prefixed("/api/passkeys/register/finish"),
                # Where to go once it is registered: on, if that finished signing in.
                "done": after_second_factor_url(self.request) if needs else self.request.get_full_path(),
            },
            "passkeys_settings_url": _prefixed(stepup.REGISTER_PATH),
        })
        return ret


index = IndexView.as_view()


class DeactivateTOTPView(totp_views.DeactivateTOTPView):
    """allauth's "deactivate the authenticator app", which also drops the recovery codes
    once no allauth authenticator is left (`delete_dangling_recovery_codes`) — right for
    allauth, wrong here when a passkey still stands behind them: the person would lose the
    backup they kept for that passkey without being told. With a passkey, only the app goes."""

    def form_valid(self, form):
        if not Passkey.objects.filter(user=self.request.user).exists():
            return super().form_valid(form)
        raise_if_reauthentication_required(self.request, app="allauth.mfa")
        authenticator = self.authenticator
        authenticator.delete()
        signals.authenticator_removed.send(sender=Authenticator, request=self.request, user=self.request.user,
                                           authenticator=authenticator)
        adapter = get_account_adapter(self.request)
        adapter.add_message(self.request, messages.SUCCESS, "mfa/messages/totp_deactivated.txt")
        adapter.send_notification_mail("mfa/email/totp_deactivated", self.request.user)
        return HttpResponseRedirect(self.get_success_url())


deactivate_totp = DeactivateTOTPView.as_view()
