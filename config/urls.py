"""
URL configuration for canopy-web project.
"""
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.generic import RedirectView

from apps.agents.views import RETIRED_INTERFACE_PATH, retired_interface_route
from apps.api.api import api as api_v2
from apps.common import admin_access, password_auth
from apps.passkeys import mfa_views
from apps.api.views import redoc_docs, scalar_docs
from apps.harness.views import download_runner, runner_app_home
from apps.agent_definitions import git_http
from apps.plugins import views as plugin_views
from apps.reviews.views import review_page
from apps.slack import views as slack_views
from apps.slack import views_auth as slack_auth
from apps.tokens.cli_authorize_views import cli_authorize as views_cli_authorize
from apps.tokens.cli_authorize_views import cli_token as views_cli_token
from apps.tokens.mint_session import mint_session
from apps.connections.views import connections_callback, connections_start
from apps.github_connect.views import github_connect_callback, github_connect_start
from apps.embedding.extension import ext_panel
from apps.common.site_verification import google_site_verification
from apps.embedding.views_embed import embed_app, embed_app_js, embed_chat, embed_sign_off, embed_widget_js
from apps.contacts import hcp_oauth_views
from apps.host_grants.site_claude import anthropic_api
from apps.oauth_server import views as views_mcp_oauth
from apps.oauth_server import views_oauth
from apps.oauth_server.views_oauth import client_metadata as oauth_client_metadata
from apps.oauth_server.views_oauth import jwks as oauth_jwks
from apps.walkthroughs.streaming import walkthrough_content as views_walkthrough_content
from config import crawlers
from config.views import FLAT_ARTIFACT_PATH, csrf_view, flat_artifact_gone, health_check, spa_view

# The admin opens to a complete browser session only: no password form of its own.
admin_access.install()

handler404 = "apps.api.views.not_found"

