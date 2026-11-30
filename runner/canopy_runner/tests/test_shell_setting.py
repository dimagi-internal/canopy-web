"""On a Mac, Claude Code's Bash tool runs under bash, not zsh (hook_install.apply_shell).

zsh aborts a whole command on an unmatched glob; Claude Code honours CLAUDE_CODE_SHELL
from `~/.claude/settings.json` `env`. /bin/bash (3.2) is never chosen."""
import json
import stat

import pytest

from canopy_runner import hook_install


@pytest.fixture
def brew_bash(tmp_path):
    path = tmp_path / "opt-homebrew-bash"
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_a_mac_gets_the_first_modern_bash(brew_bash, tmp_path):
    settings = {}
    missing = str(tmp_path / "nope")
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=(missing, brew_bash)) is True
    assert settings["env"] == {"CLAUDE_CODE_SHELL": brew_bash}


def test_homebrew_comes_before_usr_local_and_bin_bash_is_never_a_candidate():
    assert hook_install.MODERN_BASH == ("/opt/homebrew/bin/bash", "/usr/local/bin/bash")
    assert "/bin/bash" not in hook_install.MODERN_BASH


def test_only_on_macos(brew_bash):
    settings = {}
    assert hook_install.apply_shell(settings, platform="linux", environ={},
                                    candidates=(brew_bash,)) is False
    assert settings == {}
    assert hook_install.shell_health_check(__file__, platform="linux") is None


def test_a_shell_the_person_chose_is_never_overwritten(brew_bash):
    settings = {"env": {"CLAUDE_CODE_SHELL": "/usr/local/bin/fish", "FOO": "1"}}
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=(brew_bash,)) is False
    assert settings["env"] == {"CLAUDE_CODE_SHELL": "/usr/local/bin/fish", "FOO": "1"}


def test_a_shell_in_the_process_env_counts_as_chosen(brew_bash):
    settings = {}
    assert hook_install.apply_shell(settings, platform="darwin",
                                    environ={"CLAUDE_CODE_SHELL": "/bin/zsh"},
                                    candidates=(brew_bash,)) is False
    assert settings == {}


def test_idempotent_and_other_env_kept(brew_bash):
    settings = {"env": {"FOO": "1"}}
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=(brew_bash,)) is True
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=(brew_bash,)) is False
    assert settings["env"] == {"FOO": "1", "CLAUDE_CODE_SHELL": brew_bash}


def test_no_modern_bash_leaves_settings_alone_and_warns(tmp_path):
    settings = {}
    missing = (str(tmp_path / "a"), str(tmp_path / "b"))
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=missing) is False
    assert settings == {}  # no empty `env` left behind
    p = tmp_path / "settings.json"
    p.write_text("{}")
    check = hook_install.shell_health_check(p, platform="darwin", environ={}, candidates=missing)
    assert check["name"] == "claude.shell" and check["status"] == "warn"
    assert "zsh" in check["detail"] and "brew install bash" in check["detail"]


def test_a_non_object_env_is_left_alone(brew_bash):
    settings = {"env": ["odd"]}
    assert hook_install.apply_shell(settings, platform="darwin", environ={},
                                    candidates=(brew_bash,)) is False
    assert settings == {"env": ["odd"]}


def test_install_writes_the_shell_beside_the_hooks(brew_bash, tmp_path, monkeypatch):
    monkeypatch.setattr(hook_install.sys, "platform", "darwin")
    monkeypatch.setattr(hook_install, "MODERN_BASH", (brew_bash,))
    monkeypatch.delenv("CLAUDE_CODE_SHELL", raising=False)
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))
    assert hook_install.install(p, port=8787, nonce="a") is True
    data = json.loads(p.read_text())
    assert data["env"]["CLAUDE_CODE_SHELL"] == brew_bash
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    assert hook_install.is_current(p, port=8787, nonce="a")
    check = hook_install.shell_health_check(p, platform="darwin", environ={})
    assert check["status"] == "ok" and brew_bash in check["detail"]
