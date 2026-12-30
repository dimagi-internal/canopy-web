"""
Test settings for canopy-web.

Uses SQLite in-memory database for fast test execution.
"""
from .base import *  # noqa: F401, F403

DEBUG = True
TESTING = True
# Tests share statements naming canopy-web; in production the flag stays off until CLIs ship.
CONNECTIONS_SERVER_STATEMENTS = True

# No real OAuth client keys here: generate throwaway ones per process
# (apps/host_grants/client_identity.py). A deployment never does this.
CANOPY_OAUTH_EPHEMERAL_KEYS = True
# The scheduled live probe starts a background thread; never in a test run.

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}

# Each app's `max_migration.txt` must name its one latest migration (a system
# check, so `manage.py check` in CI fails a stale or missing one); see development.py.
INSTALLED_APPS = [*INSTALLED_APPS, "django_linear_migrations"]  # noqa: F405

# Speed up password hashing in tests
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

# A one-time code lasts 30 seconds; a test that makes one just before they end sends it just after.
MFA_TOTP_TOLERANCE = 1

# Default tests to unauthenticated access so existing suites keep passing.
# Auth-specific tests override this per-test via settings().
REQUIRE_AUTH = False

# Memory's rollout gate (base.py): open in tests; tests of the gate itself narrow it.
HCP_PEOPLE = ["*"]
HCP_CONTACT_OPT_IN = True

# MCP Apps: no background index refresh threads in tests (a thread outlives the
# test's transaction); tests that want it call `mcp_apps_views._refresh` directly.
MCP_APPS_BACKGROUND_REFRESH = False

# The capability sweep has no clock of its own in tests: they call sweep() /
# sweep_tick() directly, and an ASGI lifespan a test enters must not start one.
CAPABILITY_SWEEP_INTERVAL_S = 0
# Likewise the Slack channel-ingest reader: tests call `ingest.tick()` / `advance()`.
SLACK_INGEST_TICK_S = 0
# Likewise the canopy-pat rotation: tests call `pat_rotation.tick()` / `rotate()`.
CANOPY_PAT_ROTATION_TICK_S = 0
CANOPY_SCHEDULE_TICK_S = 0
# And the one off-request clock (apps/common/ticks.py) they all run on: tests call
# a job's function, or `ticks.tick()`, directly.
TICK_BASE_S = 0

# A contact's send budget (apps/embedding/rate_limit.py::check_contact_send) is counted
# in the process cache, which outlives a test and whose contact ids repeat across
# tests: out of the way here; the tests of the budget set it per test.
CONTACT_SEND_PER_MINUTE = 100_000
CONTACT_SEND_PER_DAY = 100_000

# The turn-end settle archives sessions whose turn ran unattended: off here so a test that
# ends a turn keeps its session; the settle's own tests turn it on.
SESSION_SETTLE_ENABLED = False

# A conversation key canopy-web makes itself (`conversation_keys.ensure_key`) is RSA-4096 under
# the default policy: a second or so of CPU per sensitive conversation, which every sensitive
# suite would pay many times over. Here a conversation's key prefers P-256 (still allowing
# RSA); the RSA writers' own suites set the policy back to the default
# (`tests/test_conversation_keys_rsa.py`, `tests/test_conversation_key_rotation.py`).
CRYPTO_POLICY = {"kem": {"conversation": ["ecdh-es", "rsa-oaep-4096"]}}
