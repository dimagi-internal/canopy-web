"""Allauth adapters: one login gate — the email-domain allowlist, or workspace standing —
for both ways in (Google, and email + password + a second factor), and signup by invite only."""
import logging

from allauth.account import app_settings as account_settings
from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.internal.stagekit import clear_login
from allauth.account.models import EmailAddress
from allauth.core import context
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from apps.workspaces.login_gate import email_admitted_outside_domain
from apps.workspaces.models import is_adopted_test_person, is_made_test_person

from .auth_domains import allowed_email_domains, email_in_allowlist, must_sign_in_with_google
from .client_ip import client_ip
from .log_redact import path_template
from .mfa_enforcement import signed_in_recently
from .password_auth import signup_invite, use_google_page

logger = logging.getLogger(__name__)

#: allauth's Google ID-token sign-in (`/accounts/google/login/token/`, Google's One Tap): a
#: Google-signed ID token for canopy's own client, posted straight to canopy with no redirect
#: through Google. Anyone holding a Google refresh token minted for canopy's client can mint
#: one, and agents' runners hold such tokens for people who delegated their Google account to
#: an agent (`apps/agents/credentials/google_mint.py`). So this way in admits only an adopted
#: test account (`testpeople.adopt`, approved by the workspace's owner with a passkey), whose
#: agent signs in as it exactly this way; a person signs in through Google's own page.
TOKEN_SIGN_IN_URL_NAME = "google_login_by_token"


def _by_id_token(request) -> bool:
    match = getattr(request, "resolver_match", None)
    return getattr(match, "url_name", "") == TOKEN_SIGN_IN_URL_NAME

