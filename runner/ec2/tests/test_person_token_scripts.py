"""A script that signs in with a person's own canopy-web token never runs in an agent's session.

`~/.claude/canopy/workbench-token` is a person's login. An agent that ran `fleet.sh` with a made-up
name, to test it, listed its owner's fleets as them. So each script that reads the file checks its
arguments, then refuses when the environment says an agent's turn is running it (`_lib.sh`), and
only then reads the token. A person's own shell, or their own Claude session, is never refused.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

import pytest

EC2 = pathlib.Path(__file__).resolve().parent.parent
ROOT = EC2.parent.parent
#: Each script with arguments that pass its own checks.
SCRIPTS = {
    "fleet.sh": ["up", "--name", "made-up", "--workspace", "dimagi"],
    "up.sh": ["--name", "made-up", "--workspace", "dimagi"],
    "wire.sh": ["--runner-id", "11111111-1111-1111-1111-111111111111", "--probe-minutes", "0"],
    "down.sh": ["--name", "made-up"],
}
#: What a runner puts in a turn, and what an agent's repo puts in every session opened in it.
AGENT = [{"CANOPY_TURN_ID": "0b1c2d3e-0000"}, {"CANOPY_AGENT": "hal"}]
#: What a person's own Claude session or shell may hold.
PERSON = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "abc", "CANOPY_AGENT_SLUG": "ace",
          "CANOPY_AGENT_BASES": "/repos", "CANOPY_WEB_PAT": "x", "CANOPY_AGENT": "", "CANOPY_TURN_ID": ""}


def _run(tmp: pathlib.Path, script: str, args: list[str], env: dict, token: bool = True):
    """Run it with stand-ins for every program that could reach the network; returns (result, calls)."""
    bin_, home, calls = tmp / "bin", tmp / "home", tmp / "calls"
    bin_.mkdir()
    for tool in ("curl", "aws"):
        (bin_ / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{calls}"\nexit 1\n')
        (bin_ / tool).chmod(0o755)
    (home / ".claude" / "canopy").mkdir(parents=True)
    if token:
        (home / ".claude" / "canopy" / "workbench-token").write_text("t0ken\n")
    res = subprocess.run(["bash", str(EC2 / script), *args], capture_output=True, text=True, timeout=60,
                         env={"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(home), **env})
    return res, calls.read_text() if calls.exists() else ""


@pytest.mark.parametrize("env", AGENT, ids=lambda e: next(iter(e)))
@pytest.mark.parametrize("script", SCRIPTS)
def test_an_agents_session_is_refused_before_any_call(tmp_path, script, env):
    # No token file: the refusal comes before the script looks for it.
    res, calls = _run(tmp_path, script, SCRIPTS[script], env, token=False)
    assert res.returncode != 0 and calls == ""
    assert "agent's session" in res.stderr and "own terminal" in res.stderr and script in res.stderr
    assert next(iter(env)) in res.stderr  # a person can see why


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_person_is_never_refused(tmp_path, script):
    res, calls = _run(tmp_path, script, SCRIPTS[script], PERSON)
    assert "agent's session" not in res.stderr
    assert "curl " in calls  # it went on to sign in


@pytest.mark.parametrize("script", SCRIPTS)
def test_help_still_answers_an_agent(tmp_path, script):
    res, _ = _run(tmp_path, script, [*(["up"] if script == "fleet.sh" else []), "--help"], AGENT[1])
    assert res.returncode == 0 and "--name" in res.stdout


@pytest.mark.parametrize("script,args,said", [
    ("fleet.sh", ["up", "--name", "x", "--runners", "dimagi"], "--runners"),
    ("fleet.sh", ["up", "--name", "x", "--workspace", "dimagi", "--runners", "tree:canopy"], "--runners"),
    ("fleet.sh", ["up", "--name", "x", "--runners", "tree:a,tree:a"], "--runners"),
    ("fleet.sh", ["up", "--name", "x", "--max", "many"], "--max"),
    ("fleet.sh", ["up", "--name", "x", "--warm", "some"], "--warm"),
    ("fleet.sh", ["up", "--name", "x", "--approve-minutes", "soon"], "--approve-minutes"),
    ("up.sh", ["--name", "x", "--runners", "dimagi"], "--runners"),
    ("up.sh", ["--name", "x", "--approve-minutes", "soon"], "--approve-minutes"),
    ("up.sh", ["--name", "x", "--volume-size", "big"], "--volume-size"),
    ("wire.sh", ["--name", "x", "--probe-minutes", "soon"], "--probe-minutes"),
    ("wire.sh", ["--runner-id", "../x"], "--runner-id"),
    ("down.sh", ["--name", "x", "--runner-id", "../x"], "--runner-id"),
])
def test_a_wrong_argument_is_said_before_signing_in(tmp_path, script, args, said):
    res, calls = _run(tmp_path, script, args, PERSON)
    assert res.returncode != 0 and calls == ""
    assert said in res.stderr


def test_a_turn_carries_what_the_scripts_look_for(cloud_runner):
    """The runner's side of it: every turn is given CANOPY_TURN_ID."""
    turn = "0b1c2d3e-0000-0000-0000-000000000000"
    assert cloud_runner._lineage_env({"id": turn})["CANOPY_TURN_ID"] == turn


