"""The canopy CLI follows the plugin: reinstalled when behind, left alone otherwise."""
import sys
import json
import subprocess

import pytest

from canopy_runner import cli_refresh


@pytest.fixture
def box(tmp_path, monkeypatch):
    manifest = tmp_path / ".claude/plugins/marketplaces/canopy/plugins/canopy/.claude-plugin"
    manifest.mkdir(parents=True)
    (manifest / "plugin.json").write_text(json.dumps({"version": "0.2.750"}))
    bin_ = tmp_path / ".local/bin"
    bin_.mkdir(parents=True)
    for name in ("canopy", "uv"):
        (bin_ / name).write_text("")
        (bin_ / name).chmod(0o755)
    monkeypatch.setattr(cli_refresh.shutil, "which", lambda _n: None)
    monkeypatch.setattr(cli_refresh, "canopy_cli", lambda home: str(bin_ / "canopy"))
    from canopy_runner import desktop
    monkeypatch.setattr(desktop, "claude_cli", lambda: None)
    return tmp_path


def _runner(version, calls):
    def run(cmd, **kw):
        calls.append(cmd)
        out = f"canopy {version}\n" if cmd[-1] == "--version" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def test_a_cli_behind_the_plugin_is_reinstalled_from_the_clone(box):
    calls = []
    assert cli_refresh.check(home=box, run=_runner("0.2.685", calls)) == "refreshed"
    install = calls[-1]
    assert install[1:5] == ["tool", "install", "--reinstall", "--force"]
    assert install[-1] == str(box / ".claude/plugins/marketplaces/canopy")


@pytest.mark.parametrize("version", ["0.2.750", "0.2.760"])
def test_a_current_or_newer_cli_is_left_alone(box, version):
    calls = []
    assert cli_refresh.check(home=box, run=_runner(version, calls)) == "current"
    assert not any("install" in c for c in calls)


def test_no_clone_or_no_cli_does_nothing(box, monkeypatch):
    calls = []
    monkeypatch.setattr(cli_refresh, "canopy_cli", lambda home: None)
    assert cli_refresh.check(home=box, run=_runner("0.2.1", calls)) == "no canopy CLI"
    assert cli_refresh.check(home=box / "nowhere", run=_runner("0.2.1", calls)) == \
        "no canopy marketplace clone"
    assert not any("install" in c for c in calls)


def test_a_failed_reinstall_is_logged_and_retried_later(box):
    def run(cmd, **kw):
        if cmd[-1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, "canopy 0.2.685", "")
        return subprocess.CompletedProcess(cmd, 1, "", "canopy.exe is in use")
    assert cli_refresh.check(home=box, run=run) == "reinstall failed"


def test_start_checks_on_a_cadence_and_can_be_turned_off(box, monkeypatch):
    seen = []
    monkeypatch.setattr(cli_refresh, "check", lambda **kw: seen.append(kw))
    cli_refresh.start(every=0, sleep=lambda _s: None, max_checks=2, home=box).join(5)
    assert len(seen) == 2
    monkeypatch.setenv("CANOPY_CLI_REFRESH", "0")
    assert cli_refresh.start() is None


@pytest.mark.skipif(sys.platform == "win32", reason="plants the receipt in uv's POSIX data dir (~/.local/share); cli_extras.receipt_path reads %APPDATA% on Windows")
def test_a_reinstall_keeps_what_was_installed_beside_canopy(box, monkeypatch):
    """A bare reinstall drops every `--with`: the KB engine vanishes on the
    next canopy release and `canopy kb build` fails."""
    receipt = box / ".local/share/uv/tools/canopy/uv-receipt.toml"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('''[tool]
requirements = [
    { name = "canopy", directory = "/home/u/.claude/plugins/marketplaces/canopy" },
    { name = "canopy-kb", git = "https://github.com/dimagi-internal/canopy-web.git?subdirectory=packages%2Fcanopy_kb" },
    { name = "openpyxl" },
    { name = "httpx", specifier = ">=0.27", extras = ["http2"] },
]
''')
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    calls = []
    assert cli_refresh.check(home=box, run=_runner("0.2.685", calls)) == "refreshed"
    install = calls[-1]
    withs = [install[i + 1] for i, a in enumerate(install) if a == "--with"]
    assert withs == ["canopy-kb @ git+https://github.com/dimagi-internal/canopy-web.git"
                     "#subdirectory=packages/canopy_kb", "openpyxl", "httpx[http2]>=0.27"]
    assert install[-1] == str(box / ".claude/plugins/marketplaces/canopy")


