# runner/ — everything that executes agent turns

The runner family: the programs that pair with canopy-web's control plane
(`apps/harness`), claim queued `Turn`s, and execute them. None of this ships in
the web image (see `.dockerignore`); the server never imports it.

How one turn goes from queued to finished: `docs/architecture/turn-lifecycle.md`.

| dir | what it is |
|---|---|
| `canopy_runner/` | The **laptop runner** — the daemon that runs turns in emdash, the Claude desktop app or Claude CLI, installed as a `uv` tool or from the download (never run from a checkout). Developer install/update: `runner/canopy_runner/scripts/install-runner.sh`. |
| `ec2/` | The **cloud runner** — a stdlib-only daemon (`cloud_runner.py`), the root brokers beside it, its CloudFormation templates and agent bootstrap. A box boots from a seed in Secrets Manager, then updates itself from git (`docs/architecture/runner-updates.md`). |
| `canopy_acp/` | Django-free [Agent Client Protocol](https://github.com/agentclientprotocol) client and the turn loop both runners use: the cloud runner's ACP executor (`RUNNER_EXECUTOR=acp`) and the laptop's `claude-cli` runtime. |
| `menubar/` | Native macOS menu-bar control surface for the laptop runner (Swift/AppKit). |
| `device-key/` | `canopy-device-key` — this Mac's Secure Enclave key for Canopy Vault's device proof (Swift CLI; installed to `~/.canopy/bin/`, enrolled by the laptop runner at start). |
| `packaging/` | The downloadable installers of the laptop runner (Mac DMG, Windows setup), built by CI. |

## What deliberately does NOT live here

The shared libraries stay in `packages/`, because the **server imports them
too** — moving them under `runner/` would misstate who owns them:

- `packages/canopy_cron` — cron slot math; the server's schedule preview and its
  schedule clock call the same `next_slots()`/`due_slot()` so they can't drift.
- `packages/canopy_transcript` — Claude Code transcript core (path resolution,
  tailing, ordinals); shared verbatim by both runners and `apps/canopy_sessions`.