urlpatterns = [
    path("admin/", admin.site.urls),
    # allauth's own address page would let someone make a second address their primary, or
    # drop the one they sign in with. Addresses are managed in Settings (contacts/address_proof.py).
    path("accounts/email/", RedirectView.as_view(url="/settings/account#contact-details")),
    # Password accounts (apps/common/password_auth.py): made from a live invite, and a
    # password set only behind a second factor, never for an allowlisted address (it signs in
    # with Google: auth_domains.must_sign_in_with_google); a Google-only person re-authenticates by Google.
    path("accounts/invite/<str:token>/", password_auth.invite_signup, name="canopy_invite_signup"),
    path("accounts/password/set/", password_auth.set_password, name="account_set_password"),
    path("accounts/password/change/", password_auth.change_password, name="account_change_password"),
    path("accounts/reauthenticate/google/", password_auth.reauthenticate_with_google,
         name="canopy_reauthenticate_google"),
    # allauth.mfa's two-factor page and sign-in challenge, with canopy's one passkey list
    # (apps/passkeys) as a second factor beside the authenticator app (apps/passkeys/mfa_views.py).
    path("accounts/2fa/", mfa_views.index, name="mfa_index"),
    path("accounts/2fa/authenticate/", mfa_views.authenticate, name="mfa_authenticate"),
    # ...and its "deactivate the app", which keeps the recovery codes while a passkey stands behind them.
    path("accounts/2fa/totp/deactivate/", mfa_views.deactivate_totp, name="mfa_deactivate_totp"),
    path("accounts/", include("allauth.urls")),
    path("health/", health_check, name="health-check"),
    path("api/csrf/", csrf_view, name="csrf"),
    # The Canopy Runner desktop app's window: redirects to the page you chose.
    path("runner-app/", runner_app_home, name="runner-app-home"),
    # Canopy Runner installers: signed in → 302 to a short-lived presigned URL
    # for the deployed runner version's installer (apps/harness/runner_releases.py).
    # Before the SPA catch-all.
    path("download/runner/<str:platform>", download_runner, name="download-runner"),
    path("api/debug/mint-session/", mint_session, name="debug-mint-session"),
    path("auth/cli/authorize/", views_cli_authorize, name="cli_authorize"),
    path("auth/cli/token/", views_cli_token, name="cli_token"),
    # The GitHub App connect flow. Bare views (redirects + session), and
    # deliberately NOT public: the callback exists to bind a GitHub grant to a
    # canopy identity, so there is nothing to do without a logged-in user.
    # The callback path is registered on the GitHub App itself, so it cannot be
    # renamed without editing the app registration too.
    path("auth/github/start/", github_connect_start, name="github_connect_start"),
    path("auth/github/callback/", github_connect_callback, name="github_connect_callback"),
    # Server-held OAuth connections (Salesforce first), for a person or an agent.
    # Bare views like the GitHub ones; login required, not public.
    path("auth/connections/<str:provider>/<str:workspace>/start/", connections_start, name="connections_start"),
    path("auth/connections/<str:provider>/<str:workspace>/callback/", connections_callback,
         name="connections_callback"),
    # canopy's OAuth CLIENT identity (host grant contract v1): the Client ID
    # Metadata Document — whose URL IS canopy's client_id — and the JWKS it
    # names. Bare views because the URL is the identifier a host allowlists;
    # public (a host must read them before trusting anything) and carrying
    # public keys only. See apps/oauth_server/views_oauth.py.
    # Google site verification for canopy's domain (apps/common/site_verification.py).
    re_path(r"^(?P<name>google[0-9a-f]{16}\.html)$", google_site_verification, name="google-site-verification"),
    # What crawlers may read: Google Search, the public site only; no AI crawler (config/crawlers.py).
    path("robots.txt", crawlers.robots_txt, name="robots-txt"),
    path("sitemap.xml", crawlers.sitemap_xml, name="sitemap-xml"),
    path("oauth/client.json", oauth_client_metadata, name="oauth-client-metadata"),
    path("oauth/jwks.json", oauth_jwks, name="oauth-jwks"),
    # canopy-web as a HOST of its own MCP (apps/host_grants/self_host.py): the
    # jwt-bearer token endpoint, the host signing key's public half, and the
    # RFC 8414 / RFC 9728 documents. All 503 until CANOPY_HOST_SIGNING_KEY and
    # the client keys are set. Public, like the two above.
    path("oauth/token", views_oauth.token, name="oauth-token"),
    # Signing a person's MCP client in (apps/oauth_server/mcp_oauth.py).
    path("oauth/register", views_mcp_oauth.register, name="oauth-register"),
    path("oauth/authorize", views_mcp_oauth.authorize, name="oauth-authorize"),
    path("oauth/probe", views_oauth.probe, name="oauth-probe"),
    path("oauth/host/jwks.json", views_oauth.host_jwks, name="oauth-host-jwks"),
    # canopy's own signed site.json, beside its keys and at the root where canopy
    # looks for any site's (canopy_sdk.site.WELL_KNOWN_PATH).
    path("oauth/host/site.json", views_oauth.host_site_document, name="oauth-host-site"),
    path(".well-known/canopy-site.json", views_oauth.host_site_document),
    # The HCP service (apps/contacts/hcp_oauth.py): an OAuth 2.0 authorization
    # server for apps canopy does not operate, issuer <origin>/api/hcp. Bare views
    # (HTML consent, form-encoded token/revoke), declared before the Ninja mount so
    # /api/ does not swallow them. Its RFC 8414 document is at both the path-
    # inserted address and under the issuer. Public, like the documents below;
    # authorize signs the person in itself.
    path("api/hcp/oauth/authorize", hcp_oauth_views.authorize, name="hcp-oauth-authorize"),
    path("api/hcp/oauth/token", hcp_oauth_views.token, name="hcp-oauth-token"),
    path("api/hcp/oauth/revoke", hcp_oauth_views.revoke, name="hcp-oauth-revoke"),
    path("api/hcp/.well-known/oauth-authorization-server", hcp_oauth_views.metadata),
    path(".well-known/oauth-authorization-server/api/hcp", hcp_oauth_views.metadata),
    path("api/hcp/.well-known/mcp-manifest", hcp_oauth_views.mcp_manifest),
    # Anthropic's API for an authorized host site (apps/host_grants/site_claude.py). A bare
    # async view: it relays a stream, and its schema is Anthropic's, not canopy's.
    path("api/sites/anthropic/<path:path>", anthropic_api, name="site-claude"),
    path(".well-known/hcp-configuration", hcp_oauth_views.root_discovery),
    path(".well-known/oauth-authorization-server", views_oauth.authorization_server_metadata),
    path(".well-known/oauth-authorization-server/<path:rest>", views_oauth.authorization_server_metadata),
    path(".well-known/oauth-protected-resource", views_oauth.protected_resource_metadata),
    path(".well-known/oauth-protected-resource/<path:rest>", views_oauth.protected_resource_metadata),
    # The embed shell — the ONE framable canopy page. A bare view because it
    # sets per-request response headers (frame-ancestors from the app's
    # registered origins) and is X-Frame-Options-exempt; see
    # apps/embedding/views_embed.py for why the exemption is safe. Declared before
    # the SPA catch-all, whose negative lookahead does not exclude `embed/`.
    path("embed/chat", embed_chat, name="embed-chat"),
    # The same shell on one site sign-off (canopy.signOff in the widget).
    path("embed/sign-off", embed_sign_off, name="embed-sign-off"),
    # The loader a host names in its <script> tag. Served from the frontend
    # build like index.html is, not via staticfiles — this is the one URL third
    # parties hard-code, so it must not move with a static prefix.
    path("embed/widget.js", embed_widget_js, name="embed-widget-js"),
    # One page of a workspace app, framed by a registered host site (canopy.mountApp), and its
    # loader: the same shell and policy as the chat (apps/embedding/views_embed.py::embed_app).
    path("embed/app", embed_app, name="embed-app"),
    path("embed/app.js", embed_app_js, name="embed-app-js"),
    # The browser extension's side panel: framable ONLY by the allowed extension origins
    # (apps/embedding/extension.py). Before the SPA catch-all, which would answer it with
    # X-Frame-Options: DENY.
    re_path(r"^ext/panel/?$", ext_panel, name="ext-panel"),
    # A walkthrough's bytes, under its workspace like its page. <str:> (not
    # <uuid:>) so a malformed id is handled by the view (bare 404) instead of
    # falling through to the SPA catch-all and painting the whole app inside a
    # failed content embed. The view 404s any id it can't resolve, and any id
    # that does not live in `ws`.
    path(
        "w/<str:ws>/walkthrough/<str:wid>/content",
        views_walkthrough_content,
        name="walkthrough-content",
    ),
    # The retired review page: forwards to the review's storyboard (a findings
    # review, which has no narrative, still gets the SPA). Before the SPA
    # catch-all so a plain HTTP client follows the same redirect a browser does.
    re_path(r"^w/(?P<ws>[^/]+)/review/(?P<rid>[^/]+)/?$", review_page, name="review-page"),
    # One personal catalog of agent plugins for Claude Code, `canopy-agents`
    # (docs/architecture/plugin-marketplace.md). Bare view: Claude Code fetches
    # this exact address, and it self-enforces auth (401). Not under /agents/,
    # which is the SPA's /agents/* tenant redirect.
    path("plugins/marketplace.json", plugin_views.marketplace_json, name="plugin-marketplace"),
    # A stored agent's repository, read-only over git's smart HTTP
    # (apps/agent_definitions/git_http.py). Bare view: git asks for these exact
    # addresses and speaks pkt-lines, and it self-enforces auth (401 with Basic).
    re_path(r"^git/(?P<ws>[^/]+)/(?P<slug>[^/]+)\.git/(?P<rest>.*)$", git_http.serve, name="agent-git"),
    # The retired per-workspace marketplace + archive URLs: 410 naming the new one.
    path("w/<str:ws>/marketplace.json", plugin_views.moved, name="plugin-marketplace-moved"),
    re_path(r"^w/[^/]+/plugins/", plugin_views.moved, name="plugin-archive-moved"),
    # The flat artifact addresses — /walkthrough/…, /review/…, /share/… — and
    # the pre-tenancy /w/<uuid>/… ones are GONE: one URL per artifact, under its workspace, and nothing
    # forwarded. A plain 404 that says so, served before the SPA catch-all so
    # the app shell never renders under a dead link.
    re_path(FLAT_ARTIFACT_PATH, flat_artifact_gone, name="flat-artifact-gone"),
    # Slack channel (apps/slack). The webhooks are signed POSTs whose raw
    # body must be read for the signature, so they are bare views registered
    # BEFORE the Ninja `api/` mount; the browser legs need a login, like the
    # GitHub flow above. The callback path is registered on the Slack app.
    path("api/slack/events", slack_views.events, name="slack_events"),
    path("api/slack/commands", slack_views.commands, name="slack_commands"),
    path("api/slack/interactions", slack_views.interactions, name="slack_interactions"),
    path("auth/slack/install/", slack_auth.install, name="slack_install"),
    path("auth/slack/callback/", slack_auth.oauth_callback, name="slack_oauth_callback"),
    path("auth/slack/link/", slack_auth.link, name="slack_link"),
    # The retired agent `interface` routes: 410 naming what replaced them. A bare view, so they
    # are in neither OpenAPI nor the MCP tools, which are generated from it.
    re_path(RETIRED_INTERFACE_PATH, retired_interface_route, name="agent-interface-retired"),
    path("api/", api_v2.urls),
    path("api/docs/", scalar_docs, name="api_docs_scalar"),
    path("api/redoc/", redoc_docs, name="api_docs_redoc"),
    # Catch-all: serve the SPA for any non-API route (last).
    #
    # `assets/` is excluded, and that exclusion is load-bearing. Those paths are
    # content-hashed bundles, and every deploy rehashes them — so a browser
    # holding a cached index.html (the service worker precaches it) asks for a
    # filename that no longer exists on the server. WhiteNoise passes the miss
    # through, and without this the catch-all answered a `.js` request with
    # index.html at `200 text/html`. The browser cannot parse HTML as a module,
    # so the app rendered a WHITE PAGE until a force-refresh, with no error a
    # user could act on.
    #
    # A 404 is the honest answer to "that bundle is gone", and it is one the
    # client can handle: the request fails visibly rather than half-succeeding.
    re_path(
        r"^(?!api/|admin/|accounts/|health/|static/|auth/|assets/|oauth/|\.well-known/).*$",
        spa_view,
        name="spa",
    ),
]
