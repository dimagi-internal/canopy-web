"""A cloud box says which ACP adapter its turns start beside the one its code pins (`acp_adapter`):
its code can be current while the adapter is an older one."""
from __future__ import annotations

import json
import os

import pytest


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    core = cloud_runner._acp_core()
    if core is None or not hasattr(core, "adapter_status"):
        pytest.skip("canopy_acp not importable here")

    def make(version: str, *, pinned: str, executor: str = "acp"):
        pkg = tmp_path / "node_modules" / core.ADAPTER_PACKAGE
        (pkg / "dist").mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"version": version}))
        entry = pkg / "dist" / "index.js"
        entry.write_text("#!/bin/sh\n")
        entry.chmod(0o755)
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / "claude-agent-acp").symlink_to(entry)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}/usr/bin:/bin")
        monkeypatch.delenv("ACP_ADAPTER_PATH", raising=False)
        monkeypatch.setattr(cloud_runner, "RUNNER_EXECUTOR", executor)
        monkeypatch.setattr(cloud_runner, "RUNNER_SRC_DIR", str(tmp_path / "src"))
        client = tmp_path / "src" / "runner" / "canopy_acp" / "canopy_acp" / "client.py"
        client.parent.mkdir(parents=True)
        client.write_text(f'ADAPTER_VERSION = "{pinned}"\n')
        monkeypatch.setattr(cloud_runner, "_BOOTSTRAPPED_AT", 1.0)
        cloud_runner._HEALTH.pop("acp_adapter", None)

        def reported():
            return next((c for c in cloud_runner.health_report()["checks"] if c["name"] == "acp_adapter"), None)
        return reported
    return make


def test_an_adapter_older_than_the_codes_pin_is_amber_and_names_both(box):
    check = box("0.109.1", pinned="0.119.2")()
    assert check["status"] == "warn"
    assert "0.109.1" in check["detail"] and "0.119.2" in check["detail"]


def test_the_pin_is_the_synced_clones_not_the_one_the_daemon_imported(box):
    check = box("99.0.1", pinned="99.0.1")()
    assert (check["status"], check["detail"]) == ("ok", "ACP adapter 99.0.1")


def test_a_box_that_runs_no_adapter_says_nothing_of_one(box):
    assert box("0.109.1", pinned="0.119.2", executor="cli")() is None