class CustomSocialAccountAdapter(DefaultSocialAccountAdapter):
    def on_authentication_error(
        self, request, provider, error=None, exception=None, extra_context=None
    ):
        """Log WHY an OAuth callback failed.

        allauth answers a failed callback by rendering a page with HTTP 200, so
        the container's access log shows a plain `200 OK` and nothing else — a
        failure is indistinguishable from a success unless you already know
        that a *successful* callback is a 302. Without this, the cause has to be
        inferred from status codes and a repeated `code` query param; this hook is
        allauth's own seam for saying it out loud instead.

        The fields are chosen to separate the failure modes that actually
        differ in the field:

        - `err`/`exc` — allauth's own verdict (a popped state raises
          PermissionDenied; a network/token-exchange failure does not).
        - `has_session` — whether the session cookie reached us at all. This
          is the one that distinguishes "replayed a spent callback" from
          "the browser never sent the cookie" (a cookie-path or SameSite
          problem), which look identical from outside.
        - `ua` — an installed PWA, a Chrome Custom Tab and a normal tab fail
          differently on mobile, and the User-Agent is the only signal that
          tells them apart server-side.

        Never logs `code` or `state` values: an authorization code is a live
        credential, and CloudWatch is not where it should end up. Presence is
        the diagnostic, not the value.
        """
        logger.warning(
            "social auth failed: provider=%s err=%s exc=%r has_state=%s "
            "has_session=%s path=%s ua=%r",
            provider,
            error,
            exception,
            bool(request.GET.get("state")),
            bool(request.session.session_key),
            path_template(request.path, request),
            request.META.get("HTTP_USER_AGENT", "")[:200],
        )
        return super().on_authentication_error(
            request, provider, error=error, exception=exception, extra_context=extra_context
        )

    def is_open_for_signup(self, request, sociallogin):
        """Social sign-up stays OPEN — it is the only legitimate account-creation path.

        allauth's default delegates this to the ACCOUNT adapter, and
        `CustomAccountAdapter.is_open_for_signup` answers False to close the local
        username/password form. Left delegated, that would also close FIRST-TIME Google
        sign-in: `pre_social_login` admits the (allowlisted or invited) email,
        then `process_signup` asks this gate, would get False, and render "Sign Up
        Closed" to every person without an existing `User` row — while everyone
        who already has a row never reaches the check, so nobody on the inside
        would see it.

        The gate that matters — domain allowlist or live workspace invite, on a
        PROVIDER-verified email — has already run in `pre_social_login` below by
        the time allauth asks this, so there is nothing left for it to refuse.
        """
        return True

    def pre_social_login(self, request, sociallogin):
        email = (sociallogin.account.extra_data.get("email") or "").strip().lower()
        if _by_id_token(request):
            if not (email and is_adopted_test_person(get_user_model().objects.filter(email__iexact=email).first())):
                self._refuse(request, sociallogin, email, reason=self.TOKEN_TEST_ONLY)
            self._token_next(request, sociallogin)
        if email and is_made_test_person(get_user_model().objects.filter(email__iexact=email).first()):
            # A test person canopy made (apps/workspaces/testpeople.py) is signed in to only by its
            # token: a Google account at its address is never let in as it. An ADOPTED test account
            # is a real Google account, and its Google sign-in is what is being tested.
            self._refuse(request, sociallogin, email)
        admitted_outside_domain = False
        if not email_in_allowlist(email):
            # An email outside the global domain allowlist is normally a
            # hard reject. Two structural facts make the domain
            # check ALONE sufficient proof of control: nobody gets a Google
            # identity asserting an `@dimagi.com` address unless Dimagi
            # issued it, and the allowlisted domain was itself the reason
            # a raw (unverified) email claim can be trusted at all.
            # Bypassing the domain check for a workspace invite loses that
            # bound, so BOTH must be re-established explicitly, independent
            # of one another:
            #
            #  1. the email must be PROVIDER-VERIFIED — Google's own
            #     `email_addresses[].verified`, never the raw self-asserted
            #     `extra_data["email"]` claim above. Otherwise anyone could
            #     assert an address they don't control and ride someone
            #     else's invite/membership straight past the gate.
            #  2. the (now verified) email must have real workspace
            #     standing: `email_admitted_outside_domain` is true iff it
            #     already belongs to a user holding a WorkspaceMembership
            #     (e.g. a previously-accepted invitee — otherwise they'd be
            #     403'd on every login after the one where they accept), OR
            #     there is a currently-live invite for it. Neither check
            #     creates or touches a WorkspaceMembership by itself — the
            #     ONLY path that does is `accept_invite`, called explicitly
            #     by the user after signing in. So admitting the login here
            #     can only ever let an already-authorized-or-invited human
            #     reach the app; it can never itself grant new access.
            admitted_outside_domain = (
                bool(email)
                and email in self._verified_emails(sociallogin)
                and email_admitted_outside_domain(email)
            )
            if not admitted_outside_domain:
                self._refuse(request, sociallogin, email)

        elif email not in self._verified_emails(sociallogin):
            # The allowlist vouches for an address only when the PROVIDER says
            # it belongs to this account; a Google account can carry an
            # unverified address at any domain.
            self._refuse(request, sociallogin, email)
        elif not self._managed_by_allowed_domain(sociallogin):
            # A verified address at an allowlisted domain is not yet proof that
            # the domain issued the account: anyone who can receive mail there
            # can register a CONSUMER Google account for it and verify it. Only
            # a Google Workspace account carries `hd` (its hosted domain), and
            # only the domain's own admin can make one.
            self._refuse(request, sociallogin, email, reason=self.NOT_WORKSPACE)

        agent_login = self._agent_login_landed_on(sociallogin, email)
        if agent_login is not None:
            # An agent's own Google account signs in as the agent's login, like any
            # account: the session has exactly the permissions the agent's tokens
            # already have, and every step-up-gated act stays refused to it
            # (`apps/passkeys/stepup.py::require_a_person`).
            if not sociallogin.is_existing:
                # The one user `_agent_login_landed_on` matched on this provider-verified
                # address; the JIT merge never connects onto an agent's login itself.
                sociallogin.connect(request, get_user_model().objects.get(pk=agent_login))
            return

        if admitted_outside_domain:
            # Never run the JIT-identity merge on this branch: it connects
            # to ANY single existing local `User` sharing this email,
            # including a non-allowlisted machine/service account (e.g. one
            # minted by `manage.py create_token --create-user --email
            # ...`). That connect is only safe when the domain allowlist
            # itself already vouched for the email (see the docstring
            # below) — it did not here, so an invite-admitted login must
            # never inherit an existing account's memberships or PAT-minting
            # rights.
            return

        self._connect_jit_identity(request, sociallogin, email)

    def save_user(self, request, sociallogin, form=None):
        """The account a social sign-up creates carries a PROVIDER-verified email.

        When the Google address already belongs to a `User`, allauth does not
        auto-sign-up: it shows its own signup form, whose email field the
        visitor fills in. Saved as typed, that let anyone who got past
        `pre_social_login` once (an invited guest) create an account at any
        unused allowlisted address — and the real owner's first Google sign-in
        later links onto it (`_connect_jit_identity`). Whatever path reaches
        here, the address saved must be one Google vouched for on this login.
        """
        if form is not None and hasattr(form, "cleaned_data"):
            chosen = form.cleaned_data.get("email") or ""
        else:
            chosen = getattr(sociallogin.user, "email", "") or ""
        chosen = chosen.strip().lower()
        if not chosen or chosen not in self._verified_emails(sociallogin):
            logger.warning("social signup refused: email is not provider-verified")
            self._refuse(request, sociallogin, chosen)
        return super().save_user(request, sociallogin, form=form)

    #: Why a sign-in was refused, for the page (`templates/auth/domain_rejected.html`).
    NOT_ALLOWED = "not_allowed"
    NOT_WORKSPACE = "not_workspace"
    TOKEN_TEST_ONLY = "token_test_only"

    @staticmethod
    def _token_next(request, sociallogin) -> None:
        """The ID-token sign-in has no OAuth state to carry where to go next, so it takes
        `next` from the form, a path on this site only (as allauth's own `next` is)."""
        nxt = (request.POST.get("next") or "").strip()
        if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                                    require_https=request.is_secure()):
            sociallogin.state = {**(sociallogin.state or {}), "next": nxt}

    @staticmethod
    def _refuse(request, sociallogin, email, *, reason=NOT_ALLOWED):
        if reason != CustomSocialAccountAdapter.NOT_ALLOWED:
            logger.warning("social login refused: %s", reason)
        response = render(
            request,
            "auth/domain_rejected.html",
            {
                "email": email,
                "reason": reason,
                "allowed_domain": ", ".join(allowed_email_domains()),
                "next": (sociallogin.state or {}).get("next") or "",
            },
            status=403,
        )
        raise ImmediateHttpResponse(response)

    @staticmethod
    def _managed_by_allowed_domain(sociallogin) -> bool:
        """Google's `hd` claim (the account's Google Workspace domain) names an
        allowlisted domain. Google sends it on every sign-in of a Workspace
        account, read fresh from this login's ID token, so an account linked
        before this check carries it as well. A consumer account has none."""
        allowed = allowed_email_domains()
        if not allowed:  # no allowlist (dev): there is no domain to be managed by
            return True
        hd = str((sociallogin.account.extra_data or {}).get("hd") or "").strip().lower()
        return bool(hd) and hd in allowed

    @staticmethod
    def _agent_login_landed_on(sociallogin, email) -> int | None:
        """The agent login this sign-in would open a session as, if any: an account
        already linked to one, or the one user `_connect_jit_identity` would link."""
        User = get_user_model()
        if sociallogin.is_existing:
            pk = sociallogin.user.pk
            return pk if User.objects.filter(pk=pk, agent_identity__isnull=False).exists() else None
        if not email:
            return None
        matches = list(User.objects.filter(email__iexact=email)
                       .values_list("pk", flat=True)[:2])
        if len(matches) == 1 and User.objects.filter(pk=matches[0], agent_identity__isnull=False).exists():
            return matches[0]
        return None

    @staticmethod
    def _verified_emails(sociallogin) -> set[str]:
        """The set of emails the PROVIDER (not the caller) vouches for —
        never trust `sociallogin.account.extra_data`'s raw claim in place of
        this."""
        return {e.email.strip().lower() for e in sociallogin.email_addresses if e.verified}

    @staticmethod
    def _connect_jit_identity(request, sociallogin, email):
        """Merge a JIT-provisioned delegated-identity user (bare `User` + a
        verified allauth `EmailAddress`) with a later real Google login for the
        same human, instead of letting allauth's own duplicate-email path fork
        or block a second account.

        Nothing mints these: arrival never creates an account. This path stays
        because the ROWS minted earlier (by a host asserting an email) are still
        in the database, and the first real Google login for
        one of those people still has to land on their existing user rather
        than fork a second.

        Safe specifically because, by this point: (1) the domain allowlist
        check above has already passed — this is a Dimagi Google account, not
        an arbitrary self-asserted email — and this method is never reached
        on the invite-admitted branch (see `pre_social_login`), which is the
        one case where that would no longer hold; (2) we only trust an email
        the *provider* (Google) marked verified on `sociallogin.email_addresses`,
        never a bare claim. `is_existing` guards against re-connecting an
        already-linked SocialAccount.
        """
        if sociallogin.is_existing:
            return
        if email not in CustomSocialAccountAdapter._verified_emails(sociallogin):
            return
        User = get_user_model()
        matches = list(User.objects.filter(email__iexact=email)[:2])
        # Never onto an agent's login (`pre_social_login` refuses that sign-in
        # before it gets here; this keeps the merge itself from ever doing it).
        if len(matches) == 1 and not hasattr(matches[0], "agent_identity"):
            user = matches[0]
            if user.has_usable_password() and not EmailAddress.objects.filter(
                    user=user, email__iexact=email, verified=True).exists():
                # A password set on an account whose mailbox nobody has proved (a signup
                # abandoned before its code) is the signer-up's, not this person's: the
                # Google owner of the address must not inherit a password someone else knows.
                logger.warning("jit merge: dropped an unproven password on user=%s", user.pk)
                user.set_unusable_password()
                user.save(update_fields=["password"])
            sociallogin.connect(request, user)


