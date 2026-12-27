"""scripts/test_postgres.sh keeps a migrated database for as long as CI keeps its own."""
from __future__ import annotations

import re

import pytest

from tests._source import ROOT

pytestmark = pytest.mark.guard


def test_it_builds_a_new_database_when_ci_would():
    """A file CI's key has and the script's has not would leave tests here on an old schema."""
    action = (ROOT / ".github/actions/postgres-test-db/action.yml").read_text()
    ci = set(re.findall(r"'([^']+)'", re.search(r"key: pg-testdb-\S+ hashFiles\((.+?)\)", action)[1]))
    script = (ROOT / "scripts/test_postgres.sh").read_text()
    keyed = " ".join(line for line in script.splitlines() if line.startswith(("migrations=", "schema=")))
    assert "uv.lock" in ci and [path for path in sorted(ci) if path not in keyed] == []
