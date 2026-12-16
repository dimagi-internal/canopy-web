# Connections reach agents as MCP servers, from one model (design)

Status: accepted, December 2026 (the direction is in § Decisions; § Open checks lists what a live run must confirm).
Builds on: [`vault-connections.md`](../architecture/vault-connections.md) (connections, lending, staging on a box),
[`browser-held-sign-in.md`](browser-held-sign-in.md) (the same split for screens: where a token comes from vs. what
a call may do).

## Why

- **Google is moving agents onto MCP.** Since 24 November 2026 Google runs hosted MCP servers for Gmail, Drive,
  Docs, Sheets, Slides and Calendar (`https://<product>mcp.googleapis.com/mcp/v1`). Its AI-tools terms say an AI agent
  "must use Workspace MCP servers or the Workspace CLI", enforced from 1 February 2027: an external agent calling the
  REST APIs directly (what `gog` does) is held to the free quota tier. An internal-only exemption exists, but only for a
  project a super admin enrols, with an internal OAuth audience.
- **Connections already carry the right credential.** An agent's own Google connection, or one a person lent it, is
  staged on the box for each turn (`~/.canopy/connections/<slug>/google.json`). Today a turn reads that file and drives
  `gog` or a CLI by hand. Nothing tells the harness there are MCP servers it could use with it.
- **More connections are coming.** Descript is already "a connection for its MCP server". Salesforce and others will
  follow. Each one should be a declaration plus a catalog, not new plumbing on the box.

## The pattern: one model, two ways a call can run

```
                    canopy-web: the one model
   provider declarations + MCP catalogs   connections + lends (+ what each lend may do)
                              \               /
                     mcp_manifest.for_turn(agent, turn)      <- the ONE generator
                              /               \
   (A) direct: the turn's harness            (B) relayed: canopy-web calls the server
       talks to the provider's MCP server        for a screen, or later for an agent
       (rendered by the canopy CLI on the box)   (call_service; not built for agents now)
```

- **The model lives in canopy-web**: which MCP servers a provider has, what each tool is (from the provider's own
  tool list), which connection an agent may use, and what each lend allows.
- **A turn gets a manifest generated from it**, never hand-written config. The box renders the manifest into its
  harness's own format: Claude Code's `--mcp-config` and `--disallowedTools` today, another harness's list later.
- **Direct is the default for agents.** The harness talks to the provider's server itself, so every improvement in how
  Claude Code (or another harness) loads, ranks, permissions, retries or confirms MCP tools reaches our agents without
  canopy-web following the protocol. A relay would have to carry every new protocol feature (elicitation, progress,
  resources, whatever comes next) or quietly lose it.
- **Relayed stays for screens** (they can never hold a token: `call_service`, `access_sources`), and is the option for
  an agent only when a hard, per-tool, provider-independent limit or a per-call audit is needed. A relayed server
  would be one more manifest entry kind (`via: canopy_web`) generated from the same model. Not built now.

## The model

### MCP servers a provider declares (`Provider.mcp_servers`)

A provider lists its servers in a **catalog**: a JSON snapshot committed beside the provider,
`apps/connections/mcp_catalogs/<provider>.json`, written from the servers themselves:

- `manage.py mcp_catalog <provider> --write` asks each server for `tools/list` and its
  `/.well-known/oauth-protected-resource` (Google answers both with no sign-in) and writes, per server: `key`
  (`gmail`, `drive`, …), `url`, `self_url` (Google's `/mcp/v1self`, the variant without tools that always need a
  person's confirmation), `scopes_supported`, and each tool's `name`, `title` and Google's own `readOnlyHint` /
  `destructiveHint`.
- `manage.py mcp_catalog <provider> --check` reports any difference between the snapshot and the live servers (a tool
  added, removed or re-annotated). That is how the snapshot stays true; nobody edits it by hand.
- A provider adds a small **overlay** in code for what annotations cannot say: `reaches_people`, the tools that send
  something to another person (Google: `send_message`, `reply`, `forward`, `share_file`, `request_access`).
- A provider whose server lists tools only after sign-in (Descript) declares the server with no tools. Such a server
  is offered whole or not at all.

### What a tool is (its class)

Every catalog tool has exactly one class, derived, never typed:

| class | rule | Google examples |
|---|---|---|
| `read` | `readOnlyHint` and not in `reaches_people` | `search_threads`, `read_file_content`, `read_doc`, `get_values` |
| `change` | not read-only, not destructive, not reaching | `create_draft`, `create_file`, `update_doc`, `create_event` |
| `delete` | `destructiveHint` and not reaching | `trash_file`, `update_file`, `delete_event`, `trash_thread` |
| `reach` | in `reaches_people` | `send_message`, `reply`, `forward`, `share_file` |

### What a lend allows (`ConnectionGrant.tool_classes`)

- Each lend carries the classes its agent may use, a subset of `read`, `change`, `delete`, `reach`.
- **A new lend allows `read` only.** The lender widens it on the connection page. Existing lends keep everything (the
  migration sets all four), so nothing an agent does today changes.
- An agent's **own** connection allows every class.
- A person's one-hour lend for a turn they started (`temporary`) is offered **no** MCP server yet: the box stages it in
  the same per-agent file as the agent's connection, so another turn of the agent could pair its token with this
  turn's classes. It keeps its token path. (Later: per-turn bearer files.)
- Changing it needs whoever may see the connection AND administers the borrowing agent; anyone else gets the same 404
  as "not lent to it", so a hidden team agent is never confirmed. It takes no passkey, because it is a guardrail, not
  the wall (§ What holds). Recorded `grant_tools_changed` like a grant: in the borrower's workspace too, and naming a
  team's agent only inside the team.

### Which servers a turn gets

For each provider the turn's agent can use (the same rule as staging: `services.providers_for_agent`, then the one
connection `connection_for_agent` picks; none while the turn has a temporary lend for the provider):

- a server is offered when the connection's **granted scopes** include at least one of the server's
  `scopes_supported` (a Drive-only connection offers Drive, Docs, Sheets and Slides read; never Gmail);
- and, for Google, only when the connection's OAuth client is marked for agents (§ Google's agent client);
- its tools split into **allowed** (class in the lend's classes) and **denied** (the rest);
- the URL is the server's `self_url` when it has one: a runner turn has nobody to answer Google's confirmation prompts.

### The manifest (`GET /api/harness/runners/{rid}/turns/{tid}/connections/mcp`)

```json
{"servers": [
  {"name": "google-drive", "provider": "google", "server": "drive",
   "url": "https://drivemcp.googleapis.com/mcp/v1self",
   "allowed_tools": ["search_files", "read_file_content", "..."],
   "denied_tools": ["share_file", "trash_file", "..."],
   "tool_classes": ["read"], "account_label": "eva@dimagi-ai.com"}
]}
```

Same gate as the listing route (`runner`, `runner-holds-agent`); no token, no envelope. One generator,
`apps/connections/mcp_manifest.py::for_turn`, writes it; nothing else decides what a turn's servers are.

## On the box (canopy CLI + cloud runner)

1. The runner stages connection tokens as now.
2. It then runs `canopy cred mcp-config --runner --agent <slug> --runner-id R --turn T --out <file>`: the CLI reads
   the manifest, keeps only servers whose provider token was staged for the manifest's `account_label` (never a
   temporary token: the runner marks those), and writes Claude Code's config. Each server is `{"type": "http", "url":
   …, "headersHelper": "canopy cred connection-token <provider> --agent <slug> --mcp-headers --expect-account
   <label>"}`. **It fails closed:** it lists each server's tools live (`tools/list` needs no credential) and refuses
   every one not in `allowed_tools`, so a tool Google adds after the catalog snapshot is refused; a server it cannot
   list, or whose names are not plain tool names, is left out. It prints `{"config": <file>, "disallowed": […]}`.
