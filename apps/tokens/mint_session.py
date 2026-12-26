"""POST /api/debug/mint-session/ — a Django session cookie from a token.

What a minted session means to the rest of the app (it is still a machine) is
`apps/common/views_debug.py`; this is the view that makes one, and `is_live`, asked on every
request (`MintedSessionMiddleware`) and socket (`realtime/channels_auth.py`): the session works
only while the token that opened it does. `SESSION_SAVE_EVERY_REQUEST` renews the cookie, so its
own expiry is an idle limit, never the end of a session in use."""
import json
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.common.views_debug import DEBUG_SESSION_MARKER, is_minted

from .kinds import PAT, of_request
from .middleware import minting_refusal
from .models import PersonalToken

DEFAULT_TTL_SECONDS = 24 * 3600  # 24 hours
MAX_TTL_SECONDS = 7 * 24 * 3600  # 1 week


def _cookie_name() -> str:
    return getattr(settings, "SESSION_COOKIE_NAME", "sessionid")


def is_live(session) -> bool:
    """Whether a session a token opened may still be used; True for a person's own session.

    One opened by a personal access token lives while that token does. Any other (minted
    from a browser session, or with no token recorded) ends `MAX_TTL_SECONDS` after it was
    minted, however much it is used."""
    marker = session.get(DEBUG_SESSION_MARKER)
    if not marker:
        return True
    if not isinstance(marker, dict):
        return False
    now = timezone.now()
    if marker.get("token_id"):
        return PersonalToken.objects.filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now), pk=marker["token_id"],
            revoked_at__isnull=True, user_id=session.get("_auth_user_id")).exists()
    try:
        minted_at = datetime.fromisoformat(marker.get("minted_at") or "")
        return now < minted_at + timedelta(seconds=MAX_TTL_SECONDS)
    except (TypeError, ValueError):
        return False


class MintedSessionMiddleware:
    """Signs out a session whose token has ended. After `AuthenticationMiddleware`, before the
    bearer middleware, so a request that also carries a working token is judged by that."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.SESSION_COOKIE_NAME in request.COOKIES and not is_live(request.session):
            request.session.flush()
            request.user = AnonymousUser()
        return self.get_response(request)


def _token_id(request) -> int | None:
    kind = of_request(request)
    return request.auth_credential.get("id") if kind is not None and kind.name == PAT else None


@require_POST
def mint_session(request):
    """POST /api/debug/mint-session/

    Creates a new Django session authenticated as the caller. Returns the
    session key, a curl example, and the expiry timestamp.

    Body (optional): {"ttl_seconds": int} — clamped to MAX_TTL_SECONDS. The session
    also ends when the token that asked for it does.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Sign in required."}, status=401)
    # A cookie living a week, minted from an hour-long OAuth token or a site's
    # delegated token, would outlive both — and escape the site's surface limit. A turn's
    # or machine's login may (an agent looks at its pages in a real browser): the session
    # ends with it. A session never mints a session.
    refused = minting_refusal(request, locked=not is_minted(request.session))
    if refused:
        return JsonResponse({"detail": refused}, status=403)

    try:
        body = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError:
        body = {}

    try:
        ttl = int(body.get("ttl_seconds", DEFAULT_TTL_SECONDS))
    except (TypeError, ValueError):
        ttl = DEFAULT_TTL_SECONDS
    ttl = max(60, min(ttl, MAX_TTL_SECONDS))

    user = request.user
    session = SessionStore()
    session["_auth_user_id"] = str(user.pk)
    session["_auth_user_backend"] = (
        getattr(user, "backend", None)
        or settings.AUTHENTICATION_BACKENDS[0]
    )
    session["_auth_user_hash"] = user.get_session_auth_hash()
    session[DEBUG_SESSION_MARKER] = {
        "minted_at": timezone.now().isoformat(),
        "minted_for_email": user.email,
        "token_id": _token_id(request),
    }
    session.set_expiry(ttl)
    session.save()

    cookie_name = _cookie_name()
    origin = f"{request.scheme}://{request.get_host()}"
    curl_example = (
        f'curl -H "Cookie: {cookie_name}={session.session_key}" '
        f'{origin}/api/agents/'
    )

    return JsonResponse({
        "cookie_name": cookie_name,
        "cookie_value": session.session_key,
        "origin": origin,
        "expires_at": (
            timezone.now() + timezone.timedelta(seconds=ttl)
        ).isoformat(),
        "ttl_seconds": ttl,
        "email": user.email,
        "curl_example": curl_example,
    })
