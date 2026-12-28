"""
Base Django settings for canopy-web.

Common settings shared across all environments.
"""
import re
import sys
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

from config.static_cache import add_cache_headers

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Add canopy submodule to sys.path if it exists
CANOPY_DIR = BASE_DIR / "canopy"
if CANOPY_DIR.exists():
    sys.path.insert(0, str(CANOPY_DIR))

# Environment
env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
)

# Read .env file if it exists
env_file = BASE_DIR / ".env"
if env_file.exists():
    env.read_env(str(env_file))

# SECURITY WARNING: keep the secret key used in production secret!
# This is a shared, deliberately-insecure default so a fresh checkout can run
# `manage.py runserver` with zero setup — localhost signs nothing worth stealing,
# so devs do NOT each need their own key. It is NOT a real secret: the `django-
# insecure-` prefix is Django's own marker for exactly this. Production reads
# SECRET_KEY from the environment and production.py hard-fails if it ever sees
# this default (see the assertion there), so prod can never fall back to it.
INSECURE_DEV_SECRET_KEY = "django-insecure-change-me-in-production"
SECRET_KEY = env("SECRET_KEY", default=INSECURE_DEV_SECRET_KEY)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env("DEBUG")

ALLOWED_HOSTS = env("ALLOWED_HOSTS")

# Path to the canopy plugin source (skills/ agents/ commands/) read by
# apps.system to render the capability catalog at /system. In production the
# Docker build clones dimagi-internal/canopy into CANOPY_DIR; for local dev, point this
# at your installed plugin cache, e.g.
#   CANOPY_PLUGIN_PATH=~/.claude/plugins/cache/canopy/canopy/<version>
# When the path is absent the catalog renders empty with a warning (never 500s).
#
# The dimagi-internal/canopy marketplace repo NESTS the plugin under plugins/canopy/;
# a bare plugin checkout (the cache) has skills/ at its root. Auto-detect both.
def _resolve_canopy_plugin_path() -> str:
    explicit = env.str("CANOPY_PLUGIN_PATH", default="")
    if explicit:
        return explicit
    for cand in (CANOPY_DIR / "plugins" / "canopy", CANOPY_DIR):
        if (cand / "skills").is_dir():
            return str(cand)
    return str(CANOPY_DIR)


CANOPY_PLUGIN_PATH = _resolve_canopy_plugin_path()

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party
    "channels",
    "corsheaders",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    # The second factor every password sign-in needs (apps/common/mfa_enforcement.py).
    "allauth.mfa",
    # Local apps
    "apps.common",
    "apps.projects.apps.ProjectsConfig",
    "apps.issues",
    "apps.walkthroughs",
    "apps.tokens",
    "apps.github_connect",
    "apps.connections",
    "apps.oauth_server",
    "apps.mcp_apps_host",
    "apps.host_grants",
    "apps.embedding",
    "apps.reviews",
    "apps.runs",
    "apps.shareouts",
    "apps.dynamic_views",
    "apps.workspace_apps",
    "apps.local_apps",
    "apps.account_menu",
    "apps.meetings",
    "apps.listen",
    "apps.mcp",
    "apps.session_sharing",
    "apps.push",
    "apps.approvals",
    "apps.agent_definitions",
    "apps.agents",
    "apps.agent_runs",
    "apps.workspaces",
    "apps.timeline",
    "apps.system",
    "apps.pulse",
    "apps.products",
    "apps.harness",
    "apps.huddles",
    "apps.attention",
    "apps.threads",
    "apps.feedback",
    "apps.storyboards",
    "apps.beta_requests",
    "apps.realtime",
    "apps.canopy_sessions",
    "apps.brain",
    "apps.events",
    "apps.inbound",
    "apps.slack",
    "apps.contacts",
    "apps.retention",
    "apps.mail",
    "apps.admission",
    "apps.plugins",
    "apps.capabilities",
    "apps.agent_tasks",
    "apps.recipes",
    "apps.passkeys",
    # The canopy SDK's Django half (app label `canopy_host`): the single-use jti
    # table and the delegated-token table canopy-web uses as a HOST of its own
    # MCP (apps/host_grants/self_host.py). Its own tables, never `tokens`' —
    # `DelegatedToken` there is the embed widget's, a different credential.
    "canopy_sdk.django",
]

# The apps that keep a `migrations/max_migration.txt` (django-linear-migrations,
# installed by the development and test settings only): ours, not the SDK's, whose
# migrations ship in a published package.
FIRST_PARTY_APPS = [app for app in INSTALLED_APPS if app.startswith("apps.")]

MIDDLEWARE = [
    # First, so its clock covers every other middleware too.
    "apps.common.request_timing.SlowRequestLogMiddleware",
    # Outside everything that writes an answer, inside the clock (see module).
    "apps.common.compression.JsonGzipMiddleware",
    # Before anything that builds a URL: a request on the OLD address
    # (labs.connect.dimagi.com/canopy) is redirected or gets its prefix back.
    "apps.common.legacy_prefix.LegacyPrefixMiddleware",
    # MCP Apps sandbox proxy (apps/mcp_apps_host/views_mcp_apps.py): answered here,
    # before sessions/auth/CSRF, so a page that frames untrusted HTML can never
    # carry a Set-Cookie (SESSION_SAVE_EVERY_REQUEST would re-issue one).
    "apps.mcp_apps_host.views_mcp_apps.McpAppsSandboxMiddleware",
    # The dynamic-view frame (apps/dynamic_views/frame.py): same reason — it runs
    # generated code, so it is answered before sessions and can never set a cookie.
    "apps.dynamic_views.frame.DynamicViewFrameMiddleware",
    "apps.workspace_apps.bundles.BundleMiddleware",  # bundle pages' files: sessionless, like the frame
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "config.static_middleware.CanopyWhiteNoiseMiddleware",  # WhiteNoise, minus `/` (see module)
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.tokens.mint_session.MintedSessionMiddleware",  # a session a token opened ends with that token
    "apps.tokens.middleware.BearerTokenAuthMiddleware",  # PAT bearer auth (after AuthenticationMiddleware, before LoginRequired)
    # Who is in which workspace, read once per request (apps/workspaces/request_memo.py);
    # after auth, which reads memberships of its own on a token's first use.
    "apps.workspaces.request_memo.RequestMemoMiddleware",
    # X-Request-Id + who/what/parent of this request, read when a Turn or Session
    # is created (apps/harness/provenance.py). After the bearer middleware: it
    # records the credential that middleware resolved.
    "apps.common.request_context.RequestContextMiddleware",
    "apps.api.tenancy.WorkspaceResolveMiddleware",  # resolve /api/w/{ws}/ + flat-route compat shim (needs request.user)
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    # A password-signed-in browser session without a second factor reaches only
    # MFA enrolment and sign-out; tokens are untouched (apps/common/mfa_enforcement.py).
    "apps.common.mfa_enforcement.SecondFactorRequiredMiddleware",
    "apps.common.middleware.LoginRequiredMiddleware",
    # Last, so a caller who is not signed in still gets the 401 first.
    "apps.api.nul_guard.RefuseNulInJsonMiddleware",  # no NUL anywhere in a JSON body (see module)
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

ASGI_APPLICATION = "config.asgi.application"

# --- Channels realtime layer (apps/realtime) -------------------------
# In-memory by default so a fresh checkout / single-process runserver works with
# zero infra. When REDIS_URL is set (docker-compose, prod) use the Redis layer so
# fan-out crosses processes/containers. Tests keep the in-memory layer.
#
# REDIS_URL is read here ONCE, and every Redis user (this layer, the cache and channel layer
# in connectlabs.py, presence) takes it from this setting. REDIS_AUTH_TOKEN, when set (a
# Secrets Manager secret for the TLS ElastiCache), becomes the URL's password, so the URL
# itself can stay `rediss://<host>:6379/1` (config/redis_url.py). rediss:// verifies the
# server certificate against the system CA store (redis-py's default).
from config.redis_url import with_auth as _redis_with_auth  # noqa: E402

REDIS_URL = _redis_with_auth(env("REDIS_URL", default=""), env("REDIS_AUTH_TOKEN", default=""))
_CHANNELS_REDIS_URL = REDIS_URL
if _CHANNELS_REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            # prefix namespaces channel keys away from the Django cache on the
            # same Redis DB (it does not survive a FLUSHDB, but cache.clear() is
            # not on a prod path).
            "CONFIG": {"hosts": [_CHANNELS_REDIS_URL], "prefix": "canopy:realtime:"},
        }
    }
else:
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# Shared async Redis client for presence state (apps/common/redis_client.py,
# apps/realtime/presence_store.py). Reuses the same REDIS_URL as the Channels
# layer above rather than inventing a second env var — when unset, presence
# degrades to "not available" instead of crashing.
PRESENCE_REDIS_URL = REDIS_URL

