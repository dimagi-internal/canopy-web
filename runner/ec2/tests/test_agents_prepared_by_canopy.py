"""The box prepares each agent with canopy's `canopy agent prepare --runner` — the one
implementation shared with laptops (canopy docs/architecture/agent-setup-lifecycle.md) — and
bootstrap_agents.sh keeps only the BOX's own steps.

Pinned:
- step 3 calls `canopy agent prepare --runner --slug <s>` per roster agent (with
  --credentials-only on the credentials-only pass), and an agent is READY when its clone is
  on the box — where a warning never made an agent unready;
- the CLI is brought current BEFORE agents are prepared (it is what prepares them);
- the runner's lazy path for a never-seen agent prepares THAT agent only;
- no per-agent preparation is left in the bash.
"""
from __future__ import annotations

import pathlib
import subprocess

import pytest

from _bash import BASH, _fn

HERE = pathlib.Path(__file__).resolve().parent.parent


@pytest.mark.skipif(BASH is None, reason="needs bash 4+")
@pytest.mark.parametrize("credentials_only", [0, 1])
def test_step3_prepares_each_agent_with_canopy(tmp_path, credentials_only):
    stub, log, root = tmp_path / "bin", tmp_path / "calls", tmp_path / "agents"
    stub.mkdir()
    (root / "ace" / ".git").mkdir(parents=True)          # ace is on the box, hal is not
    (stub / "canopy").write_text(f'#!/usr/bin/env bash\necho "$AGENT_ROOT $*" >> {log}\nexit 1\n')
    (stub / "canopy").chmod(0o755)
    script = f"""
set -uo pipefail
export PATH="{stub}:/usr/bin:/bin"
AGENT_ROOT={root}; AGENT_SLUGS=ace,hal; CREDENTIALS_ONLY={credentials_only}
READY_AGENTS=(); FAILED_AGENTS=(); WAITING_AGENTS=()
ok() {{ :; }}; warn() {{ :; }}; log() {{ :; }}; fail() {{ :; }}
ensure_plugin_runtime() {{ :; }}
{_fn("step3_agents")}
step3_agents
echo "READY=${{READY_AGENTS[*]}} FAILED=${{FAILED_AGENTS[*]:-}}"
"""
    out = subprocess.run([BASH, "-c", script], check=True, capture_output=True, text=True,
                         timeout=60).stdout
    extra = " --credentials-only" if credentials_only else ""
    assert log.read_text().splitlines() == [
        f"{root} agent prepare --runner --slug ace{extra}",
        f"{root} agent prepare --runner --slug hal{extra}"]
    assert ("READY=ace hal FAILED=" if credentials_only else "READY=ace FAILED=hal") in out


NO_LOGIN = "fatal: could not read Username for 'https://github.com': terminal prompts disabled"
NO_NETWORK = "fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com"


@pytest.mark.skipif(BASH is None, reason="needs bash 4+")
@pytest.mark.parametrize("why,code", [(NO_LOGIN, 0), (NO_NETWORK, 1)])
def test_a_box_whose_only_agent_is_private_is_set_up(tmp_path, why, code):
    """The box-wide pass is never given an agent's GitHub token, so its first turn clones a private
    one. That is not a failed setup; an agent that cannot be cloned for any other reason is."""
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "canopy").write_text(f'#!/usr/bin/env bash\necho "  repo: clone failed: {why}"\nexit 1\n')
    (stub / "canopy").chmod(0o755)
    script = f"""
set -uo pipefail
export PATH="{stub}:/usr/bin:/bin"
AGENT_ROOT={tmp_path / "agents"}; AGENT_SLUGS=solo; CREDENTIALS_ONLY=0
READY_AGENTS=(); FAILED_AGENTS=(); WAITING_AGENTS=()
ok() {{ :; }}; warn() {{ :; }}; log() {{ :; }}; fail() {{ :; }}
ensure_plugin_runtime() {{ :; }}
{_fn("hold_claims")}
{_fn("release_claims")}
{_fn("step3_agents")}
{_fn("step5_summary")}
step3_agents
step5_summary
"""
    assert subprocess.run([BASH, "-c", script], timeout=60).returncode == code


