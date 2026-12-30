# Host sites

A **host site** is a website a canopy agent is offered on. canopy-web is the built-in one: a conversation with no site is held there, and needs no registration and no entry. Every other host site (Connect Labs, ace-web, …) is registered by a workspace. This is the one page that walks the whole path of putting an agent on one and what a conversation held there may do. The rules themselves are in [access-turn-context.md](access-turn-context.md) (how a turn's profile is resolved) and [access-agent-roles-and-access-list.md](access-agent-roles-and-access-list.md) § Read mode and host sites; the host's guide is [embedding-a-canopy-agent.md](embedding-a-canopy-agent.md) and the gateway's wire contract is [host-grant-contract.md](host-grant-contract.md). A site that carries its people's conversations server-to-server (a relay), and what canopy keeps of them, is [host-relay.md](host-relay.md).

## Two records, set by two people

A registered site hosts an agent only when **both** of these exist. They are separate rows, set on separate pages, and neither creates the other.

| Record | What it says | Who sets it | Code |
|---|---|---|---|
| **The site** (`AppCredential`) | canopy knows this host: it may vouch for its visitors with a signed assertion and frame the widget; with a Sign-in issuer (`host_issuer`) and an MCP server (`host_mcp_resource`) it also issues act-as-you permissions (`AppCredential.issues_host_grants`) | workspace owner (Settings › Host sites) | `apps/tokens/models.py`, `apps/embedding/embed_apps.py` (`register`, `update`, `revoke`) |
| **Agents it may offer** (`AppCredentialAgent`) | the site's picker may show this agent | workspace owner, on the site's card | `embed_apps.set_agents` |
| **The agent's host site** (one entry of `Agent.interface["capabilities"]`, listing the site in `sites:`) | how this agent behaves in a conversation held on that site: the confined profile a visitor gets, and the site's narrowing and login rules for everyone there | agent owner or agent admin (Agent settings › Channels › Read mode and host sites) | `apps/agents/profile_settings.py` (`set_site`, `remove_site`); fields and validation: `published_profiles.parse` |

The host's readiness check (`GET /api/sites/agents`, below) needs both: an offered agent with no entry for the site is `ready: false` with the problem "is not connected to <site>" (`apps/host_grants/site_agents.py`).

### Names

| Word | Means | Example |
|---|---|---|
| site name | `AppCredential.name`, unique per workspace; what `sites:` lists and what a session's `embed_app` holds | `connect-labs` |
| entry key | the agent's own key for its host-site entry (`profile_settings.key_for`). It is what a turn is stamped with (`Turn.capability`), what an access line names (`use:<key>`, `AgentGrant.capability`) and what the envelope's `capability` / `granted_by: capability:<key>` say | `connect` |
| authorized app, connection | **not this.** An authorized app is an MCP client a person signed in to canopy with (`list_authorized_apps`); a connection is a third-party OAuth login (`apps/connections`, `list_connection_apps`) | — |

The entry key and the site name differ. An access line opens an entry by **key**, per agent. Do not rename the stored or wire names: the `AppCredential` model, the `Agent.interface` column and its `capabilities` key, the entry key, `Turn.capability`, `AgentGrant.capability`, `use:<key>`, `data: sensitive`, `metadata["embed_app"]`, the envelope's `capability`, and the site-agents API's `capabilities` / `AgentCapability` (`canopy_sdk.site_agents`, read by connect-labs). The page, routes, MCP tools and profile kind all say "host site"; "site" alone is its short form (`sites:`, `site_tools` / `site_call` / `site_read`, `/api/sites/agents`).

## Setting one up

1. **Workspace owner:** register the site: its Name and Signing keys URL (or a Public key); to show agents, its Site URLs and the Agents it may offer; for act-as-you, its Sign-in issuer (`host_issuer`) and MCP server (`host_mcp_resource`). An agent can prepare it for the owner to sign: it reads what the site publishes with `discover_site` (a workspace admin or owner, an agent with that role included), then files the approval `workspace.host_site.connect` ([approvals.md](approvals.md)). Once it is connected, an agent with the admin role files `workspace.host_site.change` to add Site URLs or agents, or to set a first Default agent. Each field's one label: `apps/embedding/site_fields.py`.
2. **Agent owner or admin:** add the site under the agent's Read mode and host sites. A new entry starts from `profile_settings.new_site_defaults`; set its tools and paths, and whether it handles sensitive data.
3. **Access list:** who gets what on the site is the agent's access list, never the entry. Someone holding `read` reaches the entry on that site; a `use:<key>` line opens exactly that entry; `write`, owner and admin reach the whole agent (narrowed on the site's pages, below).
4. **Runner:** some runner must take the agent's turns, with the `sensitive_data` flag if the entry handles sensitive data.
5. **Host:** checks `GET /api/sites/agents` (`canopy_sdk.site_agents.fetch_site_agents`); `ready` and `problems` / `problem_links` say what is missing and where to fix it.

