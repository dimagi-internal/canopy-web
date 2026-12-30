# Upgrading the runner stack (Claude Code, the ACP adapter, Node, Python)

What a runner turn runs on, where each version is pinned, how to bump it, how the fleet picks it up,
how to check it worked, and how to roll it back. The weekly currency check (Hal's `security-audit`
skill, which runs `canopy`'s and this repo's pin reports) links here and opens the bump PRs below.

## Where the versions are

| Component | Pinned in | Kept current by |
|---|---|---|
| **Claude Code** (`claude`) a turn runs on | not pinned: `runner/packaging/versions.json` `claude_code.min_version` is the oldest a turn accepts (mirrored as `canopy_acp.CLAUDE_MIN_VERSION` and `cloud_runner.CLAUDE_MIN_VERSION`); optional `claude_code.hold` freezes the fleet on one version | every runner start: bootstrap's `ensure_claude_current` (into `~/.local`); on a shared-toolchain box `shared_env.py`, hourly. Both take the newest release that has been **out 48 hours** (`shared_env.choose_claude`), or the hold, and keep the one they have when it fails its **start check** (`shared_env.check_starts`: the version it says, then a session opened through the ACP adapter; no sign-in, no prompt); on a laptop, Claude Code's own updater |
| **ACP adapter** (`@agentclientprotocol/claude-agent-acp`, which pins the Agent SDK and the Claude Code it bundles) | `versions.json` `acp_adapter.version`, mirrored as `canopy_acp.ADAPTER_VERSION` | `canopy_acp.install_adapter` on every runner start replaces any other version under its prefix; the laptop bundle installs the pin |
| **Node, Python** for the laptop bundle | `versions.json` `node`, `python` (with a sha256 per platform) | the next runner release (`runner-release.yml`) |
| Cloud box Node / OS packages | `runner/ec2/runner.cfn.yaml` cloud-init | a new instance (`fleet.sh`) |
| The canopy plugin and CLI | the canopy repo (`VERSION`, its `pyproject.toml`, `package.json`) | bootstrap updates the plugin on every start |

A turn never runs on the adapter's bundled Claude Code when the machine has a newer one:
`canopy_acp.AcpAgent` sets `CLAUDE_CODE_EXECUTABLE` to the machine's `claude` when it meets
`CLAUDE_MIN_VERSION`, and a cloud box's `cloud_runner.py` sets it in the turn env too (its imported
`canopy_acp` can be one start behind, because the bootstrap refreshes that clone after the daemon starts). Below it, the turn falls back to the bundled one, and the runner's **`claude_cli`
health check fails** with the version it found (the runner's page on canopy-web → health). A sensitive-data box
runs `claude -p`, so it runs the machine's own whatever its version. An update that could not be made is amber on
`claude.version` (a runner that keeps its own) or `shared_env` (root's toolchain, which a sensitive-data box always
has), and Refresh tries both again.

## Bumping: one command, one PR

```bash
python3 runner/packaging/bump.py                      # every pin next to its latest release
python3 runner/packaging/bump.py acp_adapter 0.118.1  # writes versions.json AND canopy_acp
python3 runner/packaging/bump.py claude_code 2.1.360  # raise the minimum (only when a feature needs it)
```

Then the usual PR. Tests fail if the mirrored constants and `versions.json` disagree
(`runner/canopy_acp/tests/test_claude_cli.py`, `runner/packaging/build_payload.py`).

- **Claude Code itself needs no PR**: every box takes a release 48 hours after it came out. Raise
  `min_version` when canopy relies on something newer (as artifacts needed 2.1.353), or to take a release
  at once, such as a security fix: the minimum is never waited for.
- **An adapter bump is the risky one**: a new adapter can change the ACP shapes canopy reads
  (permission menus, `AskUserQuestion`, session `_meta`). `npm install` the new version in a scratch
  folder and, before merging, run the contract test against it (`ACP_ADAPTER_PATH=… pytest
  runner/canopy_acp/tests/test_adapter_contract.py`, under a minute): the real adapter and Claude Code
  against a scripted API, so it needs no sign-in and works in an agent's shell. Run it on the old version
  too: what fails only on the new one is the bump's. `test_live_adapter.py` does the same against the
  real model: set `ACP_LIVE=1` where a signed-in `claude` is available.
- Node / Python: edit `versions.json` by hand, copying each sha256 from the upstream checksum file.

## How the fleet picks it up

Merging to `main` is the deploy. Each cloud runner's updater (`runner/ec2/update_runner.sh`) installs
the new code and hands off to a new daemon, whose bootstrap re-runs `ensure_claude_current` and
`install_adapter`. Nobody logs in to a box. A laptop runner picks up an adapter bump with the next runner
release, and keeps `claude` current itself: a laptop below the minimum needs `claude update`.

What canopy works around in Claude Code, and the monthly check that each still applies:
[harness-workarounds.md](../architecture/harness-workarounds.md).

## Verifying it

1. **Health**: on canopy-web, the runner's page shows `claude_cli` **ok** with the version and path, and
   `acp_adapter` **ok** with the adapter's version. Amber names the version it runs beside the one its code pins
   (`canopy_acp.adapter_status`); one that stays amber raises `runner_check` to the runner's administrators.
2. **The artifacts probe.** Claude artifacts are on in every full turn (`CLAUDE_CODE_ARTIFACT=1`, set by
   `canopy_acp.AcpAgent` and `cloud_runner._artifact_env`; there is no switch). Start a turn on the runner
   (`canopy agent dispatch --slug <agent> --runner <box> --managed --no-task`) that asks it to call
   `list_types` from the claude-artifacts tools and make a one-slide Slides deck with `create_from_type`.
   Expect the 10 artifact types (Slides and Design System among them) and a `https://claude.ai/artifact/…`
   link. A 404 from `/api/artifacts/mcp` means the turn ran on a Claude Code that is too old. A caller's
   (confined) turn gets none (`CLAUDE_CODE_DISABLE_ARTIFACT`; `canopy_acp.artifacts_env` says why).
3. A plain turn still finishes (the adapter bump case).

## Rolling back

- **A code or adapter bump**: revert the PR. The next runner start installs the previous adapter.
- **A bad Claude Code release**: set `versions.json` `"claude_code": {"hold": "<last good X.Y.Z>", …}`
  and merge. Every box installs exactly that one on its next start (`ensure_claude_current`,
  `shared_env.py`). Remove the hold when a fixed release is out. Keep `min_version` at or below the hold.
- **A minimum raised too far** (boxes fail `claude_cli` and lose artifacts): lower it with `bump.py`.