def test_no_receipt_reinstalls_bare(box, monkeypatch):
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    calls = []
    cli_refresh.check(home=box, run=_runner("0.2.685", calls))
    assert "--with" not in calls[-1]


def test_versions_report_the_cli_and_the_installed_plugin(box, monkeypatch):
    monkeypatch.setattr(cli_refresh, "_versions", {"at": 0.0, "v": {}})
    installed = box / ".claude/plugins/installed_plugins.json"
    installed.write_text(json.dumps({"plugins": {"canopy@canopy": [{"version": "0.2.926"}]}}))
    calls = []
    got = cli_refresh.versions(home=box, run=_runner("0.2.925", calls), now=1000.0)
    assert got == {"canopy_version": "0.2.925", "canopy_plugin_version": "0.2.926"}
    # Reused within the TTL: no second `canopy --version`.
    cli_refresh.versions(home=box, run=_runner("0.2.999", calls), now=1100.0)
    assert len(calls) == 1


def test_versions_fail_open_to_unknown(box, monkeypatch):
    monkeypatch.setattr(cli_refresh, "_versions", {"at": 0.0, "v": {}})
    monkeypatch.setattr(cli_refresh, "canopy_cli", lambda home: None)
    got = cli_refresh.versions(home=box / "nowhere", run=_runner("0.2.1", []), now=1.0)
    assert got == {"canopy_version": "", "canopy_plugin_version": ""}


def _receipt(box, monkeypatch, directory, extra=""):
    tools = box / "tools"
    monkeypatch.setenv("UV_TOOL_DIR", str(tools))
    (tools / "canopy").mkdir(parents=True)
    (tools / "canopy/uv-receipt.toml").write_text(
        f"[tool]\nrequirements = [{{ name = \"canopy\", directory = '{directory}' }}{extra}]\n")


def test_a_working_cli_from_the_clone_is_upgraded_so_a_failed_build_keeps_it(box, monkeypatch):
    """`uv tool install --reinstall` removes the old tool before it builds the new one."""
    _receipt(box, monkeypatch, box / ".claude/plugins/marketplaces/canopy")
    calls = []
    assert cli_refresh.check(home=box, run=_runner("0.2.685", calls)) == "refreshed"
    assert calls[-1][1:] == ["tool", "upgrade", "--reinstall", "canopy"]


def test_a_cli_from_elsewhere_or_that_does_not_run_is_installed_over(box, monkeypatch):
    _receipt(box, monkeypatch, "/somewhere/else")
    calls = []
    cli_refresh.check(home=box, run=_runner("0.2.685", calls))
    assert calls[-1][1:3] == ["tool", "install"]
    (box / "tools/canopy/uv-receipt.toml").unlink()
    (box / "tools/canopy").rmdir()
    (box / "tools").rmdir()
    _receipt(box, monkeypatch, box / ".claude/plugins/marketplaces/canopy")
    cli_refresh.check(home=box, run=_runner("", calls))
    assert calls[-1][1:3] == ["tool", "install"]


def test_a_cli_a_failed_reinstall_removed_is_put_back_with_its_extras(box, monkeypatch):
    _receipt(box, monkeypatch, "/somewhere/else", ', { name = "openpyxl" }')
    cli = box / ".local/bin/canopy"
    monkeypatch.setattr(cli_refresh, "canopy_cli", lambda home: str(cli) if cli.exists() else None)

    def fails(cmd, **kw):
        if cmd[-1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, "canopy 0.2.685", "")
        cli.unlink(missing_ok=True)
        (box / "tools/canopy/uv-receipt.toml").unlink(missing_ok=True)
        return subprocess.CompletedProcess(cmd, 1, "", "build failed")
    assert cli_refresh.check(home=box, run=fails) == "reinstall failed"
    assert cli_refresh.check(home=box, run=fails) == "reinstall failed"  # still tried again
    calls = []

    def works(cmd, **kw):
        calls.append(cmd)
        cli.write_text("")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert cli_refresh.check(home=box, run=works) == "restored"
    assert calls[-1][1:7] == ["tool", "install", "--reinstall", "--force", "--with", "openpyxl"]
    # Put back, so a person who removes it later is not overruled.
    cli.unlink()
    assert cli_refresh.check(home=box, run=works) == "no canopy CLI"
