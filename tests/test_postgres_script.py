"""scripts/test_postgres.sh keeps a migrated database for as long as CI keeps its own."""
from __future__ import annotations

import json
import os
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


@pytest.mark.skipif(not shutil.which("jq"), reason="needs jq, which CI has")
@pytest.mark.parametrize("event, downloads", [("push", True), ("workflow_dispatch", False)])
def test_a_checkout_of_a_fork_asks_this_repository_and_takes_only_a_push(tmp_path, event, downloads):
    """Every checkout on a machine shares the database, so none may bring in another repository's."""
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "remote", "add", "origin", "https://github.com/outsider/canopy-web.git"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "--no-verify", "-m", "x"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    run = {"id": 7, "head_sha": head, "head_branch": "main", "repository_id": 1, "head_repository_id": 1}
    (tmp_path / "artifacts").write_text(json.dumps({"artifacts": [{"expired": False, "workflow_run": run}]}))
    (tmp_path / "gh").write_text(f"""#!/bin/bash
echo "$*" >> {tmp_path}/asked
case "$2" in
  */artifacts*) jq -r "$4" {tmp_path}/artifacts ;;
  */runs/7) echo {event} ;;
  *) exit 1 ;;
esac
""")
    (tmp_path / "gh").chmod(0o755)
    script = (ROOT / "scripts/test_postgres.sh").read_text()
    from_ci = re.search(r"^from_ci\(\).*?^\)$", script, re.S | re.M)[0]
    subprocess.run(["bash", "-c", f"ROOT={tmp_path}\n{from_ci}\nfrom_ci"], cwd=tmp_path,
                   env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True)
    asked = (tmp_path / "asked").read_text()
    assert "repos/dimagi-internal/canopy-web/" in asked and "outsider" not in asked
    assert ("run download 7 --repo dimagi-internal/canopy-web " in asked) is downloads