@pytest.mark.skipif(BASH is None, reason="needs bash 4+")
@pytest.mark.parametrize("credentials_only,order", [
    (0, ["step1_tooling", "step2_gog_config", "step4_claude_plugins", "step3_agents",
         "step4b_prune_caches", "step5_summary"]),
    (1, ["step2_gog_config", "reinstall_cli_from_marketplace_clone", "step3_agents"]),
])
def test_the_cli_is_current_before_it_prepares_anything(tmp_path, credentials_only, order):
    stubs = "\n".join(f'{f}() {{ echo {f}; }}' for f in (
        "step1_tooling", "step2_gog_config", "step3_agents",
        "step4_claude_plugins", "step4b_prune_caches", "step5_summary",
        "reinstall_cli_from_marketplace_clone"))
    script = f"""
CREDENTIALS_ONLY={credentials_only}
log() {{ :; }}
{stubs}
{_fn("main")}
main
"""
    out = subprocess.run([BASH, "-c", script], check=True, capture_output=True, text=True,
                         timeout=60).stdout.split()
    assert out == order


def test_no_per_agent_preparation_is_left_in_the_bash():
    text = (HERE / "bootstrap_agents.sh").read_text()
    for gone in ("bootstrap_one_agent", "ensure_client_creds", "refresh_gmail_token",
                 "inject_agent_env", "gog auth tokens import", "PREPARE_ENGINE"):
        assert gone not in text, gone
    assert "canopy agent prepare --runner" in text


def test_a_never_seen_agent_is_prepared_alone(cloud_runner, monkeypatch):
    mod = cloud_runner
    runs, fleet = [], []
    monkeypatch.setattr(mod, "_run_teed", lambda cmd, env, timeout, **kw: (runs.append(cmd) or (0, [])))
    monkeypatch.setattr(mod, "bootstrap_agent_fleet", lambda: fleet.append(1))
    mod.prepare_agent("scout")
    assert fleet == [] and runs[0][1:] == ["agent", "prepare", "--runner", "--slug", "scout"]
    # ...and it IS what `_ensure_agent_clone` runs (the test loader swaps in a no-op).
    assert "_LAZY_BOOTSTRAPPER = prepare_agent" in (HERE / "cloud_runner.py").read_text()


def test_the_fleet_bootstrap_reads_as_the_box_not_with_runner_envs_pat(cloud_runner, monkeypatch,
                                                                       tmp_path):
    """The bootstrap must not inherit runner.env's PAT: if it is revoked the roster
    read comes back empty and only the AGENT_SLUGS fallback is prepared, never a new
    agent. It gets the box's own token, as prepare_agent does."""
    mod = cloud_runner
    src = tmp_path / "src"
    (src / "runner" / "ec2").mkdir(parents=True)
    (src / "runner" / "ec2" / "bootstrap_agents.sh").write_text("exit 0\n")
    monkeypatch.setattr(mod, "RUNNER_SRC_DIR", str(src))
    monkeypatch.setattr(mod, "sync_runner_src", lambda: True)
    monkeypatch.setattr(mod, "ensure_updater_clone", lambda: True)
    monkeypatch.setenv("CANOPY_TOKEN", "revoked_pat")
    monkeypatch.setattr(mod, "_bearer", lambda **kw: "crt_box")
    seen = {}
    monkeypatch.setattr(mod, "_run_teed",
                        lambda cmd, env, timeout, **kw: (seen.update(env=env) or (0, [])))
    mod._run_bootstrap()
    assert seen["env"]["CANOPY_TOKEN"] == "crt_box"


def test_the_box_shares_its_runner_token_with_the_updater(cloud_runner, monkeypatch, tmp_path):
    import json
    import stat

    target = tmp_path / "runner-token.json"
    monkeypatch.setattr(cloud_runner, "RUNNER_TOKEN_FILE", target)
    cloud_runner._share_runner_token("crt_x", 4102444800.0)
    assert json.loads(target.read_text()) == {"access_token": "crt_x", "expires_at": 4102444800.0}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