# Database
DATABASES = {
    "default": env.db("DATABASE_URL", default="postgres://localhost:5432/canopy_web"),
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# WhiteNoise serves the built frontend, and its MediaTypes map is its own — it
# never consults Python's mimetypes, and it has no .webmanifest entry. Without
# this the PWA manifest goes out as application/octet-stream. Chrome tolerates
# that; the spec and Lighthouse don't, and the manifest is the thing that makes
# /supervisor installable.
WHITENOISE_MIMETYPES = {".webmanifest": "application/manifest+json"}

# Cache policy for those same files. WhiteNoise's default is max-age=60 on
# EVERYTHING, which serves a stale index.html for up to a minute after a deploy
# (so a fresh visit renders the previous build until you hard-refresh) while
# also re-validating content-hashed assets that can never change. The hook
# splits them: hashed ⇒ immutable, everything else ⇒ revalidate. See
# config/static_cache.py.
WHITENOISE_ADD_HEADERS_FUNCTION = add_cache_headers

# Frontend SPA build output (served by catch-all view; WhiteNoise handles assets)
FRONTEND_DIST_DIR = BASE_DIR / "frontend" / "dist"

# The public product site (site/, Astro) — see config/public_site.py.
SITE_DIST_DIR = BASE_DIR / "site" / "dist"

# --- Dogfooding the embedded widget inside canopy-web itself ----------------
# The name of a registered AppCredential whose agents canopy-web offers on its
# OWN pages, so the widget can be used where the work is: notice a stale agent
# inbox, or a feature set worth deprecating, and say so while looking at it
# rather than re-finding the context later.
#
# Empty = off, and off is the default: this mounts a chat panel on every
# authenticated page, which no deployment should grow by surprise. It also
# needs a credential that exists, with an agent allowed and the deployment's
# own origin registered — see docs/architecture/embedding-a-canopy-agent.md.
#
# Note this is the ONE host that does not exchange a credential over HTTP: the
# host and canopy are the same process, so the token is issued directly. That
# deliberately skips the exchange step, which is a host-side concern and not
# what this mount exists to exercise.
# Optional: skip the agent picker by naming one. It must still be allowed for
# the app AND in a workspace the viewer belongs to — the widget shows nothing
# otherwise, which is the same fail-closed path as any other host.

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Authentication
SITE_ID = 1
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# One sign-in page: "Continue with Google" and email + password (templates/account/login.html).
LOGIN_URL = "/accounts/login/"
# `/app`, not `/`: `/` is the public site for everyone (config/public_site.py).
LOGIN_REDIRECT_URL = "/app"
ACCOUNT_LOGOUT_REDIRECT_URL = "/"

# allauth — two ways in, one admission gate (apps/common/auth_adapter.py,
# docs/architecture/tenancy.md § Users). Google, or email + password + a second factor.
# The adapter admits a password sign-in on the same rule as Google's, opens signup only to
# the holder of a live invite, and sends only the mail the password flows need.
ACCOUNT_ADAPTER = "apps.common.auth_adapter.CustomAccountAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_FORMS = {"signup": "apps.common.password_auth.InviteSignupForm"}
# A password account must prove its mailbox, by a code typed into the SAME browser session
# that signed up: a link could be clicked by the mailbox's owner on someone else's signup.
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = True
# Google vouches for its own addresses; its sign-in is unchanged.
SOCIALACCOUNT_EMAIL_VERIFICATION = "none"
# A reset proves the mailbox, not the second factor: it never signs anyone in.
ACCOUNT_LOGIN_ON_PASSWORD_RESET = False
# Reset and signup answer the same whether or not an account exists, and canopy never
# mails an address that has no account ("someone tried to reset…" is abuse of the domain).
ACCOUNT_PREVENT_ENUMERATION = True
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
# Changing a password or a second factor needs a fresh proof: the password, a second
# factor, or a Google sign-in in the last few minutes (`CustomAccountAdapter`). Never an
# emailed code — the inbox is the reset channel, so it is the same factor as the password.
ACCOUNT_REAUTHENTICATION_REQUIRED = True
ACCOUNT_REAUTHENTICATION_METHODS = ("password", "mfa")
# Mail the person when a password or a second factor of theirs changes.
ACCOUNT_EMAIL_NOTIFICATIONS = True
# Not the Site row's name: canopy never maintained it (templates/account/email/ say "Canopy" too).
ACCOUNT_EMAIL_SUBJECT_PREFIX = "[Canopy] "
ACCOUNT_RATE_LIMITS = {
    "login": "30/m/ip",
    # Failed attempts: per address (the brute-force bound) and per client IP. allauth.mfa
    # spends this same limit, keyed per user, on every wrong second-factor code.
    "login_failed": "10/m/ip,5/5m/key",
    "reset_password": "20/m/ip,3/10m/key",
    "reset_password_from_key": "20/m/ip",
    "signup": "10/m/ip",
    "confirm_email": "1/10s/key",
    "change_password": "5/m/user",
    "reauthenticate": "10/m/user",
}
# The second factor: an authenticator app with recovery codes (allauth.mfa), or a passkey —
# canopy's one passkey list (apps/passkeys), the same passkeys that confirm sensitive
# actions, so allauth's own WebAuthn registry is off ("webauthn" is not listed;
# apps/passkeys/mfa_views.py). Never an emailed code, never a passkey as the whole sign-in,
# and no "trust this browser" skip.
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes"]
MFA_PASSKEY_LOGIN_ENABLED = False
MFA_TRUST_ENABLED = False
MFA_TOTP_ISSUER = "Canopy"
# Knows a passkey as a second factor, and refuses removing the last factor of a password
# account (apps/passkeys/second_factor.py).
MFA_ADAPTER = "apps.passkeys.second_factor.CanopyMFAAdapter"
# Recovery codes back up either factor: allauth's own form allows them only beside an
# authenticator app, which leaves a passkey-only person with no backup.
MFA_FORMS = {"generate_recovery_codes": "apps.passkeys.second_factor.GenerateRecoveryCodesForm"}
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_ADAPTER = "apps.common.auth_adapter.CustomSocialAccountAdapter"
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APP": {
            "client_id": env("GOOGLE_OAUTH_CLIENT_ID", default=""),
            "secret": env("GOOGLE_OAUTH_CLIENT_SECRET", default=""),
            "key": "",
        },
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
    }
}

# Restrict Google login to this email domain (empty = allow all)
AUTH_ALLOWED_EMAIL_DOMAIN = env("AUTH_ALLOWED_EMAIL_DOMAIN", default="dimagi.com")

# --- The HCP service (apps/contacts/hcp_oauth.py, docs/architecture/hcp-service.md) ---
# Who the Human Context Protocol service serves, in ONE place. "internal" (the
# default: for now it is used internally only): only a person whose address is on AUTH_ALLOWED_EMAIL_DOMAIN may
# authorize a client, and the discovery document says client registration is
# closed. "public": anyone who can sign in may. Flipping it is the only code change
# needed later; hcp-service.md lists what must be true operationally first.
HCP_SERVICE_AUDIENCE = env("HCP_SERVICE_AUDIENCE", default="internal")

# --- Who has memory at all, for now (apps/contacts/hcp/consent.py `rollout_allows`) ---
# Memory is on for a few people only, and only they see its UI. HCP_PEOPLE lists the canopy addresses it is on for; EMPTY MEANS
# NOBODY (fail closed) — "*" means everyone, and is only for tests and local dev.
# HCP_CONTACT_OPT_IN decides whether a trusted site's visitors (contacts, no canopy
# account) are offered memory at all. Outside the rollout everything reads as off
# and every way to turn it on answers "memory isn't available for you yet"; nothing
# already held is touched, and the person can still see, download and delete it.
HCP_PEOPLE = [a.strip().lower() for a in env("HCP_PEOPLE", default="").split(",") if a.strip()]
HCP_CONTACT_OPT_IN = env.bool("HCP_CONTACT_OPT_IN", default=False)

# --- Memory search by meaning (apps/contacts/embeddings.py) ---
# Empty = off: search ranks by shared words only (declared "lexical"). A model
# turns it on: `vertex/gemini-embedding-001` (Google Vertex AI, the Dimagi-approved
# route — needs the HCP_VERTEX_* below) or a Bedrock id (cohere.embed-v4:0,
# amazon.titan-embed-text-v2:0; needs the task role's memory-embeddings policy).
# Either way nothing is sent until the provider is verified to retain nothing
# (embeddings.retention_ok). Changing it re-embeds lazily; vectors never mix.
HCP_EMBEDDINGS_MODEL = env("HCP_EMBEDDINGS_MODEL", default="")
HCP_EMBEDDINGS_REGION = env("HCP_EMBEDDINGS_REGION", default=env("AWS_REGION", default=""))
# Vertex by workload identity federation from the ECS task role (no stored key):
# the GCP project, its region, the federation provider's audience
# (//iam.googleapis.com/projects/<number>/locations/global/workloadIdentityPools/
# <pool>/providers/<provider>) and the service account the task acts as.
HCP_VERTEX_PROJECT = env("HCP_VERTEX_PROJECT", default="")
HCP_VERTEX_LOCATION = env("HCP_VERTEX_LOCATION", default="us-central1")
HCP_VERTEX_WIF_AUDIENCE = env("HCP_VERTEX_WIF_AUDIENCE", default="")
HCP_VERTEX_SERVICE_ACCOUNT = env("HCP_VERTEX_SERVICE_ACCOUNT", default="")

# --- AI for app pages (apps/workspace_apps/ai.py, `canopy.ai.complete`) ---
# The ONE place model ids live: a page asks for an alias ("fast" | "smart"), never a model.
# `vertex/<gemini model>` is Gemini on Vertex; `vertex/anthropic/<claude model>` is Claude on
# Vertex (needs Claude enabled in HCP_VERTEX_PROJECT's Model Garden). Same identity and same
# zero-retention gate as memory (HCP_VERTEX_* above); off when HCP_VERTEX_PROJECT is empty.
APP_AI_MODELS = {
    "fast": env("APP_AI_FAST_MODEL", default="vertex/gemini-3.5-flash"),
    "smart": env("APP_AI_SMART_MODEL", default="vertex/gemini-3.1-pro-preview"),
}
# Vertex location for these calls: Gemini 3.x and Claude are served on `global`.
APP_AI_LOCATION = env("APP_AI_LOCATION", default="global")
# Per viewer, across every app: calls in the last hour / last day (`AppAiCall` rows).
APP_AI_PER_HOUR = env.int("APP_AI_PER_HOUR", default=120)
APP_AI_PER_DAY = env.int("APP_AI_PER_DAY", default=600)

# --- Knowledge-base search reranker (apps/agents/kb_rerank.py) ---
# Orders KB search's word and card matches: a Vertex AI ranking API model (e.g.
# `semantic-ranker-default@latest`), memory's identity. Empty = off. Needs the Discovery
# Engine API enabled in HCP_VERTEX_PROJECT and the service account allowed to rank.
KB_RERANK_MODEL = env("KB_RERANK_MODEL", default="")
# Where it runs: a multi-region (`us`, `eu`: its own `<loc>-discoveryengine` host,
# what Google's BAA asks for with PHI) or `global`.
KB_RERANK_LOCATION = env("KB_RERANK_LOCATION", default="us")

# --- Knowledge-base vectors (apps/agents/kb_vectors.py): DORMANT ---
# KB search is agentic and uses no vectors. Off, nothing embeds a passage or a
# question: search passes no vectors, a publish starts no sync, kb_embed refuses.
# The settings below matter only when this is turned on.
KB_VECTORS = env.bool("KB_VECTORS", default=False)
# The model passages would be embedded with; same identity, same zero-retention gate
# as memory. Only a `vertex/` model (asked for 3072-d) fits the halfvec(3072) column.
KB_EMBEDDINGS_MODEL = env("KB_EMBEDDINGS_MODEL", default=HCP_EMBEDDINGS_MODEL)
# A bulk embed (`manage.py kb_embed`, the sync after a publish): parallel calls,
# and a ceiling on calls a minute across them (gemini-embedding-001 takes one
# text per call). A 429 backs everyone off; failures are left for the next run.
KB_EMBED_WORKERS = env.int("KB_EMBED_WORKERS", default=16)
KB_EMBED_PER_MINUTE = env.int("KB_EMBED_PER_MINUTE", default=6000)
# The sync a publish starts in the background embeds at most this many passages;
# a bigger change (a KB's first publish: ~140k passages, ~$8) waits for
# `manage.py kb_embed <ws>/<handle>`, run on purpose.
KB_SYNC_MAX_EMBED = env.int("KB_SYNC_MAX_EMBED", default=5000)
# How a search scores an entry (apps/contacts/hcp/relevance.py `score`): 1 per word shared
# with the question, HCP_PROJECT_BOOST when it is from the turn's project, and
# HCP_SEMANTIC_WEIGHT x its closeness in meaning — counted only at or above
# HCP_SEMANTIC_FLOOR. Try a value first with `manage.py hcp_explain`; tuning
# guide in docs/architecture/hcp-service.md § Seeing and tuning search.
HCP_SEMANTIC_FLOOR = env.float("HCP_SEMANTIC_FLOOR", default=0.60)
HCP_SEMANTIC_WEIGHT = env.float("HCP_SEMANTIC_WEIGHT", default=4.0)
HCP_PROJECT_BOOST = env.float("HCP_PROJECT_BOOST", default=2.0)

