"""A workspace app's page framed on a host site: the one exchange that lets it draw.

`/embed/app` (`apps/embedding/views_embed.py::embed_app`) is the shell a registered host site frames;
the site's page hands it, over `postMessage`, the same delegated token its chat widget uses. That
token reaches only the site's chat (`apps/embedding/delegation.py`), never an app. So the frame
exchanges it here for a second token, `DelegatedToken.app_scope`, that reaches ONE app's own use
routes (`delegation.reaches_app`) and nothing else — not even the chat.

What is checked, as on canopy itself:

* the token is a SITE's delegated token (never a session, a PAT, a contact's, canopy's own panel's,
  or an app-scoped one: no exchange chains);
* the site is registered in the app's own workspace and has frame origins (else it could not frame
  the page anyway);
* the person may open the app (`_installation`: a member, or an app member its scope names) and the
  page (a member page whose role they hold).

The new token lives no longer than the site's token, carries its assurance and runner requirements,
and dies with the site's registration like every delegated token (`DelegatedToken.lookup`). Design:
docs/architecture/embedding-app-pages.md.
"""
from __future__ import annotations

from datetime import timedelta

from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.embedding.audit import record as audit
from apps.embedding.rate_limit import MintRateLimitError, check_mint_limit
from apps.tokens.models import DelegatedToken, EmbedAuditLog

from . import access
from .api import _installation
from .models import LIVE
from . import services

router = Router(auth=session_auth, tags=["embed"])

#: As the chat widget's token (`embed_api.TOKEN_TTL_SECONDS`), and never past the site's own.
APP_TOKEN_TTL_SECONDS = 15 * 60


class EmbedAppTokenIn(Schema):
    workspace: str
    key: str
    page: str


class EmbedAppTokenOut(Schema):
    token: str
    expires_at: str
    #: The person the page is drawn for (the page's `scope.viewer`).
    viewer_email: str
    viewer_name: str


def _site_token(request: HttpRequest) -> DelegatedToken:
    header = request.META.get("HTTP_AUTHORIZATION", "")
    raw = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    tok = DelegatedToken.lookup(raw) if raw.startswith(DelegatedToken.PREFIX) else None
    if (tok is None or getattr(request, "delegated_app", None) is None or tok.app_scope or tok.own_panel
            or tok.user_id != getattr(request.user, "pk", None)):
        raise HttpError(403, "this exchange takes the delegated token a host site's page was given for "
                             "its visitor, and nothing else")
    return tok


@router.post("/embed/app-token", response=EmbedAppTokenOut,
             summary="Exchange a host site's token for one framed app page's")
@gate("member", "app-guest", kind="ephemeral-credential",
      viewer_write="anyone who may open the app's page may draw it on a site registered in its workspace",
      step_up="the token is exchanged from the site's own delegated token, never from a browser session")
def embed_app_token(request: HttpRequest, payload: EmbedAppTokenIn) -> EmbedAppTokenOut:
    """For a workspace app's page framed on a host site (`/embed/app`): exchange the site's
    delegated token for one that reaches that app's own routes, as you, and nothing else.

    The site must be registered in the app's workspace with frame origins, and you must be able
    to open the page on canopy (a member of the workspace, or a member of the app, holding the
    page's role). The token lives at most as long as the site's.
    """
    site_tok = _site_token(request)
    site = site_tok.app
    if site.workspace_id != payload.workspace or not site.frame_origins():
        raise HttpError(404, f"the site '{site.name}' is not registered to frame pages of '{payload.workspace}'")
    inst = _installation(request, payload.workspace, payload.key, guest_ok=True)
    if not inst.enabled:
        raise HttpError(404, f"no app '{payload.key}' in '{payload.workspace}'")
    manifest = services.manifest_for(inst, LIVE)
    roles = access.roles_for(request.user, inst, manifest)
    page = next((p for p in manifest["pages"] if p["slug"] == payload.page), None)
    if page is None or page["audience"] != "member":
        raise HttpError(404, f"the app '{inst.name}' has no page '{payload.page}' to show here")
    if page["role"] not in roles:
        raise HttpError(403, f"you can't open “{page['title']}” in {inst.name}: it needs its {page['role']} role")
    try:
        check_mint_limit(request.user.pk)
    except MintRateLimitError as exc:
        audit(event=EmbedAuditLog.MINT, request=request, app=site, subject=request.user,
              ok=False, reason="rate_limited")
        raise HttpError(429, str(exc))
    scope = f"{inst.workspace_id}/{inst.key}"
    expires_at = min(site_tok.expires_at, timezone.now() + timedelta(seconds=APP_TOKEN_TTL_SECONDS))
    raw, token = DelegatedToken.issue(app=site, user=request.user, ttl_seconds=APP_TOKEN_TTL_SECONDS,
                                      assurance=site_tok.assurance,
                                      runner_requirements=site_tok.runner_requirements or (),
                                      app_scope=scope, expires_at=expires_at)
    audit(event=EmbedAuditLog.MINT, request=request, app=site, subject=request.user,
          detail=f"app_scope={scope} page={payload.page[:40]!r}")
    user = request.user
    return EmbedAppTokenOut(token=raw, expires_at=token.expires_at.isoformat(), viewer_email=user.email or "",
                            viewer_name=(user.get_full_name() or user.username or "")[:200])
