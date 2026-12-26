"""Development settings for the browser suite's SQLite database (`frontend/e2e/backend.sh`): tables built straight
from the models, as `pytest --nomigrations` does. Replaying every migration on SQLite takes longer than Playwright
waits for the API, so with no Docker the suite and the page harness never started. Nothing a migration writes as DATA
is there; the seeds make what the specs need. CI and Docker runs are on Postgres and migrate as production does."""
from .development import *  # noqa: F401,F403


class _NoMigrations:
    def __contains__(self, app):
        return True

    def __getitem__(self, app):
        return None


MIGRATION_MODULES = _NoMigrations()