# Whether LoginRequiredMiddleware enforces auth. Default on; toggle off during rollout.
REQUIRE_AUTH = env.bool("REQUIRE_AUTH", default=True)

# Passkey step-up (apps/passkeys). Unset, the WebAuthn relying
# party is the host the browser is on (localhost in dev) and the expected origin
# is that host's scheme+host. Production pins both to canopy.dimagi.com
# (config/settings/production.py); the env vars override either.
PASSKEY_RP_ID = env("PASSKEY_RP_ID", default="")
PASSKEY_ORIGINS = [o.strip() for o in env("PASSKEY_ORIGINS", default="").split(",") if o.strip()]
PASSKEY_RP_NAME = env("PASSKEY_RP_NAME", default="Canopy")

# Default lifetime for a newly minted Personal Access Token, in days. Applies
# only when the mint call doesn't pass an explicit ttl_days; 0 there means
# "never expires". Pre-existing tokens are grandfathered (expires_at NULL) —
# see apps/tokens/migrations/0003.
PAT_DEFAULT_TTL_DAYS = env.int("PAT_DEFAULT_TTL_DAYS", default=180)

# Rolling session: refresh the expiry on every request rather than only at login.
# Django's default (False) sets the 2-week expiry AT LOGIN and never extends it,
# so an installed PWA would log you out every fortnight no matter how often you
# opened it. Costs one session write per request; fine at this scale.
SESSION_SAVE_EVERY_REQUEST = True
# ...and a request that changed nothing writes only that expiry, never its stale
# copy of the session over a key another request just set (apps/common/sessions.py).
SESSION_ENGINE = "apps.common.sessions"

# --- Walkthrough sharing (apps/walkthroughs) ---
# When False, all /api/walkthroughs/ endpoints 404 (rollout flag).
WALKTHROUGHS_ENABLED = env.bool("WALKTHROUGHS_ENABLED", default=True)

# Google Service Account JSON for the Drive that stores walkthrough
# files. Empty string disables uploads/downloads (returns 500 with
# code="drive-not-configured" — same affordance as ace-web).
CANOPY_DRIVE_SA_KEY_JSON = env("CANOPY_DRIVE_SA_KEY_JSON", default="")

# ID of the shared-drive folder under which "walkthroughs/<uuid>/"
# subfolders are created.
CANOPY_DRIVE_ROOT_FOLDER_ID = env("CANOPY_DRIVE_ROOT_FOLDER_ID", default="")

# Max upload size in bytes for a single walkthrough file. 75 MB covers
# small videos and large HTML decks.
WALKTHROUGH_MAX_UPLOAD_BYTES = env.int(
    "WALKTHROUGH_MAX_UPLOAD_BYTES", default=75 * 1024 * 1024,
)
# Max size of one DDD narrative source (apps.walkthroughs.models.NarrativeSource).
# Sized for the master recording, the largest of them: one fresh capture of
# every scene of a recorded narrative.
NARRATIVE_SOURCE_MAX_UPLOAD_BYTES = env.int(
    "NARRATIVE_SOURCE_MAX_UPLOAD_BYTES", default=150 * 1024 * 1024,
)

# --- Chat attachments (apps/canopy_sessions) -------------------------
# S3 bucket holding chat attachment bytes. Empty string disables the feature
# entirely: uploads 503 with code="attachments-not-configured" rather than
# half-working, so a dev box without AWS credentials fails loudly instead of
# writing rows that point at bytes which do not exist.
#
# Access is granted by a BUCKET policy naming the ECS task role, not by an IAM
# policy on that role: the task role (labs-jj-ecs-task-role) belongs to the
# shared labs platform and is only a *parameter* to our CloudFormation stack, so
# we cannot attach to it. See deploy/aws/canopy-web.cfn.yaml.
CANOPY_ATTACHMENTS_BUCKET = env("CANOPY_ATTACHMENTS_BUCKET", default="")

# Runner installers and updates (apps/harness/runner_releases.py): CI uploads each
# runner version's bundles and manifest.json (last) under
# <prefix><RUNNER_CODE_SHA>/ in this bucket; canopy-web answers a signed-in
# download, or a runner's own update check, with a short-lived presigned URL.
# The attachments bucket by default: its bucket policy already lets the task
# role read every object. Empty disables downloads (the routes answer 503).
CANOPY_RUNNER_RELEASES_BUCKET = env("CANOPY_RUNNER_RELEASES_BUCKET", default=CANOPY_ATTACHMENTS_BUCKET)
RUNNER_RELEASES_PREFIX = env("RUNNER_RELEASES_PREFIX", default="runner-releases/")

# Max bytes for one attachment. Deliberately far below the walkthrough cap: this
# is the phone-screenshot path, and the bytes stream through the web dyno.
ATTACHMENT_MAX_UPLOAD_BYTES = env.int(
    "ATTACHMENT_MAX_UPLOAD_BYTES", default=10 * 1024 * 1024,
)

# Any file may be attached: the agent reads it with its Read tool, whatever it is.
# What the browser may RENDER is the narrow part — only these image types are served
# inline (thumbnails); every other file is served as a download, so an uploaded HTML
# or SVG never runs as a page (attachment_storage.serve).
ATTACHMENT_INLINE_CONTENT_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")

# Pinned explicitly (security review, F8) rather than left to
# Django's own default (2.5MB as of 5.2, but not a documented-stable
# contract). apps/harness/api.py's TRANSCRIPT_APPEND_MAX_BYTES (1MB per
# transcript-append request) deliberately sits well under this: a request
# whose JSON-encoded body exceeds THIS ceiling never reaches the Ninja view
# at all — request.body raises RequestDataTooBig as an unhandled 500 before
# our own 422 check runs. Pinning the value here means that relationship
# holds regardless of any future Django default change, instead of being
# incidental to whatever ships upstream.
DATA_UPLOAD_MAX_MEMORY_SIZE = env.int(
    "DATA_UPLOAD_MAX_MEMORY_SIZE", default=2_621_440,  # Django's current default (2.5MB)
)

# --- Agent-run Drive backing (apps/agent_runs) -----------------------
# Drive-as-truth run store for agents whose runs live in a Google Drive
# tree (e.g. ACE opps under ACE/<slug>/runs/<run-id>/). All knobs are
# optional and empty by default: with nothing set, every agent resolves
# to the DB-backed run store (apps.agent_runs.resolver.get_run_store) and
# nothing here is touched — so a deploy without Drive creds is unaffected.
#
# Credentials (first non-empty wins; see
# apps.agent_runs.drive.google_client._load_credentials):
#   AGENT_RUNS_DRIVE_SA_KEY_JSON  — inline service-account JSON, or
#   AGENT_RUNS_DRIVE_SA_KEY_PATH  — path to a service-account JSON file, or
#   CANOPY_DRIVE_SA_KEY_JSON      — the shared canopy Drive SA (fallback).
AGENT_RUNS_DRIVE_SA_KEY_JSON = env("AGENT_RUNS_DRIVE_SA_KEY_JSON", default="")
AGENT_RUNS_DRIVE_SA_KEY_PATH = env("AGENT_RUNS_DRIVE_SA_KEY_PATH", default="")

# Which agents are Drive-backed, and the Drive root folder each one's runs
# live under (the folder that contains `runs/<run-id>/` and optionally
# `opp.yaml`). JSON map of {agent_slug: drive_root_folder_id}. Empty = no
# agent is Drive-backed. Example:
#   AGENT_RUNS_DRIVE_ROOTS='{"ace": "0AbCdEf...root-folder-id"}'
AGENT_RUNS_DRIVE_ROOTS = env.json("AGENT_RUNS_DRIVE_ROOTS", default={})

# How many proxies APPEND to X-Forwarded-For in front of Django: 1 = the AWS
# ALB alone (canopy.dimagi.com is a DNS-only CNAME to it). The client address is
# that many entries from the END — the first entry is whatever the client wrote.
# Read only by apps/common/client_ip.py.
CANOPY_TRUSTED_PROXY_HOPS = env.int("CANOPY_TRUSTED_PROXY_HOPS", default=1)

# Machine-caller authentication: see apps/tokens/ for Personal Access
# Tokens. Mint with `manage.py create_token --email X --label Y`; the
# raw value goes in the `Authorization: Bearer <raw>` header and
# `apps.tokens.middleware.BearerTokenAuthMiddleware` resolves it to a
# real Django user. The legacy shared-secret WORKBENCH_WRITE_TOKEN +
# CANOPY_E2E_AUTH_TOKEN env vars were retired by the PAT refactor.

# --- MCP server (apps/mcp) -------------------------------------------
# FastMCP 3.x Streamable-HTTP server mounted at /api/mcp/. Auth is per-user
# Personal Access Token (apps/tokens) — minting a PAT requires logging in,
# which is exactly the intended access gate, so no separate OAuth flow is
# needed. See apps/mcp/server.py.
# Per-user write rate limit for mutating MCP tools (e.g. delete_project).
MCP_WRITE_LIMIT = env.int("MCP_WRITE_LIMIT", default=10)
MCP_WRITE_WINDOW_SECONDS = env.int("MCP_WRITE_WINDOW_SECONDS", default=60)

# --- Contacts' sends (apps/embedding/rate_limit.py::check_contact_send) ---
# Per contact: every message a contact sends starts a turn on a runner, and a contact
# has no budget of their own. Over either is a 429 `rate_limited`.
CONTACT_SEND_PER_MINUTE = env.int("CONTACT_SEND_PER_MINUTE", default=6)
CONTACT_SEND_PER_DAY = env.int("CONTACT_SEND_PER_DAY", default=200)

# --- Web Push (VAPID) ---
# The PUBLIC key is not a secret — it ships in the JS bundle; the browser needs
# it to subscribe. The PRIVATE key signs every send and must never leave the
# server (prod: Secrets Manager, see deploy/aws/canopy-web.cfn.yaml).
# Empty keys disable push: the endpoints 503 and nothing is ever sent, so a
# deployment without them degrades rather than 500s.
VAPID_PUBLIC_KEY = env("VAPID_PUBLIC_KEY", default="")
VAPID_PRIVATE_KEY = env("VAPID_PRIVATE_KEY", default="")
# Contact for the push service if our sends misbehave. Must be a mailto: URL.
VAPID_SUBJECT = env("VAPID_SUBJECT", default="mailto:jjackson@dimagi.com")

