"""Test settings on PostgreSQL: what CI runs the whole suite on. Its jobs point
DATABASE_URL at a pgvector/pgvector service; locally:

    docker run -d -p 5433:5432 -e POSTGRES_PASSWORD=postgres pgvector/pgvector:pg18
    DATABASE_URL=postgres://postgres:postgres@localhost:5433/postgres \
      uv run pytest --ds=config.settings.pgtest tests/test_kb_vectors_pg.py

Not named test_*.py: pytest would collect it as a test module on every run.
"""
from .test import *  # noqa: F401, F403
from .base import env

DATABASES = {"default": env.db("DATABASE_URL")}
# A socket directory, when the server shares this machine: cheaper per query than TCP.
if socket_dir := env.str("PG_TEST_SOCKET", default=""):
    DATABASES["default"]["HOST"] = socket_dir
