"""A laptop runner reports the ACP adapter it runs beside the one it should run (`acp_adapter`)."""
from __future__ import annotations

import json

import pytest

from canopy_runner import headless, main
from canopy_runner.config import Config

acp = pytest.importorskip("canopy_acp")


def _runs(monkeypatch, tmp_path, version):
    dist = tmp_path / "node_modules" / acp.ADAPTER_PACKAGE / "dist"
    dist.mkdir(parents=True)
    (dist.parent / "package.json").write_text(json.dumps({"version": version}))
    monkeypatch.setattr(headless, "adapter_argv", lambda: ["node", str(dist / "index.js")])


def test_the_pinned_adapter_is_ok(monkeypatch, tmp_path):
    _runs(monkeypatch, tmp_path, acp.ADAPTER_VERSION)
    check = main._adapter_health()
    assert (check["name"], check["status"]) == ("acp_adapter", "ok")
    assert acp.ADAPTER_VERSION in check["detail"]


def test_another_adapter_is_amber_and_names_both(monkeypatch, tmp_path):
    _runs(monkeypatch, tmp_path, "0.0.1")
    cfg = Config(base_url="http://x", token="t", runner_id="r-1",
                 emdash_db=str(tmp_path / "e.db"), state_path=str(tmp_path / "state.json"))
    check = next(c for c in main._laptop_health(cfg)["checks"] if c["name"] == "acp_adapter")
    assert check["status"] == "warn"
    assert "0.0.1" in check["detail"] and acp.ADAPTER_VERSION in check["detail"]


def test_a_laptop_without_one_claims_nothing(monkeypatch):
    monkeypatch.setattr(headless, "adapter_argv", lambda: None)
    assert main._adapter_health() is None
