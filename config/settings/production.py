"""
Production Django settings for the AWS ECS Fargate deployment
(https://canopy.dimagi.com/; provisioned by deploy/aws/canopy-web.cfn.yaml).
"""
import logging
import os

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401, F403
from .base import INSECURE_DEV_SECRET_KEY, SECRET_KEY

DEBUG = False
# Never generate throwaway OAuth client keys in a deployment, whatever the env
# says: a host would cache a key that dies with this process.
CANOPY_OAUTH_EPHEMERAL_KEYS = False

# Refuse to boot on the insecure dev default. base.py keeps that default so local
# `runserver` works with no setup, but in production it must come from the
# environment (the SECRET_KEY secret in the ECS task def). This assertion is the
# durable fix for the DJANGO_SECRET_KEY/SECRET_KEY name mismatch that let prod
# silently sign cookies with the public placeholder — a misconfigured deploy now
# crashes loudly instead of running compromised.
if SECRET_KEY == INSECURE_DEV_SECRET_KEY:
    raise ImproperlyConfigured(
        "SECRET_KEY is the insecure dev default in a production settings module. "
        "Set the SECRET_KEY environment variable to a strong secret "
        "(ECS task def maps it from the canopy-web/django-secret-key Secrets Manager entry)."
    )

# Cloud Run sets PORT; uvicorn binds to it.
# ALLOWED_HOSTS was declared as a list type in base.py, so env() returns a list.
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["*"])

# Security headers — Cloud Run terminates TLS
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

# Static files — served by WhiteNoise in the single Cloud Run service
STATIC_URL = "/static/"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

# Also serve the built SPA (frontend/dist) at the root via WhiteNoise.
# WHITENOISE_INDEX_FILE makes it return index.html for directory requests
# like '/'. Routes that aren't files (e.g. /projects) fall through to Django's
# spa_view, which also returns index.html so React Router can take over.
WHITENOISE_ROOT = FRONTEND_DIST_DIR  # noqa: F405 (from base.py *)
WHITENOISE_INDEX_FILE = True

# The passkey relying party, pinned. Left to fall back to the request's Host, it
# would follow whatever Host header reached the container, and the deployment runs
# ALLOWED_HOSTS=["*"] behind the ALB (connectlabs.py). The env vars still override.
PASSKEY_RP_ID = env("PASSKEY_RP_ID", default="") or "canopy.dimagi.com"  # noqa: F405
_passkey_origins = env("PASSKEY_ORIGINS", default="")  # noqa: F405 (env from base.py *)
PASSKEY_ORIGINS = [o.strip() for o in _passkey_origins.split(",") if o.strip()] or [
    "https://canopy.dimagi.com"]

# CSRF trusted origins in prod come from ALLOWED_HOSTS
CSRF_TRUSTED_ORIGINS = [f"https://{h}" for h in ALLOWED_HOSTS if h and h != "*"]

# Database — Cloud SQL via Unix socket
# DATABASE_URL format: postgres://USER:PASSWORD@//cloudsql/PROJECT:REGION:INSTANCE/DBNAME
# django-environ handles the //cloudsql/ socket path automatically

# Logging — REAL JSON (apps/common/log_format.JsonFormatter). This was a format
# string shaped like JSON, which broke on any quote in a message and carried no
# timestamp, logger name or request id. `request_id` comes from
# apps/common/request_context.RequestIdFilter (the X-Request-Id of the request in
# flight). `canopy.provenance` is the TURN_CREATED / SESSION_CREATED audit line.
# What is logged, at which level, and how to read it: docs/architecture/logging.md.
logging.captureWarnings(True)  # a Python warning is a log line (`py.warnings`), not bare text

# FastMCP otherwise gives its logger its own handler, in plain text, when it is imported.
os.environ.setdefault("FASTMCP_LOG_ENABLED", "false")

CANOPY_REPORT_ERRORS = env.bool("CANOPY_REPORT_ERRORS", default=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {"()": "apps.common.request_context.RequestIdFilter"},
        # No client address, concrete path or query string in any line
        # (apps/common/log_redact.py; see the note on LOGGING in base.py).
        "redact": {"()": "apps.common.log_redact.RedactRequestDetail"},
        "tool_refusal": {"()": "apps.common.log_redact.ToolRefusalIsAWarning"},
        "no_connection_noise": {"()": "apps.common.log_redact.DropConnectionNoise"},
    },
    "formatters": {
        "json": {"()": "apps.common.log_format.JsonFormatter"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["request_id", "redact"],
        },
        "mcp_console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["request_id", "redact", "tool_refusal"],
        },
    },
    "loggers": {
        "uvicorn.access": {"handlers": [], "level": "CRITICAL", "propagate": False},
        "uvicorn.error": {"filters": ["redact", "no_connection_noise"]},
        # uvicorn's own handler writes plain text, one log event per line of a traceback.
        "uvicorn": {"handlers": ["console"], "level": "INFO", "propagate": False},
        # Libraries that write a line per call at INFO. httpx's carries the concrete URL.
        "httpx": {"level": "WARNING"},
        "httpx2": {"level": "WARNING"},
        "httpcore": {"level": "WARNING"},
        "dulwich": {"level": "WARNING"},
        "mcp": {"level": "WARNING"},
        "fastmcp": {"handlers": ["mcp_console"], "level": "WARNING", "propagate": False},
        "canopy.provenance": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
}