3. The runner adds `--mcp-config <file>` (merged with the plugin's servers, so no `--strict-mcp-config`) and
   `--disallowedTools …` to the turn's `claude` command. No manifest, no servers, nothing added: a CLI or canopy-web
   without this is a turn exactly as today.
4. `--mcp-headers` reads the staged file (no network) and prints `{"Authorization": "Bearer <token>"}`, only while the
   file is still `--expect-account`'s and not a temporary token (another turn of the agent may have restaged it). It
   is the one command, beside `cred env --print-json`, that prints a secret, and only to the harness that runs it: it
   refuses a terminal on stdout.

Server names are `<provider>-<server>` (`google-drive`), so the agent's tools are `mcp__google-drive__read_file_content`.
Renderers for other harnesses are other functions over the same manifest (`orchestrator/connections/mcp_config.py`).

## What holds, and what is a guardrail

- **The wall is the token's scopes.** Google enforces them whatever the agent does. To keep an agent to reading Drive,
  lend it a connection that holds only read scopes: in practice an agent's own connection made with only those
  boxes ticked, since one owner may hold one connection per account and app.
- **The allowed tools are a guardrail.** `--disallowedTools` holds under `--dangerously-skip-permissions`, but the
  staged token file is readable by the turn (as it is today for `gog`), so a turn with a shell could call Google
  directly. A per-lend narrower token (refreshing with a subset of scopes) would make the lend's classes a wall; see §
  Later.
- **Audit** is Google's: the Workspace admin audit log records agent actions on these servers. canopy-web records
  which servers and classes each turn was given (`connections.mcp_manifest`, one line per turn).

## Google's agent client

Google's MCP servers only accept tokens minted by an OAuth client with **"Use this client for an AI-powered agent"**
ticked, and each `<product>mcp.googleapis.com` service must be enabled in that client's Cloud project. A token minted
before the tick still comes from the same client id, so ticking it on the existing client is enough for existing
connections. Google asks that a product with both agent and non-agent features use separate clients; Dimagi's screens
and agents share one app today, so this is a known departure to revisit if Google starts enforcing it.

The Google `ConnectionApp` gets an option, `agent_client` ("This client is marked for AI-powered agents in Google
Cloud"), that an admin ticks after doing both steps. Without it no Google MCP server is offered, so an untick costs a
turn its MCP servers, never a broken run.

## Decisions

1. **One model in canopy-web; every runtime config is generated from it.** No server list, tool list or limit is
   written anywhere else.
2. **Agents call providers' MCP servers directly.** canopy-web relays for screens (it must) and is not built as a relay
   for agents now; the manifest leaves room for it.
3. **Tool classes come from the provider's own annotations**, via a committed catalog with a live drift check, plus a
   per-provider `reaches_people` overlay.
4. **A new lend allows read only**; existing lends keep everything.
5. **Runner turns use Google's `self` endpoints.**
6. `gog` stays for an agent's own mailbox until that mailbox is a connection too; the virtual board's advisors move to
   the MCP tools now.

## Open checks (a live run must confirm)

- Token renewal mid-turn. Claude Code runs `headersHelper` at each connection and again after a 401/403 on a tool
  call, then retries once ([MCP docs](https://code.claude.com/docs/en/mcp.md), "Use dynamic headers"). The runner
  already re-stages the token file on its heartbeat, so a lapsed Google token is replaced by the next call. To confirm
  live: that a helper from `--mcp-config` runs in `-p` (helpers from untrusted project config are skipped there), and
  that a static `Authorization` header stops Claude Code from trying Google's OAuth discovery itself.
- That `--disallowedTools` holds for MCP tools under `--dangerously-skip-permissions` (the runner's existing deny rules
  rely on the same).
- That the dimagi Google client, once ticked, is accepted by every server with an existing connection's refresh.

## Later

- **Narrower tokens per lend**: refresh with a subset of the connection's scopes (RFC 6749 §6 allows it; Google's
  support to be verified), so a read-only lend holds a read-only token and its classes become the wall.
- **The relayed path for agents** (B), from the same manifest, where a hard per-tool limit or a per-call audit is
  needed.
- **A person's own sessions**: `canopy cred mcp-config` for the person's own connections (`/api/me/connections`), so a
  laptop Claude Code gets the same servers.
- **Screens' rules from the catalog**: derive `calls.GOOGLE_RULES`' read/write split from the same classes.
- **Other harnesses**: a renderer for the ACP client, which starts sessions with no MCP servers today.
- **Mailboxes**: an agent's own Google mailbox as a connection, retiring `gog` for it.