A site that calls a model itself, outside any conversation, does it through canopy too: [site-claude.md](site-claude.md).

## How a conversation gets its site

A session created through a site's delegated token is stamped server-side with that site's name (`canopy_sessions.services.stamp_host_metadata` → `metadata["embed_app"]`). Nothing the page or the caller sends can set or change it. The Session Context reports it as `site` (`published_profiles.session_site`); its `page` (`page_state.resource`) is a fact about the conversation that selects nothing.

## What a turn there may do

The Turn Context resolver (`turn_context.resolve_turn_context`; order in [access-turn-context.md](access-turn-context.md) § How it is resolved) decides. For a conversation on a site:

- Someone who holds `write` (owner, agent admin, editor) gets the whole agent, but see the next section: they reach the site only as themselves.
- Someone else gets the entry they **named** if their permissions open it; naming one they cannot open is refused (`profile_not_open`) with **no fall-through**, never widened.
- Naming nothing, they get the site's entry if it opens for them (`published_profiles.site_entry`), else read mode if they hold `read` (the entry is skipped, not fatal), else nothing (`turn_context._entry_for`).
- A review chat is `session_review` for anyone not refused.
- An entry with **Handles sensitive data** confines **everyone** in a conversation on that site to that entry, the owner included; anything else in a sensitive conversation is refused (`sensitive_not_open`; `turn_context._sensitive_rule`, `apps/agents/sensitive_data.py`). Sensitive runner requirements pin the conversation to a `sensitive_data` runner. A blocked-agent menu there is stored as metadata only (`apps/harness/sensitivity.py::menu_metadata`).

## What an entry does beyond picking a profile

- **Gateway tools.** Its profile gains canopy's site tools and the page's own actions (`published_profiles.GATEWAY_TOOLS`, `PAGE_TOOLS`), so an owner cannot publish a site and forget the tool that opens it.
- **Everyone reaches the site as themselves.** On a site the agent has an entry for, every turn held on that site's page, the owner's included, reaches the site only under the sender's act-as-you permission (`HostGrant`, `apps/tokens/models.py`; passkey-confirmed, at most 30 minutes), never with the agent's own credentials. The runner withholds the entry's `own_login` names (`published_profiles.page_site_of`, `page_turn`, `own_login_of`).
- **Ceiling.** `ceiling` optionally narrows the host's tools on the owner's word, for every turn on that site (`published_profiles.site_ceiling`). Absent, the host's grant decides; it can never widen.
- **Contacts.** A contact (no passkey, so no act-as-you permission) is not offered an agent that has an entry for the site (`apps/contacts/contact_api.py::_for_contacts`) — unless the entry is `contact_scoped`: then the site's contacts reach the agent there, and a contact's turn reaches the site's tools bound to that one contact under a canopy-signed subject statement, the site authorizing every call ([host-systems-of-record.md](host-systems-of-record.md)).

## Surfaces: one site, parts that serve different people