# --- UI analytics (Umami) ---
# Page views and app-open/app-page events go to canopy-web's own website on the
# self-hosted Umami (docs/architecture/analytics.md § UI analytics). Neither value
# is a secret: the website id is what any tracker sends. Either one empty turns it
# off: `/api/me/` returns no `ui_analytics`, so the browser sends nothing.
UMAMI_HOST_URL = env("UMAMI_HOST_URL", default="").rstrip("/")
UMAMI_WEBSITE_ID = env("UMAMI_WEBSITE_ID", default="")

# No AI backend: canopy-web makes no model calls of its own. Every agent turn,
# chat reply and review runs on a RUNNER, under that box's Claude login
# (Supervisor → Runners → the box). The in-process Anthropic SDK / `claude -p`
# backend does not exist.

# --- Chat execution (apps/canopy_sessions, SP2b) ---
# When True (dev/test default), a chat "send" runs the stub executor INLINE so the
# turn completes with no runner present. When False (production, connectlabs), the
# send just enqueues the session turn and a session-capable cloud runner claims +
# executes it (real claude). The one knob that flips chat from stub to cloud runner.
CHAT_STUB_EXECUTOR = env.bool("CHAT_STUB_EXECUTOR", default=True)

# --- Runner code provenance (apps/harness) ---
# The sha of the last commit that touched the runner's code — the package, its
# installer, the menu-bar app and its icons (provenance.CODE_PATHS) —
# computed by the deploy workflow and baked into the image. A laptop runner reports
# the SAME quantity on its heartbeat, and the supervisor alerts when the two differ —
# i.e. that box is executing runner code older than what shipped.
#
# NOT the repo HEAD: HEAD moves on every canopy-web commit, so comparing it would
# demand a runner reinstall for a frontend CSS change. Empty (dev, a shallow clone,
# an image built without the build-arg) disables the comparison entirely rather than
# guessing — the alert must never fire on partial information.
RUNNER_CODE_SHA = env("RUNNER_CODE_SHA", default="")
# Committer epoch of that same commit — what lets the supervisor say "behind"
# rather than merely "different" (a sha is an identity, not a position).
RUNNER_CODE_COMMITTED_AT = env.int("RUNNER_CODE_COMMITTED_AT", default=0)

# The same pair for the CLOUD runner, scoped to `runner/ec2/cloud_runner.py` +
# `runner/ec2/bootstrap_agents.sh`. A separate quantity because it is a separate
# program: one sha cannot describe both runners, and serving the laptop's to a
# cloud box would mark every one of them stale forever. `RunnerOut` picks the pair
# that matches the row's `kind`.
#
# bootstrap_agents.sh counts as the cloud runner's code because it re-runs on every
# service start — but nothing triggers a start, so without auto-update a fix to
# it ships only when a human restarts the box.
RUNNER_CLOUD_CODE_SHA = env("RUNNER_CLOUD_CODE_SHA", default="")
RUNNER_CLOUD_CODE_COMMITTED_AT = env.int("RUNNER_CLOUD_CODE_COMMITTED_AT", default=0)

# Key for at-rest field encryption (per-runner credentials — apps/common/encryption.py).
# Empty → derived from SECRET_KEY (fine for dev). Set explicitly in production so the
# encryption key can rotate independently of SECRET_KEY. When set, new rows are written
# under it and rows written under SECRET_KEY still decrypt (MultiFernet — see
# apps/common/encryption.py), so setting it needs no re-encryption at deploy time.
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")
# Read-only extra keys (apps/common/encryption.py `_keys`): the previous field key
# during a rotation, and an emergency switch that re-admits the retired
# SECRET_KEY-derived key. Both normally unset.
FIELD_ENCRYPTION_PREVIOUS_KEY = env("FIELD_ENCRYPTION_PREVIOUS_KEY", default="")
FIELD_ENCRYPTION_ACCEPT_LEGACY = env.bool("FIELD_ENCRYPTION_ACCEPT_LEGACY", default=False)
# The vault's downgrade guard (vault_engine.downgrade_refused): refuse a P-256 copy to a
# holder with an RSA key. Turn on only when `manage.py rotation_campaign downgrade-readiness
# --fail` passes, i.e. every active runner's CLI writes RSA.
CRYPTO_REFUSE_DOWNGRADE = env.bool("CRYPTO_REFUSE_DOWNGRADE", default=False)

# --- GitHub App (agent creation creates a real repo) -------------------------
# A GitHub App authorized PER USER through the user-to-server web flow, so the
# grant belongs to the human and reaches only the repos they chose plus the ones
# canopy creates for them. See apps/github_connect/github_app.py for why an App rather
# than an OAuth App, and why this is not a credential a runner can hold.
#
# The CLIENT ID is not a secret — GitHub publishes it and it appears in every
# authorize URL the browser visits — so it is a plain env var rather than a
# Secrets Manager entry. Only the client secret is a secret. (GOOGLE_OAUTH_CLIENT_ID
# is in Secrets Manager for historical uniformity; there is no security reason to
# copy that here, and keeping it plain removes a manual step per deployment.)
# canopy as an OAuth CLIENT of a host site (host grant contract v1,
# docs/architecture/host-grant-contract.md). Two private keys, each an RSA-4096
# (PS256, what the crypto policy asks for) or a legacy Ed25519 (EdDSA) or P-256
# (ES256) PEM — the algorithm follows the key — and deliberately two:
#   * the CLIENT key signs canopy's `private_key_jwt` client assertion when it
#     redeems a host-issued ID-JAG; its public half is canopy's JWKS
#     ({CANOPY_PUBLIC_BASE_URL}/oauth/jwks.json), named by canopy's Client ID
#     Metadata Document ({CANOPY_PUBLIC_BASE_URL}/oauth/client.json);
#   * the DPoP key sender-constrains the access tokens a host issues to canopy
#     (RFC 9449). It is never published — a host learns it from each proof.
# Neither can assert a USER: the host that signed the visitor in issues the
# grant, canopy only redeems it (apps/host_grants/client_identity.py).
# "PLACEHOLDER" (the CFN birth value) reads as unset. Unset in a deployment
# means canopy is simply not a client of anyone; with DEBUG (dev, tests) an
# ephemeral key is generated per process instead.
CANOPY_OAUTH_CLIENT_KEY = env("CANOPY_OAUTH_CLIENT_KEY", default="").replace("\\n", "\n")
CANOPY_OAUTH_DPOP_KEY = env("CANOPY_OAUTH_DPOP_KEY", default="").replace("\\n", "\n")
# Public halves of client keys retired by a rotation, pipe-separated PEMs, kept
# in the JWKS until every host's cache (<= 1h) has moved on.
CANOPY_OAUTH_CLIENT_RETIRED_PUBLIC_KEYS = env(
    "CANOPY_OAUTH_CLIENT_RETIRED_PUBLIC_KEYS", default=""
).replace("\\n", "\n")
CANOPY_OAUTH_EPHEMERAL_KEYS = env.bool("CANOPY_OAUTH_EPHEMERAL_KEYS", default=DEBUG)
# canopy-web as a HOST of its own MCP (apps/host_grants/self_host.py): agents on
# canopy's own pages call canopy's own /api/mcp/ AS THE VISITOR, through the same
# host grant contract a host site implements. This key signs the ID-JAGs
# canopy issues for its own pages; its public half is served at
# {CANOPY_PUBLIC_BASE_URL}/oauth/host/jwks.json, which is what the `canopy-web`
# Host site's JWKS URL names. RSA-4096 (or legacy Ed25519 / P-256) PEM. "PLACEHOLDER" / empty =
# off (every host endpoint answers 503 and no grant is issued); with
# CANOPY_OAUTH_EPHEMERAL_KEYS (dev, tests) one is generated per process.
CANOPY_HOST_SIGNING_KEY = env("CANOPY_HOST_SIGNING_KEY", default="").replace("\\n", "\n")
# Public halves of host signing keys retired by a rotation, pipe-separated PEMs:
# still published and still verifying the ID-JAGs signed before the switch.
# Like every key setting here, a secret may hold the PEMs on one line with literal `\n`.
CANOPY_HOST_RETIRED_PUBLIC_KEYS = env("CANOPY_HOST_RETIRED_PUBLIC_KEYS", default="").replace(
    "\\n", "\n"
)
# The JWS algorithms canopy accepts on what host sites sign (visitor assertions,
# ID-JAGs, sign-offs, site documents and every other site request), and, as a
# host of its own MCP, on what canopy's client keys sign. Comma-separated; empty
# = every algorithm the contract allows (canopy_sdk.contract). The crypto policy
# moves every key to PS256 over RSA-4096; once every site and canopy's own keys
# have moved, narrowing this (e.g. to "PS256,RS256") turns EdDSA and ES256 off
# without a release. Hardware-bound device keys (DPoP) are not governed by it.
CANOPY_ACCEPTED_JWS_ALGORITHMS = env.list("CANOPY_ACCEPTED_JWS_ALGORITHMS", default=[])
# The dedicated user canopy's LIVE PROBE acts as at canopy's own MCP (the probe
# of the `canopy-web` host site; apps/host_grants/live_probe.py). Non-secret. Empty
# = the probe endpoint 404s. The user is created by tokens/0026_probe_user: a
# non-admin with no password, no email and no membership, so the probe's
# `list_fleet_tasks` runs as a real account and reads nothing.
CANOPY_HOST_PROBE_USERNAME = env("CANOPY_HOST_PROBE_USERNAME", default="")

GITHUB_APP_CLIENT_ID = env("GITHUB_APP_CLIENT_ID", default="")
GITHUB_APP_CLIENT_SECRET = env("GITHUB_APP_CLIENT_SECRET", default="")
# The app's slug, used only to build the "install it somewhere else" link
# (https://github.com/apps/<slug>/installations/new). Public.
GITHUB_APP_SLUG = env("GITHUB_APP_SLUG", default="")

# Slack channel (apps/slack). The client id is public (it is in every
# install URL); the client + signing secrets are Secrets Manager entries. Any of
# the three empty (or the CFN "PLACEHOLDER") means Slack is off: the webhooks
# answer 503 and nothing else changes.
# Whose `Authentication-Results` verdict an inbound email is graded on
# (`apps/contacts/email_auth.py`). canopy decides this, never the poster of the
# turn: the header is ordinary text anyone can write, and only the one added by
# OUR receiver is evidence. Every agent mailbox is Gmail today.
INBOUND_EMAIL_AUTHSERV_ID = env("INBOUND_EMAIL_AUTHSERV_ID", default="mx.google.com")

