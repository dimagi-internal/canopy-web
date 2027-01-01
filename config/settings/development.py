"""
Development settings for canopy-web.
"""
from .base import *  # noqa: F401, F403

DEBUG = True

# No real OAuth client keys here: generate throwaway ones per process
# (apps/host_grants/client_identity.py). A deployment never does this.
CANOPY_OAUTH_EPHEMERAL_KEYS = True

# The Vite dev server (port 3000) proxies /api here, so browser POSTs carry an
# Origin of http://localhost:3000. Trust it so Django's CSRF origin check passes
# in dev (in prod the SPA is same-origin, handled by production.py).
CSRF_TRUSTED_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

# One `max_migration.txt` per app (django-linear-migrations, a dev extra): its
# `makemigrations` keeps the file current, so two branches that each add an app's
# next migration conflict in git at rebase; `manage.py rebase_migration <app>`
# renumbers yours → docs/architecture/deploy.md § Writing a migration.
# Guarded: a dev env synced without the dev tools (`--no-default-groups`) still starts.
import importlib.util as _importlib_util  # noqa: E402

if _importlib_util.find_spec("django_linear_migrations"):
    INSTALLED_APPS = [*INSTALLED_APPS, "django_linear_migrations"]  # noqa: F405

# A built frontend (`cd frontend && npx vite build`) is served as in production: the sandbox a dynamic view or
# app page runs in (apps/dynamic_views/frame.py) loads its code from /assets/, and the dev server proxies it here.
if FRONTEND_DIST_DIR.is_dir():  # noqa: F405 (from base.py *)
    WHITENOISE_ROOT = FRONTEND_DIST_DIR  # noqa: F405
