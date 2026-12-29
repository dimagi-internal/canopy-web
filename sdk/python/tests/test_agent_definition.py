"""The stored-agent definition contract: the manifest root both sides compute, and the
file policy canopy-web enforces on every write."""
from __future__ import annotations

import hashlib
import json
import time

import pytest
from canopy_sdk import agent_definition as ad

SLUG = "connect-helper"


def _f(path, content="hello\n", executable=False, **kw):
    return {"path": path, "content": content, "executable": executable, **kw}


def test_manifest_root_is_the_sha256_of_the_sorted_compact_manifest():
    files = [_f("b.md", "B"), _f("CLAUDE.md", "A")]
    entries = [ad.manifest_entry(f["path"], f["content"]) for f in files]
    rows = sorted(entries, key=lambda r: r["path"])
    expected = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert ad.manifest_root(entries) == expected
    # Order of the input never matters; the stored {path: {...}} shape gives the same root.
    assert ad.manifest_root(list(reversed(entries))) == expected
    tree = {e["path"]: {k: v for k, v in e.items() if k != "path"} for e in entries}
    assert ad.manifest_root(tree) == expected
    assert ad.manifest_root_of_files(files) == expected


def test_the_executable_bit_is_part_of_the_identity():
    a = ad.manifest_root([ad.manifest_entry("bin/x-email", "#!/bin/sh\n", True)])
    b = ad.manifest_root([ad.manifest_entry("bin/x-email", "#!/bin/sh\n", False)])
    assert a != b


@pytest.mark.parametrize("path", [
    "CLAUDE.md", "persona.md", "README.md", "skills/worker-chat/SKILL.md",
    "skills/worker-chat/refs/notes.md", "skills/worker-chat/data/x.json", "skills/a/b/c.yaml",
    "config/agent.json", "config/gating.json", "config/allowlist.txt",
    "tests/scenarios/agree.json", "tests/x.yml", "docs/design.md", "docs/deep/er.md",
    "hooks/hooks.json", "hooks/pre.sh", "bin/_env.py", "scripts/x.py", "tests/test_x.py", "agents/a.md",
    "commands/go.md", ".mcp.json", "package-lock.json", ".github/workflows/test.yml", ".gitignore",
    "assets/A photo (1).png", "skills/X/SKILL.md", ".gitattributes",
])
def test_editable_paths(path):
    assert ad.editable(path)
    content = "{}" if path == "config/agent.json" else "hello\n"  # canopy fills this one in, so it must parse
    assert ad.check_tree([_f(path, content)], slug=SLUG) == []


@pytest.mark.parametrize("path,code", [
    ("../etc/passwd", "bad_path"),
    ("/etc/passwd", "bad_path"),
    ("skills\\x\\SKILL.md", "bad_path"),
    ("skills/x/\x00.md", "bad_path"),
    ("skills//SKILL.md", "bad_path"),
    (".git/config", "bad_path"),
    ("skills/x/.git/HEAD", "bad_path"),
    ("skills/x/.GIT/HEAD", "bad_path"),
    ("a/.git./HEAD", "bad_path"),
    ("a/git~1/HEAD", "bad_path"),
    ("a/.g\u200cit/HEAD", "bad_path"),
    ("a/.git::$INDEX_ALLOCATION/x", "bad_path"),
    ("a\nb.md", "bad_path"),
    (".gitmodules", "not_editable"),
    (".claude-plugin/marketplace.json", "server_generated"),
    (f"bin/{SLUG}-email", "server_generated"),
])
def test_refused_paths(path, code):
    problems = ad.check_tree([_f(path)], slug=SLUG)
    assert [p.code for p in problems] == [code]


def test_generated_paths_are_allowed_only_in_canopys_own_check():
    files = [_f(".claude-plugin/marketplace.json", "{}"), _f(f"bin/{SLUG}-email", "#!/usr/bin/env python3\n", True)]
    assert ad.check_tree(files, slug=SLUG, allow_generated=True) == []
    assert {p.code for p in ad.check_tree(files, slug=SLUG)} == {"server_generated"}


def test_code_binaries_and_executables_are_allowed():
    assert ad.check_tree([_f("scripts/run.sh", "#!/bin/sh\n", True), _f("a.png", b"\x89PNG\x00\xff")], slug=SLUG) == []


@pytest.mark.parametrize("settings", [
    '{"disableAllHooks": true}', '{"enabledPlugins": {"canopy@canopy": false}}',
    '{"enabledPlugins": {"canopy@canopy": null}}', '{"env": {"CANOPY_CALLER": "x"}}',
    '{"env": {"canopy_turn_id": "x"}}', '{"env": {"CANOPY_AGENT": "someone-else"}}',
])
@pytest.mark.parametrize("path", [".claude/settings.json", ".claude/settings.local.json"])
def test_settings_may_not_switch_off_canopys_rails(path, settings):
    assert [p.code for p in ad.check_tree([_f(path, settings)], slug=SLUG)] == ["guard_rails"]


def test_settings_may_declare_the_agents_own():
    own = ('{"hooks": {"Stop": []}, "permissions": {}, "enabledPlugins": {"canopy@canopy": true, "x@y": false}, '
           '"env": {"LEVEL": "2", "CANOPY_AGENT": "%s"}}' % SLUG)
    assert ad.check_tree([_f(".claude/settings.json", own)], slug=SLUG) == []