SLACK_CLIENT_ID = env("SLACK_CLIENT_ID", default="")
SLACK_CLIENT_SECRET = env("SLACK_CLIENT_SECRET", default="")
SLACK_SIGNING_SECRET = env("SLACK_SIGNING_SECRET", default="")
# `--history <minutes>` (apps/slack/window.py): how many messages one read may
# pull however long the window — an operational guard. Whether history may be
# read at all, and how far back a time window goes, is each workspace's own
# setting (Slack page).
SLACK_HISTORY_MESSAGE_CEILING = env.int("SLACK_HISTORY_MESSAGE_CEILING", default=500)
# A reply posted in the window to a thread whose PARENT is older is found by
# scanning parents this far back for a `latest_reply` inside the window —
# Slack's history lists threads by parent time only. Bounded by a scan ceiling
# so a busy channel costs a fixed number of calls; scanned parents outside the
# window are not handed to the agent unless their thread was active.
SLACK_HISTORY_THREAD_LOOKBACK_HOURS = env.int("SLACK_HISTORY_THREAD_LOOKBACK_HOURS", default=168)
SLACK_HISTORY_SCAN_CEILING = env.int("SLACK_HISTORY_SCAN_CEILING", default=1000)
# A whole-channel read for an agent (apps/slack/ingest.py), done off-request by
# apps/slack/ingest_scheduler.py: how often it ticks, how many Slack calls one
# ingest may make per tick (a 429 parks it until Retry-After regardless), and
# how often a `follow` ingest re-reads the channel for new messages.
SLACK_INGEST_TICK_S = env.int("SLACK_INGEST_TICK_S", default=15)
SLACK_INGEST_CALLS_PER_TICK = env.int("SLACK_INGEST_CALLS_PER_TICK", default=20)
SLACK_INGEST_FOLLOW_INTERVAL_S = env.int("SLACK_INGEST_FOLLOW_INTERVAL_S", default=300)

# This deployment's own externally-reachable base URL — no request context to derive
# it from when services.py builds a callback URL for a drilled agent to POST back to
# (a shell prompt, not an HTTP view). connectlabs.py overrides to the labs URL.
CANOPY_PUBLIC_BASE_URL = env("CANOPY_PUBLIC_BASE_URL", default="http://localhost:8000")
# canopy's identity in the OAuth/assertion protocols — its CIMD client_id
# ({base}/oauth/client.json), the issuer of its own host half and MCP login, and
# the default audience a site's visitor assertion must name. Empty = the public
# base. Separate because host sites PIN these (ace-web's CANOPY_CLIENT_ID,
# its assertion audience), so they cannot move when the address people visit
# does: moving it is a coordinated change with each host site.
CANOPY_IDENTITY_BASE_URL = env("CANOPY_IDENTITY_BASE_URL", default="")
# Base URLs this deployment was served at before (connectlabs.py). Read by the
# Slack sync to recognise what it registered there.
CANOPY_FORMER_BASE_URLS: list[str] = []

# MCP Apps (SEP-1865; apps/mcp_apps_host/mcp_apps.py): where canopy's
# chat frames the SANDBOX PROXY that hosts a host site's View. A canopy
# sub-path by default (no new DNS) — isolated by framing it
# `sandbox="allow-scripts"` with no `allow-same-origin`, so its origin is opaque.
# A setting so a dedicated origin later is config only: set an absolute URL and
# MCP_APPS_HOST_ORIGINS to the canopy origins that frame it.
MCP_APPS_SANDBOX_URL = env("MCP_APPS_SANDBOX_URL", default="/mcp-apps/sandbox/")
# The canopy page origins the proxy accepts messages from (and that may frame it,
# with every live host site's frame origins for the embed panel). Empty =
# derived: CANOPY_PUBLIC_BASE_URL, CANOPY_FORMER_BASE_URLS and the request's own.
MCP_APPS_HOST_ORIGINS = env.list("MCP_APPS_HOST_ORIGINS", default=[])
# Refresh a site's UI tool index in the background when a visitor arrives.
MCP_APPS_BACKGROUND_REFRESH = True

# The Dimagi Canopy browser extension (docs/architecture/browser-extension.md): the
# extension ids whose side panel may frame `/ext/panel/` (as `chrome-extension://<id>`,
# apps/embedding/extension.py). The default is the unpacked dev build, whose id its
# manifest's public key pins; the Web Store listing's id is added here once it exists.
# A Chrome id is 32 letters a-p; anything else fails at boot, not on a framed page.
# Google site-verification files served at the root (apps/common/site_verification.py).
GOOGLE_SITE_VERIFICATION_FILES = env.list("GOOGLE_SITE_VERIFICATION_FILES", default=[])
BROWSER_EXTENSION_IDS = env.list("BROWSER_EXTENSION_IDS", default=["lkbpnpoflndilnhefmhjpmdibdcopcfo"])
_bad_extension_ids = [i for i in BROWSER_EXTENSION_IDS if not re.fullmatch(r"[a-p]{32}", i)]
if _bad_extension_ids:
    raise ImproperlyConfigured(f"BROWSER_EXTENSION_IDS: not a Chrome extension id: {_bad_extension_ids}")

# The `provider` of every A2A Agent Card this deployment serves (apps/agents/agent_card.py).
CANOPY_A2A_PROVIDER_ORGANIZATION = env("CANOPY_A2A_PROVIDER_ORGANIZATION", default="Dimagi")
CANOPY_A2A_PROVIDER_URL = env("CANOPY_A2A_PROVIDER_URL", default="https://www.dimagi.com")

# --- Cloud capabilities (apps/capabilities) ---
# Seconds between the capability sweep's off-request ticks (scheduler.py, started
# in the ASGI lifespan of every web process; deduplicated fleet-wide). 0 = off.
CAPABILITY_SWEEP_INTERVAL_S = env.int("CAPABILITY_SWEEP_INTERVAL_S", default=30)
# This deployment's `canopy:broker` tag on every instance it launches; its sweep
# and cap count ignore instances another broker tagged. Empty = the host of
# CANOPY_IDENTITY_BASE_URL (canopy.dimagi.com in production), else "canopy-web".
CAPABILITY_BROKER_ID = env("CAPABILITY_BROKER_ID", default="")

# The off-request clock (apps/common/ticks.py): how often the ASGI process wakes to
# run every registered job that has come due. <= 0 turns every job off.
TICK_BASE_S = env.float("TICK_BASE_S", default=5)
# The harness's queue sweeps and scheduled unpauses (apps/harness/sweeps.py).
HARNESS_QUEUE_SWEEP_TICK_S = env.int("HARNESS_QUEUE_SWEEP_TICK_S", default=15)

# --- Canopy Vault Phase 1b ---
# Seconds between the canopy-pat rotation's off-request ticks
# (apps/common/ticks.py, ASGI lifespan; deduplicated fleet-wide). 0 = off.
CANOPY_PAT_ROTATION_TICK_S = env.int("CANOPY_PAT_ROTATION_TICK_S", default=900)

# True only under config.settings.test (and so pgtest): gates test-only hooks such as
# apps.connections.server_key.use_software_key_for_tests.
TESTING = False
# canopy-web's own KMS key as a sealed-connection recipient (deploy/aws/canopy-web-connections-key.cfn.yaml):
# a key id, ARN or alias. Unset, canopy-web can't use any connection on its own.
CONNECTIONS_SERVER_KMS_KEY = env("CONNECTIONS_SERVER_KMS_KEY", default="")
# canopy-web's RSA-4096 keys for connections v3 (apps/connections/server_key_rsa.py, the same stack): the
# RSA_4096 ENCRYPT_DECRYPT recipient key and the RSA_4096 SIGN_VERIFY signing key. canopy-web is offered as a
# v3 recipient only when both are set; empty (the default) = v1 only, exactly as before.
CONNECTIONS_SERVER_RSA_KMS_KEY = env("CONNECTIONS_SERVER_RSA_KMS_KEY", default="")
CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY = env("CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY", default="")
# Accept a `canopy_web` key in a connection's signed share statement. Off until the CLI that
# understands it has shipped to every machine.
CONNECTIONS_SERVER_STATEMENTS = env.bool("CONNECTIONS_SERVER_STATEMENTS", default=False)
# How often canopy-web evaluates every schedule's cron and fires the due slots
# (apps/harness/schedule_clock.py). <= 0 turns the server clock off.
CANOPY_SCHEDULE_TICK_S = env.int("CANOPY_SCHEDULE_TICK_S", default=60)
# A read-anomaly alert (apps/agents/credentials/vault_alerts.py) fires when one agent's secrets
# are resolved more than this many times inside a 5-minute window.
CANOPY_VAULT_READ_BURST_LIMIT = env.int("CANOPY_VAULT_READ_BURST_LIMIT", default=50)

# Agents (slugs, or `*`) whose STORED canopy login works only with a machine's signature:
# it opens nothing but POST /api/agents/{slug}/machine-login (apps/tokens/stored_login.py).
# Empty = off.
CANOPY_STORED_LOGIN_NEEDS_MACHINE = env.list("CANOPY_STORED_LOGIN_NEEDS_MACHINE", default=[])

# Accounts that belong to a connected system, not a person or an agent: Pulse and Analytics
# never count them as active people (apps/events/activity.py).
ANALYTICS_SERVICE_ACCOUNTS = env.list("ANALYTICS_SERVICE_ACCOUNTS", default=["gshub-integration@dimagi.com"])

# --- Content retention (apps/retention) ---
# OFF. When true, the off-request clock purges chat, turn and shared-transcript
# content past its RetentionRule's keep_days, at most hourly. Off means nothing
# is purged automatically; `manage.py retention_sweep` still dry-runs, and
# `--apply` still purges on purpose. No rules also means nothing is purged.
CANOPY_RETENTION_ENFORCE = env.bool("CANOPY_RETENTION_ENFORCE", default=False)
# A SENSITIVE conversation (one that requires sensitive-data runners, apps/harness/sensitivity.py)
# is purged after this many days WHATEVER CANOPY_RETENTION_ENFORCE says, by the same
# heartbeat sweep. A shorter rule wins.
CANOPY_SENSITIVE_KEEP_DAYS = env.int("CANOPY_SENSITIVE_KEEP_DAYS", default=30)
# A sensitive turn's prompt is the person's words in clear, held only so a runner can
# run it. One still queued or claimed this long after it was asked is closed (MISSED)
# and its prompt wiped (apps/harness/sweeps.py::expire_unrun_sensitive_turns).
CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS = env.int("CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS", default=3600)