def admits_password_sign_in(user) -> bool:
    """The login gate for a password sign-in — the SAME rule Google's is held to.

    An address on the allowlist, or one with workspace standing outside it
    (`email_admitted_outside_domain`: a membership, a live invite, or a domain a workspace
    proved it controls). Where Google's gate trusts an address because Google verified it,
    a password account's address is verified by a code mailed to it (mandatory
    verification, `ACCOUNT_EMAIL_VERIFICATION`), before the sign-in completes.

    Never an agent's login: an agent signs in with its own Google account or its tokens,
    and a password on its account would be a second door nobody watches. Never an inactive
    account. Run on EVERY password sign-in, so removing someone's standing closes their
    next sign-in exactly as it does for Google."""
    if user is None or not user.is_active:
        return False
    if get_user_model().objects.filter(pk=user.pk, agent_identity__isnull=False).exists():
        return False
    email = (user.email or "").strip().lower()
    if not email:
        return False
    return email_in_allowlist(email) or email_admitted_outside_domain(email)


#: allauth mail canopy sends, and nothing else: each password flow's own message (a reset
#: link, a mailbox code) and the security notices about a change to a sign-in method.
_SENT_MAIL = frozenset({
    "account/email/password_reset_key",
    "account/email/email_confirmation",
    "account/email/email_confirmation_signup",
    "account/email/password_changed",
    "account/email/password_set",
    "account/email/password_reset",
    "mfa/email/totp_activated",
    "mfa/email/totp_deactivated",
    "mfa/email/recovery_codes_generated",
})