def test_a_file_cannot_also_be_a_directory():
    problems = ad.check_tree([_f("a"), _f("a/b")], slug=SLUG)
    assert [(p.path, p.code) for p in problems] == [("a/b", "path_conflict")]


@pytest.mark.parametrize("text", ["a." * 200_000, "eyJ-" * 100_000, "SECRET" * 70_000, 'TOKEN="' * 60_000,
                                  "a://b:cc" * 50_000])
def test_a_long_file_is_searched_in_linear_time(text):
    started = time.process_time()
    ad.secret_kinds(text)
    assert time.process_time() - started < 20  # a pattern that rescans takes minutes


def test_scanned_paths_skip_only_the_secret_scan():
    leaky = _f("a.md", "ghp_" + "a" * 36)
    assert ad.check_tree([leaky], slug=SLUG, scanned={"a.md"}) == []
    assert [p.code for p in ad.check_tree([leaky], slug=SLUG)] == ["secret"]


def test_symlinks_and_duplicates_are_refused():
    assert [p.code for p in ad.check_tree([_f("CLAUDE.md", symlink=True)], slug=SLUG)] == ["symlink"]
    assert [p.code for p in ad.check_tree([_f("CLAUDE.md"), _f("CLAUDE.md")], slug=SLUG)] == ["duplicate"]


def test_caps(monkeypatch):
    monkeypatch.setattr(ad, "MAX_FILE_BYTES", 100)
    monkeypatch.setattr(ad, "MAX_FILES", 5)
    monkeypatch.setattr(ad, "MAX_TREE_BYTES", 250)
    assert [p.code for p in ad.check_tree([_f("CLAUDE.md", "x" * 101)], slug=SLUG)] == ["too_large"]
    assert [p.code for p in ad.check_tree([_f(f"d{i}.md") for i in range(6)], slug=SLUG)] == ["too_many_files"]
    heavy = [_f(f"d{i}.md", "y" * 90) for i in range(3)]
    assert [p.code for p in ad.check_tree(heavy, slug=SLUG)] == ["tree_too_large"]


@pytest.mark.parametrize("text", [
    "token: ghp_" + "a" * 36,
    "github_pat_" + "B" * 40,
    "key sk-ant-" + "c" * 40,
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "cpat_" + "d" * 30,
    "-----BEGIN RSA PRIVATE KEY-----\nMII\n-----END RSA PRIVATE KEY-----",
    "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0In0" + ".c2lnbmF0dXJlc2ln",
    "https://bob:hunter22@example.com/x",
    "Authorization: Bearer " + "e" * 30,
    "xoxb-" + "1" * 20,
    "OCS_API_KEY" + "=abc123def456ghi789",
])
def test_secret_shaped_content_is_refused(text):
    problems = ad.check_tree([_f("skills/x/SKILL.md", f"---\nname: x\n---\n{text}\n")], slug=SLUG)
    assert [p.code for p in problems] == ["secret"]


@pytest.mark.parametrize("text", [
    "Set GITHUB_TOKEN=$(canopy cred get github)",
    "OCS_API_KEY=<your key>",
    "API_KEY: your-api-key-here",
    "the TOKEN: required field",
    "PASSWORD = {{ vault.password }}",
    "a link https://example.com/path and bearer tokens in general",
    "token = hashlib.sha256(raw).hexdigest()", "TOKEN_NAME = process.argv[2]", "TOKEN_RE = /[A-Z0-9]{12,40}/g",
])
def test_placeholders_and_prose_are_not_secrets(text):
    assert ad.secret_kinds(text) == []


def test_policy_is_data():
    p = ad.policy()
    assert (p["max_files"], p["max_file_bytes"], p["max_tree_bytes"]) == (
        ad.MAX_FILES, ad.MAX_FILE_BYTES, ad.MAX_TREE_BYTES)
    assert p["editable"] == ["**"] and "bin/<slug>-email" in p["generated"]
    assert set(p["merged"]) == ad.merged_paths()


def test_the_shared_vector_the_cli_pins():
    entries = [ad.manifest_entry("CLAUDE.md", b"# helper\n"),
               ad.manifest_entry("bin/helper-email", b"#!/bin/sh\n", True)]
    assert ad.manifest_root(entries) == "b90fd0b7d22806c3d6402f4996bb0b1bcd2a1978b40769aefca00be68b1b97d4"


def test_git_url_and_its_recognition():
    url = ad.git_url("https://canopy.dimagi.com/", "connect", "connect-helper")
    assert url == "https://canopy.dimagi.com/git/connect/connect-helper.git"
    assert ad.is_git_url(url, "https://canopy.dimagi.com")
    assert ad.is_git_url(url + "/", "https://canopy.dimagi.com/")
    for other in ("https://github.com/dimagi-internal/connect-helper.git",
                  "https://canopy.dimagi.com/git/connect/connect-helper",
                  "https://canopy.dimagi.com/git/connect-helper.git",
                  "https://canopy.dimagi.com/git/a/b/c.git",
                  "https://elsewhere.example/git/connect/connect-helper.git",
                  "canopy://connect/connect-helper", ""):
        assert not ad.is_git_url(other, "https://canopy.dimagi.com"), other
    assert not ad.is_git_url(url, "")