# --- Child-session ownership (apps/canopy_sessions/ownership.py) ---
# A managed child (an agent drives it to done and it reports back to its parent) is an
# orphan only once it has gone quiet this long (seconds) — no turn in flight, no activity —
# without reporting back; the reaper then marks it needs_judgment. A child with a turn in
# flight is working however long that takes, so this window measures silence only. 24h lets
# a parent on a daily cadence pick a quiet child up on its next turn before a person is asked.
SESSION_ORPHAN_TTL = env.int("SESSION_ORPHAN_TTL", default=24 * 3600)
# Spawn caps on an agent's own creates (refusal `spawn_cap`): open managed children per parent
# turn, and how deep a chain of child sessions may go.
SESSION_SPAWN_CAP_MANAGED_PER_TURN = env.int("SESSION_SPAWN_CAP_MANAGED_PER_TURN", default=8)
SESSION_SPAWN_CAP_DEPTH = env.int("SESSION_SPAWN_CAP_DEPTH", default=3)
# A handoff nobody has closed or touched this long (seconds) is stale: counted in lineage-stats,
# and nudged once (apps/canopy_sessions/housekeeping.py::nudge_stale_handoffs).
SESSION_HANDOFF_STALE = env.int("SESSION_HANDOFF_STALE", default=48 * 3600)
# The reaper's long-quiet close (apps/canopy_sessions/housekeeping.py::close_quiet): a session a
# cloud runner holds that nothing has touched this long (seconds), with nothing queued or running
# on it and nothing waiting on a person, is archived (history kept). 72 hours: a weekend's quiet
# is enough. Each reaper pass closes at most housekeeping.BATCH (200), oldest first; the backlog
# clears over a few passes. 0 turns it off.
SESSION_QUIET_CLOSE_AFTER = env.int("SESSION_QUIET_CLOSE_AFTER", default=72 * 3600)
SESSION_HANDOFF_NUDGE_TICK_S = env.int("SESSION_HANDOFF_NUDGE_TICK_S", default=1800)
# The turn-end settle (apps/canopy_sessions/housekeeping.py::settle): a top-level session whose
# turn ran unattended is archived when done, handed to its person when it asks something. Its
# runtime kill switch is in the DB (`POST /api/canopy-sessions/settle/state`); this turns it off
# for the deployment. The clock re-checks recent ones every SESSION_SETTLE_TICK_S.
SESSION_SETTLE_ENABLED = env.bool("SESSION_SETTLE_ENABLED", default=True)
SESSION_SETTLE_TICK_S = env.int("SESSION_SETTLE_TICK_S", default=900)


# --- Auto-debug: a failed turn starts a debugger turn (apps/harness/auto_debug.py) ---
# ON by default: a turn that ends FAILED immediately
# enqueues a turn to the agent that turn's organisation named (`harness.RepairAgent`,
# on its Health page) to investigate and fix. Set CANOPY_AUTO_DEBUG=false to stop
# it outright; an organisation that named none gets nothing. The caps are
# per organisation, over rolling windows, and count only auto-debug turns: past them a
# failure is recorded HELD instead of starting a turn, and rides along in the
# next turn the caps allow. LOST (lease expired) turns are opt-in separately —
# a laptop closing its lid is not a bug, and it would be the noisiest source.
CANOPY_AUTO_DEBUG = env.bool("CANOPY_AUTO_DEBUG", default=True)
CANOPY_AUTO_DEBUG_MAX_PER_HOUR = env.int("CANOPY_AUTO_DEBUG_MAX_PER_HOUR", default=3)
CANOPY_AUTO_DEBUG_MAX_PER_DAY = env.int("CANOPY_AUTO_DEBUG_MAX_PER_DAY", default=10)
# A task nobody answered goes back to its agent (apps/agents/services/stale_waits.py).
# false leaves such tasks waiting on the person.
CANOPY_RETURN_STALE_WAITS = env.bool("CANOPY_RETURN_STALE_WAITS", default=True)
CANOPY_AUTO_DEBUG_LOST = env.bool("CANOPY_AUTO_DEBUG_LOST", default=False)

# --- canopy's own errors, as the product `canopy` (apps/products/own_errors.py) ---
# On in production; CANOPY_REPORT_ERRORS=false stops it. The release is the commit the
# image was built from (Dockerfile), "" for a local build.
CANOPY_REPORT_ERRORS = env.bool("CANOPY_REPORT_ERRORS", default=False)
CANOPY_RELEASE = env("CANOPY_RELEASE", default="")

# --- People: no digest turn ---
# Facts about a person are recorded IN the session that learned them (the envelope's
# person block and turn.md tell the agent to `hcp_addPreference`). There is no per-conversation
# people-digest turn or batched sweep: the session doing the work has the context;
# a second pass over its transcript does not.

# --- Outbound email (apps/common/email.py) ---
# OFF unless CANOPY_EMAIL_ENABLED is set: sending needs a verified SES identity
# and ses:SendEmail on the task role, which live in AWS, not here. Off means
# NotConfiguredEmailBackend (logs + reports 0 sent), never the console backend
# in a deployment, because that reports success for mail it discarded. DEBUG
# keeps the console backend so local development can read what would go out.
# Tests use Django's locmem backend (pytest-django forces it).
CANOPY_EMAIL_ENABLED = env.bool("CANOPY_EMAIL_ENABLED", default=False)
CANOPY_SES_REGION = env("CANOPY_SES_REGION", default=env("AWS_REGION", default="us-east-1"))
# Tag every send with a configuration set so bounces and complaints are observed.
CANOPY_SES_CONFIGURATION_SET = env("CANOPY_SES_CONFIGURATION_SET", default="")
if CANOPY_EMAIL_ENABLED:
    EMAIL_BACKEND = "apps.common.email.SesEmailBackend"
elif DEBUG:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
else:
    EMAIL_BACKEND = "apps.common.email.NotConfiguredEmailBackend"

# --- Mail domains (apps/mail) ---
# A workspace's own domain, run through SES in the labs account
# (deploy/aws/canopy-mail.cfn.yaml). OFF until the stack exists: every inbound
# and send path refuses, and says so, while this is false.
MAIL_ENABLED = env.bool("MAIL_ENABLED", default=False)
MAIL_SES_REGION = env("MAIL_SES_REGION", default=CANOPY_SES_REGION)

# AWS roles canopy-web vends to agents for at most an hour at a time (apps/agents/api_aws.py):
# name -> role ARN, JSON. Each role's trust policy must also name canopy-web's task
# role, and the task role must be allowed to assume it (canopy-web-task-role.cfn.yaml).
# What each role can do is CANOPY_AWS_ROLE_SUMMARIES, the line an approver reads.
CANOPY_AWS_ROLES = env.json("CANOPY_AWS_ROLES", default={
    "labs-read": "arn:aws:iam::858923557655:role/labs-jj-observe-readonly",
    "labs-observe": "arn:aws:iam::858923557655:role/labs-jj-observe-readonly",
    "labs-readwrite": "arn:aws:iam::858923557655:role/labs-jj-agent-readwrite",
    "labs-config": "arn:aws:iam::858923557655:role/labs-jj-agent-config",
})
# One line per role: what it can do, in the words the approval page shows
# (connect-labs infra/labs-observe-readonly.yml, labs-agent-readwrite.yml, labs-agent-config.yml).
# `labs-observe` is labs-read's old name, kept so older canopy CLIs and profiles keep working.
CANOPY_AWS_ROLE_SUMMARIES = env.json("CANOPY_AWS_ROLE_SUMMARIES", default={
    "labs-read": "Read everything in labs (AWS ReadOnlyAccess): raw app and load-balancer logs, S3 "
                 "objects, task definitions, CloudTrail. No secret values, no exec, no writes.",
    "labs-observe": "Read everything in labs (AWS ReadOnlyAccess): raw app and load-balancer logs, S3 "
                    "objects, task definitions, CloudTrail. No secret values, no exec, no writes.",
    "labs-readwrite": "Administer labs (AWS AdministratorAccess): change or delete nearly anything, run "
                      "commands on its servers, read app secrets, read and change production data, and make IAM "
                      "roles. AWS refuses only the guardrails: no org, SSO or IAM-user changes, no edits to the "
                      "access roles, no audit tampering, no deleting the production database or its backups, no "
                      "sharing snapshots, nothing on the canopy runner fleet, and spending limits.",
    "labs-config": "Create and update labs app secrets named labs-jj-app-*, and read labs' metadata, metrics and scrubbed "
                   "logs: not the raw logs, S3 objects and task definitions labs-read reads. "
                   "It never reads a secret value, deletes no secret and changes no IAM.",
})
# What each role can NEVER do, whatever a request's reason says: read by the approver (each `what`), and asked of the
# actions a request names (`aws_grants.refused`), so one that could not work is refused before a person is asked.
# A `denies` line is an action (`except` some) on anything, only `on` names like these, or on all but them (the role
# may take it `only_on` those); it copies a Deny, or
# something the role is never allowed, from the role's own policy in connect-labs infra/ (labs-agent-readwrite.yml,
# labs-agent-config.yml, labs-observe-readonly.yml). Change it with them, and list only what AWS ALWAYS refuses: a
# line that is too wide refuses an honest request. Running code on the production database is not here:
# labs-readwrite may, in an emergency labs' own tools do not cover (canopy agent-core/gating-baseline.json).
_AWS_ADMIN = "a person does it with their own AWS administrator sign-in"
_AWS_RUN = ["ecs:ExecuteCommand", "ecs:RunTask", "ecs:StartTask", "ssm:StartSession", "ssm:SendCommand"]
_AWS_RUN_INSTEAD = ("use labs' own tools; for an emergency they do not cover, labs-readwrite may run commands in labs "
                    "(never on a runner machine)")
_AWS_IDENTITY = ["organizations:*", "sso:*", "identitystore:*"]
#: What changes something, in services where no such verb is a read (`logs:StartQuery` is one, so logs is not here).
_AWS_WRITE = ("Add", "Allocate", "Associate", "Attach", "Authorize", "Cancel", "Change", "Continue", "Copy", "Create", "Delete",
              "Deregister", "Detach", "Disable", "Disassociate", "Enable", "Execute", "Failover", "Import", "Invoke",
              "Modify", "Promote", "Publish", "Purge", "Put", "Reboot", "Register", "Release", "Remove", "Replace", "Replicate",
              "Reset", "Restore", "Resume", "Revoke", "Rotate", "Run", "Send", "Set", "Start", "Stop", "Tag", "Terminate", "Untag", "Update")


def _aws_writes(*but: str) -> list[str]:
    services = ("autoscaling", "budgets", "cloudformation", "dynamodb", "ec2", "ecs", "elasticloadbalancing", "events", "iam",
                "lambda", "rds", "route53", "s3", "secretsmanager", "sns", "sqs", "ssm")
    return [*(f"{service}:{verb}*" for service in services if service not in but for verb in _AWS_WRITE),
            *(f"{service}:{verb}*" for service in ("logs", "kms") for verb in ("Create", "Delete", "Put", "Schedule"))]