class CustomAccountAdapter(DefaultAccountAdapter):
    """Email + password sign-in, held to Google's admission gate and a second factor.

    - **Signup is invite-only** (`is_open_for_signup`): open only to a browser that came
      through a live invite's password-account link (`apps/common/password_auth.py`).
      Allauth's URLconf is mounted whole; an open `/accounts/signup/` would let a stranger
      register any address with a password of their choosing. allauth's social adapter
      would inherit this answer for first-time Google sign-in, which is why
      `CustomSocialAccountAdapter.is_open_for_signup` overrides it.
    - **Every password sign-in re-runs the login gate** (`pre_login`,
      `admits_password_sign_in`), refuses an address that signs in with Google only
      (`auth_domains.must_sign_in_with_google`), then mailbox verification, then the second factor
      (`get_login_stages`); `apps/common/mfa_enforcement.py` confines a session that has
      none yet to enrolling one.
    - **Mail is an allowlist** (`send_mail`): a new allauth message fails closed.
    """

    def is_open_for_signup(self, request):
        return signup_invite(request) is not None

    def pre_login(self, request, user, **kwargs):
        response = super().pre_login(request, user, **kwargs)
        if response is not None:
            return response
        if "sociallogin" in (kwargs.get("signal_kwargs") or {}):
            return None  # Google's own gate ran in `CustomSocialAccountAdapter.pre_social_login`
        if not admits_password_sign_in(user):
            logger.warning("password sign-in refused by the login gate: user=%s", user.pk)
            clear_login(request)
            return render(request, "auth/domain_rejected.html", {
                "email": user.email, "reason": CustomSocialAccountAdapter.NOT_ALLOWED,
                "allowed_domain": ", ".join(allowed_email_domains()), "password": True,
            }, status=403)
        if must_sign_in_with_google(user.email):
            # An allowlisted address signs in with its organisation's Google account, so
            # turning that account off closes canopy too. A password stored before this
            # rule is kept, never deleted, and never opens a session. Reached only with the
            # right password: an unknown address or a wrong one gets the form's usual error.
            logger.warning("password sign-in refused: user=%s signs in with Google", user.pk)
            clear_login(request)
            return use_google_page(request, user.email, next_url=kwargs.get("redirect_url") or "")
        return None

    def get_login_stages(self):
        # allauth.mfa's challenge, minus Google sign-ins (`mfa_enforcement.PasswordSecondFactorStage`).
        return ["apps.common.mfa_enforcement.PasswordSecondFactorStage"
                if path == "allauth.mfa.stages.AuthenticateStage" else path
                for path in super().get_login_stages()]

    def is_reauthentication_required(self, *, app: str, **kwargs) -> bool:
        """Changing a password or a second factor needs a fresh proof. A sign-in in the
        last few minutes is one (the session just proved it), and for a person who signs
        in only with Google — no password, no factor to re-enter — so is a fresh Google
        sign-in (`get_reauthentication_methods`)."""
        if context.request is not None and signed_in_recently(
                context.request, account_settings.REAUTHENTICATION_TIMEOUT):
            return False
        return True

    def get_reauthentication_methods(self, user):
        methods = super().get_reauthentication_methods(user)
        google = None
        if user.is_authenticated and user.socialaccount_set.filter(provider="google").exists():
            google = {"id": "google", "description": "Sign in with Google again",
                      "url": reverse("canopy_reauthenticate_google")}
        if user.is_authenticated and must_sign_in_with_google(user.email or ""):
            # A password stored before the Google-only rule is kept, unused: it never opens a
            # session, so it never re-proves one either. Google first — it is how they sign in
            # (allauth sends a re-authentication to the first method).
            methods = [m for m in methods if m["id"] != "reauthenticate"]
            return [google, *methods] if google else methods
        if google:
            methods.append(google)
        return methods

    def reauthenticate(self, user, password):
        # The password form itself, should anything reach it: a Google-only address's
        # stored password proves nothing (`get_reauthentication_methods`).
        if must_sign_in_with_google(user.email or ""):
            return False
        return super().reauthenticate(user, password)

    def get_client_ip(self, request):
        # The ONE reader of X-Forwarded-For (tests/test_client_ip_is_read_once.py): behind
        # the ALB, allauth's own REMOTE_ADDR would make every per-IP limit one global one.
        ip = client_ip(request)
        if not ip:
            raise PermissionDenied("Unable to determine client IP address")
        return ip

    def send_password_reset_mail(self, user, email, context):
        # A reset changes a password; it never makes one. An account that signs in only
        # with Google adds a password from its settings, signed in and re-authenticated —
        # never through its inbox, which would make the inbox a way to give a Google
        # account a door that skips Google. The page reads the same either way.
        if not user.has_usable_password():
            logger.info("password reset not sent: user=%s has no password", user.pk)
            return None
        if must_sign_in_with_google(user.email):
            # Its password can no longer sign in, and a reset must not make it one that does.
            logger.info("password reset not sent: user=%s signs in with Google", user.pk)
            return None
        return super().send_password_reset_mail(user, email, context)

    def is_safe_url(self, url):
        # allauth's own check trusts every host in ALLOWED_HOSTS, and labs runs
        # with ALLOWED_HOSTS=["*"] (the ALB health-checks by IP) — so any
        # `?next=https://evil.example` passed, an open redirect off the sign-in
        # page. Trust a relative URL, the host this request came in on, and
        # canopy's own named addresses; never ALLOWED_HOSTS.
        from urllib.parse import urlparse

        from django.conf import settings
        from django.utils.http import url_has_allowed_host_and_scheme

        allowed = set()
        for base in (getattr(settings, "CANOPY_PUBLIC_BASE_URL", ""),
                     getattr(settings, "CANOPY_IDENTITY_BASE_URL", ""),
                     *(getattr(settings, "CANOPY_FORMER_BASE_URLS", None) or ())):
            host = urlparse(base or "").netloc
            if host:
                allowed.add(host)
        from allauth.core import context

        request = context.request
        if request is not None:
            try:
                allowed.add(request.get_host())
            except Exception:  # noqa: BLE001 — a bad Host header earns no trust
                pass
        return url_has_allowed_host_and_scheme(url, allowed_hosts=allowed)

    def send_mail(self, template_prefix, email, context):
        # The one method every allauth send goes through, so it is an allowlist: a new
        # allauth message fails closed. Never "no account with that address" (it would
        # let anyone make canopy mail an arbitrary address) or "that account already
        # exists"; a reset link only to an account that has a password
        # (`send_password_reset_mail`).
        if template_prefix not in _SENT_MAIL:
            logger.warning("suppressed allauth mail %r", template_prefix)
            return None
        return super().send_mail(template_prefix, email, context)
