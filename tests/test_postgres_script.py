"""scripts/test_postgres.sh keeps a migrated database for as long as CI keeps its own."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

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


def test_a_new_machine_starts_from_the_database_ci_offers():
    """Without it every migration is replayed: twenty minutes on a busy machine."""
    action = (ROOT / ".github/actions/postgres-test-db/action.yml").read_text()
    offer = action.split("Offer it to the machines", 1)[1]
    made = (ROOT / "scripts/ci_postgres_test_db.sh").read_text()
    script = (ROOT / "scripts/test_postgres.sh").read_text()
    name = re.search(r"name: (\S+)", offer)[1]
    assert f"artifacts?name={name}&" in script and f"--name {name} " in script
    for file in ("testdb.dump", "testdb.schema"):
        assert f"/tmp/{file}" in offer and f"/tmp/{file}" in made and f'"$made/{file}"' in script


@pytest.mark.skipif(not shutil.which("jq"), reason="needs jq, which CI has")
def test_it_takes_the_database_only_from_main_of_this_repository():
    """A pull request may upload an artifact of any name, and restoring a dump runs what it says."""
    script = (ROOT / "scripts/test_postgres.sh").read_text()
    wanted = re.search(r"--jq '(\.artifacts\[\].+?)'\) \|\| exit", script, re.S)[1]

    def artifact(run, branch="main", head=1, expired=False):
        made_by = {"id": run, "head_sha": f"sha{run}", "head_branch": branch, "head_repository_id": head}
        return {"expired": expired, "workflow_run": made_by | {"repository_id": 1}}

    answer = {"artifacts": [artifact(1, head=2), artifact(2, branch="work"), artifact(3, expired=True), artifact(4)]}
    chosen = subprocess.run(["jq", "-r", wanted], input=json.dumps(answer), capture_output=True, text=True, check=True)
    assert chosen.stdout.split("\n") == ["4 sha4", ""]