_AWS_READ_NEVER = [
    {"what": "read a secret's value, decrypt with a KMS key or sign in to a database",
     "instead": "an app reads its own secrets when it starts; labs-config sets one without reading it",
     "denies": [{"actions": ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue", "kms:Decrypt",
                             "kms:GenerateDataKey*", "rds-db:connect"]}]},
    {"what": "run a command or a task anywhere", "instead": _AWS_RUN_INSTEAD, "denies": [{"actions": _AWS_RUN}]},
    {"what": "change anything", "instead": "ask for labs-config (app secrets) or labs-readwrite (the rest)",
     "denies": [{"actions": _aws_writes()}]},
]
CANOPY_AWS_ROLE_NEVER = env.json("CANOPY_AWS_ROLE_NEVER", default={
    "labs-read": _AWS_READ_NEVER,
    "labs-observe": _AWS_READ_NEVER,
    "labs-readwrite": [
        {"what": "run a command on, or change, a canopy runner machine, or touch the runners' groups, roles, stacks, "
                 "keys or boot secrets",
         "instead": "canopy-web itself resizes a fleet or replaces a machine for the fleet's owner, and what runners "
                    "run ships with a canopy-web deploy; for anything else a person uses their own AWS sign-in",
         "denies": [
             {"on": ["canopy-fleet-*", "canopy-cloud-runner*"],
              "actions": ["ssm:SendCommand", "ssm:StartSession", "ssm:ResumeSession", "ec2-instance-connect:SendSSHPublicKey",
                          "ec2-instance-connect:SendSerialConsoleSSHPublicKey", "ec2:ModifyInstanceAttribute",
                          "ec2:ModifyInstanceMetadataOptions", "ec2:StartInstances", "ec2:StopInstances",
                          "ec2:RebootInstances", "ec2:TerminateInstances", "ec2:AssociateIamInstanceProfile",
                          "ec2:ReplaceIamInstanceProfileAssociation", "ec2:DisassociateIamInstanceProfile",
                          "ec2:AttachVolume", "ec2:DetachVolume", "ec2:CreateImage", "ec2:CreateSnapshots",
                          "ec2:CreateTags", "ec2:DeleteTags"]},
             {"on": ["canopy-fleet-*"], "actions": ["autoscaling:*"],
              "except": ["autoscaling:Describe*", "autoscaling:Get*"]},
             {"on": ["canopy-fleet-*", "canopy-cloud-runner*"], "actions": ["cloudformation:*"],
              "except": ["cloudformation:Describe*", "cloudformation:Get*", "cloudformation:List*",
                         "cloudformation:Detect*", "cloudformation:ValidateTemplate",
                         "cloudformation:EstimateTemplateCost"]},
             {"on": ["canopy-fleet-*", "canopy-cloud-runner*"], "actions": ["iam:*"],
              "except": ["iam:Get*", "iam:List*", "iam:Generate*", "iam:Simulate*", "iam:*InstanceProfile*"]},
             {"on": ["canopy-runner-ecdh/*"], "actions": ["kms:*"], "except": ["kms:List*", "kms:CreateKey"]},
             {"on": ["canopy/cloud-runner/*"], "actions": ["secretsmanager:*"],
              "except": ["secretsmanager:Describe*", "secretsmanager:List*", "secretsmanager:GetResourcePolicy", "secretsmanager:GetRandomPassword",
                         "secretsmanager:BatchGetSecretValue", "secretsmanager:Stop*",
                         "secretsmanager:ValidateResourcePolicy"]}]},
        {"what": "change AWS Organizations, the account, Identity Center, IAM users, access keys or sign-in "
                 "providers, or the roles that give access to labs",
         "instead": _AWS_ADMIN,
         "denies": [
             {"actions": [*_AWS_IDENTITY, "account:*", "sso-directory:*", "iam:CreateUser", "iam:CreateAccessKey",
                          "iam:UpdateAccessKey", "iam:CreateLoginProfile", "iam:UpdateLoginProfile",
                          "iam:CreateServiceSpecificCredential", "iam:UploadSSHPublicKey",
                          "iam:UploadSigningCertificate", "iam:AddUserToGroup", "iam:AttachUserPolicy",
                          "iam:PutUserPolicy", "iam:CreateSAMLProvider", "iam:UpdateSAMLProvider",
                          "iam:CreateOpenIDConnectProvider"]},
             {"on": ["labs-jj-agent-*", "labs-jj-observe-readonly", "canopy-web-task-role"], "actions": ["iam:*"],
              "except": ["iam:Get*", "iam:List*", "iam:PassRole", "iam:Generate*", "iam:Simulate*",
                         "iam:*InstanceProfile*"]}]},
        {"what": "stop or change the audit trail", "instead": _AWS_ADMIN,
         "denies": [{"actions": ["cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail",
                                 "cloudtrail:PutEventSelectors", "cloudtrail:PutInsightSelectors"]}]},
        {"what": "delete the production database, its backups or a snapshot an agent did not make, or share or export "
                 "a snapshot",
         "instead": _AWS_ADMIN,
         "denies": [{"on": ["labs-jj-postgres"], "actions": ["rds:DeleteDBInstance"]},
                    {"only_on": ["labs-jj-agent-*"], "actions": ["rds:DeleteDBSnapshot"]},
                    {"actions": ["rds:DeleteDBCluster", "rds:DeleteDBClusterSnapshot", "rds:DeleteGlobalCluster",
                                 "rds:DeleteDBInstanceAutomatedBackup", "rds:ModifyDBSnapshotAttribute",
                                 "rds:ModifyDBClusterSnapshotAttribute", "rds:StartExportTask"]}]},
        {"what": "work outside us-east-1, start GPU or specialty machines, use Bedrock beyond embeddings, buy "
                 "reservations or subscriptions, or raise a quota",
         "instead": _AWS_ADMIN,
         "denies": [{"actions": ["sagemaker:*", "gamelift:*", "braket:*", "deadline:*", "elasticmapreduce:*",
                                 "emr-serverless:*", "emr-containers:*", "redshift:*", "redshift-serverless:*",
                                 "savingsplans:CreateSavingsPlan", "ec2:PurchaseReservedInstancesOffering",
                                 "ec2:PurchaseHostReservation", "ec2:PurchaseCapacityBlock", "ec2:AllocateHosts",
                                 "ec2:CreateCapacityReservation", "rds:PurchaseReservedDBInstancesOffering",
                                 "aws-marketplace:Subscribe", "route53domains:RegisterDomain",
                                 "servicequotas:RequestServiceQuotaIncrease"]}]},
        {"what": "change a budget or cost alert, or the stack that holds them", "instead": _AWS_ADMIN,
         "denies": [{"actions": ["budgets:ModifyBudget", "budgets:UpdateBudgetAction", "budgets:DeleteBudgetAction",
                                 "ce:UpdateAnomalyMonitor", "ce:DeleteAnomalyMonitor", "ce:UpdateAnomalySubscription",
                                 "ce:DeleteAnomalySubscription"]},
                    {"on": ["labs-jj-cost-guardrails", "labs-jj-cost-guardrails/*"],
                     "actions": ["cloudformation:DeleteStack", "cloudformation:UpdateStack",
                                 "cloudformation:CreateChangeSet", "cloudformation:ExecuteChangeSet"]}]},
    ],
    "labs-config": [
        {"what": "read a secret's value", "instead": "an app reads its own secrets when it starts",
         "denies": [{"actions": ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]}]},
        {"what": "delete or rotate a secret, change who may read one, or write one not named labs-jj-app-*",
         "instead": "ask for labs-readwrite",
         "denies": [{"actions": ["secretsmanager:DeleteSecret", "secretsmanager:RotateSecret",
                                 "secretsmanager:PutResourcePolicy", "secretsmanager:DeleteResourcePolicy",
                                 "secretsmanager:UntagResource", "secretsmanager:RestoreSecret",
                                 "secretsmanager:UpdateSecretVersionStage", "secretsmanager:ReplicateSecret*"]},
                    {"only_on": ["labs-jj-app-*"],
                     "actions": ["secretsmanager:CreateSecret", "secretsmanager:PutSecretValue",
                                 "secretsmanager:UpdateSecret", "secretsmanager:TagResource"]}]},
        {"what": "change IAM, AWS Organizations or Identity Center",
         "instead": "ask for labs-readwrite for an app's own IAM role; the rest a person does with their own AWS "
                    "administrator sign-in",
         "denies": [{"actions": [*_AWS_IDENTITY, "iam:*"]}]},
        {"what": "run a command or a task anywhere", "instead": _AWS_RUN_INSTEAD, "denies": [{"actions": _AWS_RUN}]},
        {"what": "change anything but app secrets", "instead": "ask for labs-readwrite",
         "denies": [{"actions": _aws_writes("secretsmanager")}]},
    ],
})
# Fenced roles: name -> the agents that get the role with no approval. A listed role goes to
# the agents named, and to any other agent only while it holds a grant a person approved with a
# passkey (POST /api/agents/{slug}/aws-role-requests). Every role is fenced: labs-read is
# standing only for the devops agents, Ada and Hal; the write roles are request-only for
# every agent. labs-observe is labs-read's old name and is fenced the same.
CANOPY_AWS_ROLE_AGENTS = env.json("CANOPY_AWS_ROLE_AGENTS", default={
    "labs-read": ["ada", "hal"],
    "labs-observe": ["ada", "hal"],
    "labs-readwrite": [],
    "labs-config": [],
})
# Roles canopy-web never assumes itself: they reach an agent only SEALED (apps/agents/aws_sealed.py),
# made in an approver's browser with the role's own key on a passkey touch. Their trust no longer
# names canopy-web's task role (connect-labs infra/labs-agent-readwrite.yml, labs-agent-config.yml),
# so a custodial request or vend for one is refused here rather than failing at AWS.
CANOPY_AWS_SEALED_ONLY_ROLES = env.list("CANOPY_AWS_SEALED_ONLY_ROLES", default=["labs-readwrite", "labs-config"])
# AWS roles an app's approved job may use (apps/workspace_apps/jobs.py): name -> its ARN, the ONE app
# (`<workspace>/<key>`), repo (`owner/name`) and job it is for, and the line the approver reads. Never vended to an
# agent, and never without a live approval. Each role's trust policy names canopy-web's task role.
CANOPY_APP_JOB_AWS_ROLES = env.json("CANOPY_APP_JOB_AWS_ROLES", default={
    "ci-burst": {"arn": "arn:aws:iam::858923557655:role/ci-burst", "app": "dimagi/github-ci",
                 "repo": "dimagi-internal/canopy-web", "job": "ci-burst",
                 "summary": "Start single-use CI machines of four small sizes from one fixed template, only in their "
                            "own network, which reaches nothing else in AWS."},
    "ci-burst-destroy": {"arn": "arn:aws:iam::858923557655:role/ci-burst-destroy", "app": "dimagi/github-ci",
                         "repo": "dimagi-internal/canopy-web", "job": "ci-burst",
                         "summary": "List machines, and destroy the ones a CI burst started. Nothing else."},
})
CANOPY_AWS_STS_REGION = env("CANOPY_AWS_STS_REGION", default="us-east-1")
MAIL_INBOUND_BUCKET = env("MAIL_INBOUND_BUCKET", default="")
MAIL_INBOUND_TOPIC_ARN = env("MAIL_INBOUND_TOPIC_ARN", default="")
MAIL_EVENTS_TOPIC_ARN = env("MAIL_EVENTS_TOPIC_ARN", default="")
MAIL_CONFIGURATION_SET = env("MAIL_CONFIGURATION_SET", default="canopy-tenant-mail")
# OUR receiver for SES mail — the one Authentication-Results header we trust.
MAIL_SES_AUTHSERV_ID = env("MAIL_SES_AUTHSERV_ID", default="amazonses.com")
MAIL_INBOUND_MX = env("MAIL_INBOUND_MX", default="inbound-smtp.us-east-1.amazonaws.com")
MAIL_FORWARDER_LOCAL_PART = "canopy-forwarder"
# Where the DMARC record canopy asks for sends aggregate reports (rua). Daily machine mail
# nobody reads: the catch-all never takes it, so only an explicit route on this address does.
MAIL_DMARC_LOCAL_PART = "dmarc"
# A domain still pending DNS after this many days no longer holds its name: adding it
# again (from any workspace) releases the stale row and its SES identity first.
MAIL_PENDING_DOMAIN_TTL_DAYS = env.int("MAIL_PENDING_DOMAIN_TTL_DAYS", default=7)
# Bytes one agent mailbox (workspace + address) may hold, in and out. Past it the oldest
# mail is evicted after each delivery (apps/mail/storage.py). 0 turns the cap off.
MAIL_MAILBOX_CAP_BYTES = env.int("MAIL_MAILBOX_CAP_BYTES", default=100 * 1024 * 1024)
# Bytes of attachments one inbound agent message may keep. Past it the attachments that do
# not fit are recorded (name, type, size) but their content is not stored. 0 = no limit.
MAIL_MAX_ATTACHMENT_BYTES = env.int("MAIL_MAX_ATTACHMENT_BYTES", default=10 * 1024 * 1024)
# How many messages an agent may send on one hosted thread after a person last wrote before
# other agents' mail stops waking it (apps/mail/agent_mail.py `_agent_chain`). 0 = no limit.
MAIL_AGENT_REPLIES_PER_PERSON = env.int("MAIL_AGENT_REPLIES_PER_PERSON", default=3)
# The same limit on mail that also goes to a team address, where every message wakes the whole
# team: two is what canopy's advisor protocol allows (agent-core/advisor.md). 0 = no limit.
MAIL_TEAM_REPLIES_PER_PERSON = env.int("MAIL_TEAM_REPLIES_PER_PERSON", default=2)
# Platform domains (and their subdomains) no workspace may register: their SES identities
# belong to Dimagi/AWS, and a tenant must never be able to alter or delete them.
MAIL_RESERVED_DOMAINS = env.list(
    "MAIL_RESERVED_DOMAINS", default=["dimagi.com", "dimagi-ai.com", "amazonses.com", "amazonaws.com"])