A site whose people differ by part stays ONE host site, one registration and one key, and declares each part as a **surface** in its signed `site.json` (`surfaces`, `canopy_sdk.site.SiteSurface`): whether its conversations hold the site's sensitive data (`sensitive`, required), the MCP resource its contacts' subject-bound calls go to and the scheme of its people's records. A site with no surfaces is one surface, itself. Connect Labs is the case: its pages are the site itself (staff, act-as-you grants, sensitive), and `workers` is a surface of it (Connect Workers relayed over PersonalID, not sensitive). canopy reads them LIVE from the verified document, like `person_scheme`; the Host sites page shows them (`host_site_needs` → `surfaces`, with the agents serving each).

A relay site declares its **reply webhook** in the same document (`site.reply_url`, `site.reply_mode`): canopy adopts it on the site's own registered origin only, and a webhook a person sets on the Host sites page wins over it ([host-relay.md](host-relay.md) § Reply push).

An agent's host-site entry names the surface it serves (`surface:`, `published_profiles.surface_of`; one entry per site, so one surface per agent per site). The rules, all in `apps/host_grants/surfaces.py` (its module docstring is the rule):

- **A contact holds a conversation only on a surface the site declares `sensitive: false`** (`surfaces.for_contact`, asked by `contact_api.start_session`), through a `contact_scoped` entry that names it. The conversation is not sensitive, so an arrival requiring `sensitive_data` runners is refused there (`422 surface_mismatch`), never served with the requirement dropped; a surface the site does not declare, or declares sensitive, is refused too. The session records its surface, server-owned (`surfaces.SESSION_KEY`).
- **The site's own pages keep its sensitivity.** Nothing about a surface changes a conversation on the site itself: what its visitor assertions require still decides, and a contact still cannot hold a sensitive one (`CannotHold`).
- **A contact's subject-bound calls go to its surface's resource** (`surfaces.subject_resource`, asked by `host_gateway._subject_context`): the conversation's surface must still be the entry's, still declared and not sensitive, and its resource on the origin of the site's registered MCP server, which only the workspace owner sets. On a site that declares surfaces, a `contact_scoped` entry naming none reaches no tools. So a contact never reaches the sensitive surface or its tools, and a site cannot point canopy at another host. A surface's tools stay out of the site's MCP Apps index, which is its pages'.
## Lean page turns: fast answers in the panel

An agent admin can make every turn held on one site's pages start with only what a page needs: `page_lean: true` on the site's entry (Agent settings › Channels, or `PUT /api/agents/{slug}/host-sites/{site}`, the `put_agent_host_site` tool), and optionally `page_model:` (a Claude Code model name, e.g. `claude-sonnet-5-5`) for the model those turns start on. An entry may also carry `page_guidance:` (at most 4,000 characters): the agent's own short brief for that site's pages, which a lean turn reads in place of the CLAUDE.md and skills it does not load. All three are parsed by `published_profiles._page_turn_settings`, read through `page_lean_of` / `page_model_of` / `page_guidance_of`, and apply to everyone on that site's pages, the owner included. Neither changes what a turn may do: its profile, the gateway, the grant, the withheld own logins and every refusal are the same.

