"""A machine says which adapter its turns start and which one its code pins (`adapter_status`)."""
import json
import os

import pytest

from canopy_acp import client
from canopy_acp.client import ADAPTER_PACKAGE, ADAPTER_VERSION, adapter_status


def _install(root, version):
    dist = root / "node_modules" / ADAPTER_PACKAGE / "dist"
    dist.mkdir(parents=True)
    (dist / "index.js").write_text("")
    (dist.parent / "package.json").write_text(json.dumps({"version": version}))
    return dist / "index.js"


def test_the_pinned_version_is_ok_and_is_named(tmp_path):
    got = adapter_status(["node", str(_install(tmp_path, ADAPTER_VERSION))])
    assert (got["status"], got["version"], got["wanted"]) == ("ok", ADAPTER_VERSION, ADAPTER_VERSION)
    assert ADAPTER_VERSION in got["detail"]


def test_another_version_is_a_mismatch_naming_both(tmp_path):
    got = adapter_status(["node", str(_install(tmp_path, "0.109.1"))])
    assert (got["status"], got["version"]) == ("mismatch", "0.109.1")
    assert "0.109.1" in got["detail"] and ADAPTER_VERSION in got["detail"]


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs a privilege on Windows")
def test_the_command_on_path_is_followed_to_its_package(tmp_path, monkeypatch):
    """The shared toolchain's bin is a link to a link into node_modules."""
    entry = _install(tmp_path, "0.109.1")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "claude-agent-acp").symlink_to(entry)
    (tmp_path / "tool").symlink_to(tmp_path / "bin" / "claude-agent-acp")
    monkeypatch.setattr(client, "find_adapter", lambda explicit=None: [str(tmp_path / "tool")])
    assert adapter_status()["version"] == "0.109.1"


def test_the_pin_can_be_the_callers(tmp_path):
    """A daemon that imported an older canopy_acp compares with the pin of the code on disk."""
    argv = ["node", str(_install(tmp_path, "9.9.9"))]
    assert adapter_status(argv, wanted="9.9.9")["status"] == "ok"
    assert adapter_status(argv, wanted="9.9.10")["status"] == "mismatch"


def test_none_installed_and_one_that_does_not_say(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "find_adapter", lambda explicit=None: None)
    assert adapter_status()["status"] == "missing"
    odd = tmp_path / "claude-agent-acp"
    odd.write_text("")
    assert adapter_status([str(odd)])["status"] == "unknown"