# ── nothing else reads the file unguarded ───────────────────────────────────────
READS = re.compile(r"workbench-token")
#: Files that name the token file and never read it.
ONLY_NAMES_IT = {"scripts/script_provenance.py"}
GUARDS = re.compile(r"^\s*(refuse_in_agent_session \S+|script_provenance\.refuse_in_agent_session\(.*|"
                    r"_refuse_in_agent_session\(.*)$", re.M)


def _readers() -> list[str]:
    files = [p for top in ("runner", "scripts") for ext in ("*.sh", "*.py", "*.ps1") for p in (ROOT / top).rglob(ext)]
    return sorted(str(p.relative_to(ROOT)) for p in files
                  if not {"tests", "node_modules", ".venv"} & set(p.relative_to(ROOT).parts)
                  and READS.search(p.read_text(encoding="utf-8", errors="replace")))


def test_every_script_that_reads_a_persons_token_refuses_an_agent():
    readers = _readers()
    assert {f"runner/ec2/{s}" for s in SCRIPTS} <= set(readers)
    unguarded = [f for f in readers if f not in ONLY_NAMES_IT and not GUARDS.search((ROOT / f).read_text())]
    assert not unguarded, (
        f"{unguarded} read a person's own canopy-web token and would do it in an agent's session. Call "
        "refuse_in_agent_session (runner/ec2/_lib.sh, or scripts/script_provenance.py) before reading it.")


def test_the_python_and_shell_guards_look_for_the_same_things():
    sys.path.insert(0, str(ROOT / "scripts"))
    import script_provenance

    shell = re.search(r"^AGENT_SESSION_VARS=\(([^)]*)\)", (EC2 / "_lib.sh").read_text(), re.M)
    pair = re.search(r"^AGENT_SESSION_VARS = \(([^)]*)\)",
                     (ROOT / "runner/canopy_runner/canopy_runner/pair.py").read_text(), re.M)
    assert shell and pair
    assert tuple(shell[1].split()) == script_provenance.AGENT_SESSION_VARS
    assert tuple(re.findall(r'"(\w+)"', pair[1])) == script_provenance.AGENT_SESSION_VARS


@pytest.mark.parametrize("script,args", [("e2e_embed_widget.py", ["--base", "http://127.0.0.1:9"]),
                                         ("probe_live_multiplayer.py", [])])
def test_the_live_checks_refuse_an_agent_too(tmp_path, script, args):
    (tmp_path / ".claude" / "canopy").mkdir(parents=True)
    (tmp_path / ".claude" / "canopy" / "workbench-token").write_text("t0ken\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CANOPY_")}
    # Port 9 answers nobody: whatever got past the refusal fails there.
    res = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], capture_output=True, text=True, timeout=60,
                         env={**env, "HOME": str(tmp_path), "CANOPY_AGENT": "hal",
                              "CANOPY_BASE": "http://127.0.0.1:9", "PYTHONPATH": ""})
    assert res.returncode != 0 and "agent's session" in res.stderr