- **The claim** says `page_site.lean` (`published_profiles.page_turn`) and starts the conversation on `page_model` (`claim_payload.page_model`; a conversation still keeps the model of its first claim). The agent's other turns keep `cli_models`.
- **The runner** (`runner/ec2/cloud_runner.py`, "lean page turns") opens the ACP session with user settings only, every plugin but canopy's switched off, canopy-web's MCP alone (the plugin's own server entry, `strictMcpConfig`), a few built-in tools and no skills (`_lean_session_meta`); it skips the plugin refresh and connection staging, and reuses a recently fetched clone.
- **canopy's MCP lists only the page tools** to such a turn (`turn_scope.LEAN_PAGE_TOOLS`, by the chat key or the caller token): the list only, since narrowing what a session is shown widens nothing.
- **The page brief.** While the CLI starts, the runner fetches `GET /api/harness/turns/{id}/page-brief` (`apps/harness/page_brief.py`): the conversation's page state and the site's tools, as `current_page` and `site_tools` would answer, listed through the gateway as the person who sent (refused, and said so, without their confirmed grant). Each tool keeps its whole description and its arguments' own descriptions, where a site states their formats (only past `page_brief.MAX_BRIEF_CHARS` are tool descriptions shortened); the brief also says to call the tools with the page's own scope and ids as given (`page_brief.SCOPE_RULE`) and carries the entry's `page_guidance`. It is appended to the session's system prompt (never the person's message), so the first model call can go straight to `site_call`. When the person's page permission still waits for their passkey, the brief answers `waiting` (the panel asking them, its "Waiting for your approval…" note up), and the runner asks again with `?poll=true` (never asking twice) and holds the model until they confirm — then the brief lists the tools — or the turn's 120 s wait is over, when the brief says their approval was not given (`host_gateway.resolve_waiting` and its constants; a turn that is not lean waits the same way inside `site_tools` / `site_call`).
- **Preparing.** The panel's start screen calls `POST /api/embed/prepare` (`embed_api.embed_prepare`, an agent this site offers the visitor) before anything is asked, which rings the cloud runners that may hold the agent with a `prepare` frame naming the agent only (`prepare.ring_agent`): the runner pulls the agent's clone and refreshes its own resolve of the agent's credentials, the cache the turn's resolve reads. Creating the conversation, or its page first declaring its state, rings them again naming the conversation (`prepare.ring`), and the runner cuts its worktree (`_prepare_session`). Each is throttled per agent or conversation; neither creates, starts or reads anything, and the turn is claimed as always.
- **The reply streams** into the panel as it is written: the runner posts it whole so far to `POST /api/harness/turns/{id}/live-text`, fanned out as `chat.live_text` and never stored; the stored reply replaces it ([chat-sessions.md](chat-sessions.md) § How the runner drives a chat).

## The site is the system of record for its people

A site keeps canopy's copy of the people it brings current (`POST /api/sites/contacts`, signed with its own key): a pointer to its own record (`record_uri`, under the `person_scheme` its `site.json` declares) and a small profile it owns. canopy never becomes the authority for anything the site holds → [host-systems-of-record.md](host-systems-of-record.md).

A site reads what its own visitors spent with agents, to meter or charge them (`POST /api/sites/usage` for a summary, `/records` for every record as it changes; `apps/host_grants/site_usage_api.py`, wire `canopy_sdk.usage`), signed with its own key. It can name any `sub` and sees only its own. What is counted: [analytics.md](analytics.md) § Usage and metering.

## The gateway

`site_tools` / `site_call` / `site_read` (`apps/mcp/tools/site.py`) do what `apps/host_grants/host_gateway.py` says (its module docstring is the rule): resolve the turn's site from the conversation (never an argument), refuse unless the site is live and issues host grants, the turn may use that site, and the sender holds a confirmed, unexpired grant for it; then call the host's MCP server with DPoP, as the sender. **There is no fallback to the agent's own credential**: it would hand the visitor whatever the agent can reach. The one call made without a grant is a site's own contact's turn on a `contact_scoped` entry (the subject mode, above).

## What the host sees

`GET /api/sites/agents` (signed request, signed answer; [api-workspaces.md](api-workspaces.md); content in `apps/host_grants/site_agents.py`) lists the agents the site may offer with their entries for the site, runners, `ready` and `problems`. `sensitive_set_by` / `_at` are the last save of **any** of the agent's read mode or host sites, not of that flag. Sign-offs (`apps/host_grants/sign_offs.py`) are a separate site-to-person approval flow and touch neither record.

## App entries: an agent bound to one workspace app

An **app entry** is the same kind of entry as a host site, bound to ONE workspace app of the agent's own workspace instead of a site (`apps: [<key>]`, `apps/agents/app_entries.py`, whose module docstring is the rule). It is how a person let into one app (an app member, [access.md](access.md) § App members) reaches an agent there and nowhere else.

- **Set by an agent admin**, like a host site: `profile_settings.set_app_entry` / `remove_app_entry` (routes `…/app-entries/{app}` in `api_answering.py`). The app must be installed in the agent's workspace; one entry per app. **The owner lists no tools**: canopy fixes them (`app_entries.profile`): `who_is_asking`, `current_page`, `page_*`, `app_query`, `app_act`, `app_tasks_query`, `app_tasks_act`, `Read`/`Write` in a scratch folder, and on an agent with a mailbox read mode's `{thread_id}`-pinned email read and reply. `ceiling` names which of `app_entries.NARROWABLE` stay; it only narrows.
- **Who reaches it is the access list** (`use:<key>`), and the app's own access can be what fills it: an agent admin adds an **`app_role` line** (`add_access_line` with `kind: "app_role"`, `app`, `app_role`, `host_site: <the entry>`) and everyone who holds that app role in that app (a workspace member or an app member) reaches the entry with no line naming them, for as long as they hold it ([access-agent-roles-and-access-list.md](access-agent-roles-and-access-list.md) § The access list). The entry itself still never says who may use it. A person line may also name an app member by email for an entry, never for a role (`grants._person`). The app's page lists the agents it offers and to which app roles (`InstallationOut.agents`, `workspace_apps/api.py::_offered_agents`).
- **Every channel, same entry.** Someone whose lines open no read mode gets the app entry their `use:` line opens wherever they write: the app's chat panel, email to the agent, any chat (`turn_context._app_by_line`). Their proven mail is theirs when the list names them (`apps/harness/channels/email.py::named_guest`).
- **The app's chat panel** (canopy's own panel on `/w/<ws>/apps/<key>/…`) names the app when it mints its token; `embed_api.embed_self_token` keeps it only if the person may open that app (`app_entries.may_open`, a guest included) and the token stamps `metadata.workspace_app = "<ws>/<key>"` on the conversations it creates (`canopy_sessions.services.stamp_host_metadata`; never from a body). That stamp SELECTS the entry for anyone without `write` whose lines open it, and a `read` line opens it there, so a `read` holder gets the app entry inside the app and read mode elsewhere (`turn_context._entry_for`). It opens nothing for anyone with no line. An app member starts a chat only there, only with an agent bound to that app (`api_lifecycle._guest_app`), and reads only those conversations of theirs (`canopy_sessions.access._guest_app_q`).
- **The tools** (`apps/mcp/tools/app.py`) read the app from the turn's entry (`Turn.capability`), never an argument, and act as the turn's verified, active human asker with their own app role (`apps/workspace_apps/agent_host.py`). The writes are the one exception to "a caller token never writes" → [access-confinement-and-act-as.md](access-confinement-and-act-as.md) § App entries.
- The envelope's `app` block (`caller_context._app`) tells the agent where it is; the Turn Context's profile kind is `app_entry`.

## Code map

| Question | Where |
|---|---|
| Register / change / revoke a site, which agents it offers | `apps/embedding/embed_apps.py` |
| The agent's entries: read, add, change, remove | `apps/agents/profile_settings.py` |
| Parse and validate an entry | `apps/agents/published_profiles.py::parse` |
| Which site is this conversation on | `published_profiles.session_site` (`embed_app`) |
| Which entry does a site select for this asker | `turn_context._entry_for` → `published_profiles.site_entry` |
| Does this turn run on a site's page; what is withheld | `published_profiles.page_site_of`, `page_turn`, `own_login_of` |
| A lean page turn: settings, the listing, the brief, preparing | `published_profiles.page_lean_of` / `page_model_of`, `apps/mcp/turn_scope.py`, `apps/harness/page_brief.py`, `apps/harness/prepare.py` |
| Sensitive | `apps/agents/sensitive_data.py`, `turn_context._sensitive_rule` |
| The gateway | `apps/host_grants/host_gateway.py`, `apps/mcp/tools/site.py` |
| An app entry: parse, its fixed tools, which app a conversation is held in | `published_profiles.parse`, `apps/agents/app_entries.py` |
| The app tools, and what they reach | `apps/mcp/tools/app.py`, `apps/workspace_apps/agent_host.py` |
| What the host is told | `apps/host_grants/site_agents.py` |
| A site's surfaces: which a contact's conversation is on, where its calls go | `apps/host_grants/surfaces.py`, `published_profiles.surface_of` |