# Domains whose addresses are for agents only: nobody signs in to them as themselves. An
# agent's own canopy login may be created by its admin (not only a workspace admin) when its
# address is at one of these — apps/agents/agent_login.py. dimagi-ai.com is the agents' Google
# domain; dimagi.ai is the one canopy hosts their mailboxes on.
AGENT_LOGIN_DOMAINS = env.list("AGENT_LOGIN_DOMAINS", default=["dimagi-ai.com", "dimagi.ai"])
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Canopy <noreply@localhost>")
# Email that workspace apps send (apps/workspace_apps/app_email/): off unless this is on, and even then an app
# sends nothing until its workspace's admin turns it on. Sent through canopy's own configuration set, whose
# bounces and complaints reach /api/mail/ses/events/.
WORKSPACE_APPS_SEND_EMAIL = env.bool("WORKSPACE_APPS_SEND_EMAIL", default=False)
WORKSPACE_APPS_FROM_ADDRESS = env("WORKSPACE_APPS_FROM_ADDRESS", default="apps@canopy.dimagi.com")
WORKSPACE_APPS_SES_CONFIGURATION_SET = env("WORKSPACE_APPS_SES_CONFIGURATION_SET", default=MAIL_CONFIGURATION_SET)
# Who is emailed when someone sends suggested edits on a review (apps/reviews/notify.py).
# ACE runs the DDD loops that post these reviews, so it reads them for now; the person
# who sent the suggestions is cc'd. Only those with a login in the review's own organisation are
# mailed; a review of any other goes to its owner. Comma-separated to widen it without a deploy of code.
REVIEW_SUGGESTION_NOTIFY_TO = env.list("REVIEW_SUGGESTION_NOTIFY_TO", default=["ace@dimagi-ai.com"])
# Who reads access requests from the public site's request-access form
# (apps/beta_requests). Empty = record them without mailing anyone.
CANOPY_BETA_REQUESTS_TO = env("CANOPY_BETA_REQUESTS_TO", default="jjackson@dimagi.com")
# Off while the local apps framework is being practised on: a submission from a workspace
# offering local apps is released at once and shown as unreviewed. On, it needs the
# `local_app.release` approval. docs/architecture/local-apps.md
LOCAL_APPS_REQUIRE_APPROVAL = env.bool("LOCAL_APPS_REQUIRE_APPROVAL", default=False)
# Who may SET the fleet hold (apps/harness/models/fleet.py::FleetHold) without being a
# superuser. Holding only stops new work and loses nothing, so the agent that conducts
# the fleet (Ada) can pull the brake the moment something looks wrong; RELEASING stays
# superuser-only, so an agent can stop the fleet but never restart it.
CANOPY_FLEET_HOLDERS = env.list("CANOPY_FLEET_HOLDERS", default=["ada@dimagi-ai.com"])
# The agents that coach today, comma-separated: each gets a `CoachingRole` in its own workspace when
# the coaching tables are first filled (migration 0072). After that, who coaches is data
# (`/api/workspaces/{slug}/coaches/`), never this setting.
COACHING_AGENT_SLUGS = env("COACHING_AGENT_SLUGS", default="trellis,ada")
# Django mails ADMINS on every unhandled 500 once a real backend is live;
# connect-labs learned that the hard way (a message every two minutes into
# DeliveryDelay on a fresh domain). Errors go to CloudWatch; never mail them.
ADMINS: list = []
MANAGERS: list = []

# CORS
if DEBUG:
    CORS_ALLOW_ALL_ORIGINS = True
else:
    # Only the API, and only for a live host site's declared origins
    # (apps/embedding/cors.py), with no cookies: a host site's page calls
    # canopy with a Bearer token it holds, and that token is all it carries.
    CORS_URLS_REGEX = r"^/api/.*$"

# --- Logging ---
# Without a LOGGING config, anything our code logs falls through to
# Python's `lastResort` handler: WARNING+ to stderr, with no timestamp, level or
# logger name. Combined with allauth rendering a failed OAuth callback as HTTP
# 200, that leaves the container emitting uvicorn access lines and essentially
# nothing else, so an auth incident has to be reconstructed from status codes
# and a repeated query param.
#
# `disable_existing_loggers: False` is load-bearing: uvicorn configures its own
# loggers (its startup and error lines), and Django applies this dictConfig at
# settings load. Setting it True would silence them.
#
# No log line carries a client address, a concrete path or a query string — a
# path can be a bearer link (`/share/<token>`) and a query a live ticket.
# uvicorn's access log is off (`--no-access-log` in the Dockerfile, and silenced
# below), and `redact` (apps/common/log_redact.py) folds what remains to the
# route template. tests/test_logs_carry_no_request_detail.py pins it.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        # The X-Request-Id of the request in flight (apps/common/request_context).
        "request_id": {"()": "apps.common.request_context.RequestIdFilter"},
        "redact": {"()": "apps.common.log_redact.RedactRequestDetail"},
    },
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} [{request_id}] {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
            "filters": ["request_id", "redact"],
        },
    },
    "loggers": {
        # uvicorn's access log: client address + full path and query per request.
        "uvicorn.access": {"handlers": [], "level": "CRITICAL", "propagate": False},
        # uvicorn's own handler prints its WebSocket handshake lines (client
        # address, path with query); the filter on the logger folds them.
        "uvicorn.error": {"filters": ["redact"]},
        # One TURN_CREATED / SESSION_CREATED line per creation, saying who, from
        # what, and under which parent (apps/harness/provenance.py). INFO always:
        # it is the audit trail for "what created this turn?".
        "canopy.provenance": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        # Our own code. WARNING by default; DJANGO_LOG_LEVEL=DEBUG turns the
        # volume up without a code change when something needs watching live.
        "apps": {
            "handlers": ["console"],
            "level": env("DJANGO_LOG_LEVEL", default="WARNING"),
            "propagate": False,
        },
        # Push at INFO: one line per notification actually sent (and per
        # subscription pruned). Low volume, and the only way to answer "am I
        # getting notifications?" from the logs rather than from someone's phone.
        "apps.push": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        # Token reports at INFO: one line per report, with the ids of the sessions
        # canopy did not know. The only trace of tokens that were not kept.
        "apps.harness.usage": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        # Memory search at INFO: one "hcp search:" line per search (how many
        # entries were scored, how many returned, the closest meaning, the
        # embedding call's time). Says nothing of what the entries say.
        "apps.contacts.hcp": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        # allauth's own complaints about the auth cycle, which we otherwise
        # never see (see CustomSocialAccountAdapter.on_authentication_error).
        "allauth": {
            "handlers": ["console"],
            "level": env("DJANGO_LOG_LEVEL", default="WARNING"),
            "propagate": False,
        },
    },
}


# --- The model a turn starts on --------------------------------------------------------------
# Per CLI, for a turn whose agent names none in `Agent.cli_models` (and every project turn,
# which has no agent): without it a runner's CLI starts on its account's own default, which is
# not the model people get on their own machines (apps/harness/claim_payload.py::start_model).
# `[1m]` is what selects Claude Code's 1M-token window; the bare `opus` alias does not.
DEFAULT_CLI_MODELS = env.dict("DEFAULT_CLI_MODELS", default={"claude-code": "opus[1m]"})


