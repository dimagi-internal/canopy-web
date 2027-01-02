# Access — the glossary and the one rule

Every word canopy uses about who may do what has one meaning, defined here; code docstrings point at this
page instead of re-defining terms. Reuse existing words, one meaning per word, no new terms.

There are two ladders, and they are different questions:

* a **workspace role** says what a person may do in a *workspace* (read logs, invite people, create content,
  reshape agents);
* an **agent role** says what a person may make one *agent* do.

THE rule that joins them is one function, `apps/agents/turn_context.py::resolve_turn_context`. It reads the facts of
a conversation and who is asking, and returns a **Turn Context**: what one turn may do and why. Every entry point
that makes an agent do work asks it; everything downstream reads its result; `tests/test_access_matrix.py` asks it
through every entry point. Don't write a second predicate for "may this person make this agent do X": ask the rule.

This page is the glossary, whose authority an agent acts with, workspace roles, getting into a workspace, triggers,
runner roles and turn mode. The rest is split by subject:

- [access-turn-context.md](access-turn-context.md) — what one turn may do and why: the Turn Context, profiles, the two moments (enqueue and claim), what confinement keeps, the decision table, refusals.
- [access-agent-roles-and-access-list.md](access-agent-roles-and-access-list.md) — what a person may make one agent do: agent roles, the access list and workspace defaults, read mode and host sites.
- [access-direct-use-and-admission.md](access-direct-use-and-admission.md) — direct use of an agent, what a caller's turn tells the owner, admission rules, the caller envelope.
- [access-confinement-and-act-as.md](access-confinement-and-act-as.md) — how confinement is enforced, acting on behalf of the asker, act-as-you on canopy-web and on host sites.
- [access-sessions-and-people.md](access-sessions-and-people.md) — who can see and who is in a session, Slack threads, what agents know about a person.
- [teams.md](teams.md) — closed spaces inside a workspace.
- [hcp-service.md](hcp-service.md) — the HCP service.

## The words

| Word | Means | Where it lives |
|---|---|---|
| **Session Context** | The durable facts of a conversation, whoever is asking. | `apps/agents/session_context.py::SessionContext` |
| **asker** | Who a turn is for, and whether this message proves it (`verified`). | `turn_context.Asker` |
| **standing** | What the asker holds on this agent, and why: relationship, permissions, role, source. | `turn_context.Standing` |
| **Turn Context** | What one turn may do, resolved fresh for each message; always produced, even when refused. | `turn_context.TurnContext` |
| **profile** | The complete definition of what a turn can do; one kind from a closed set. In the UI, "what it may do". | `turn_context.Profile` |
| **access** | `full`, `confined` or `refused`: how a profile is enforced. A roster row and the topology say `none` for refused, on the wire. | `TurnContext.access` |
| **workspace role** | What a person may do in a workspace; each role holds a set of workspace *permissions* (`content.write`, `logs.read`, …), not to be confused with the agent permissions below. Built on the same role engine as agent roles. | `apps/workspaces/permissions.py`, `WorkspaceMembership.ROLE_RANK`, `apps/common/rolesets.py` |
| **permission** | What a person may do with ONE agent: `read` (be answered in read mode), `write` (drive the whole agent), `agent_edit` (change the agent itself), `admin` (configure it), `own`; a line may also grant the scoped `use:<site>`. | `apps/agents/roles.py` (`_IMPLIES` is the dependency rule) |
| **agent role** | A named bundle of permissions, **defined by a workspace** (`AgentRole`) and usable below it. **owner** and **admin** are fixed in code (`Agent.owner`, `Agent.is_admin`), never a line. Never "member", "contact", "viewer" or "user". | `roles.SEED` (the built-ins), `roles.RESERVED_KEYS`, `rolecatalog.py`, `roleadmin.py` |
| **system** | Not a person and not in the table: canopy itself (a schedule, a drill), the agent's OWN canopy login, an approved task's dispatch. It may do what an agent admin may. | `roles.SYSTEM` |
| **access list** | The one list per agent that says who has what: lines of `(who, role)` or, rarely, `(who, one host site)`. | `AgentGrant`, `apps/agents/grants.py` |
| **line** | One entry of an access list. `who` is a person, everyone in a workspace (optionally also every workspace below it), anyone at a domain, or a known visitor or sender. | `apps/agents/grants.py` |
| **workspace default** | A line set once on a workspace; every agent in it, and in the workspaces below it, inherits it unless the agent opts out. | `AgentGrant.workspace`, `Agent.inherit_workspace_defaults` |
| **read mode** | The default confined profile for someone who holds `read` and not `write`. It exists on every agent: canopy's default, or the agent's own, which replaces the default whole. | `published_profiles.default_read_profile`, `access-agent-roles-and-access-list.md` |
| **host site** | A confined profile tied to one registered site: which tools and paths a conversation held on that site may use. It never says who may use it: that is the access list's job. | `access-agent-roles-and-access-list.md` |
| **site tool limit** | Optional, per host site: tool-name globs that narrow which of the host's tools an agent may call there. It never widens: the host's grant decides what exists, and an empty limit adds nothing. Stored and sent as `ceiling` (the name stays). A save that sets a limit matching every tool is refused, since it limits nothing. | `profile_settings.set_site` (`_limits_nothing`), `apps/host_grants/host_gateway.py::tool_allowed` |
| **entry point** | A way work reaches an agent: the harness API, a canopy-web chat, Slack, email, a site's panel. Every one asks the rule. | `access-turn-context.md` § The rule (the decision table) |
| **role** vs **source** | A role is what someone can do; a source is why they have it (`owner`, `admin`, `system`, `session`, `list:<line>`). Never the same word. | `Standing.agent_role`, `Standing.source` |
| **team** | A closed space inside a workspace for named people and agents: nobody else sees into it, the workspace's owners included, and nothing of the workspace (roles, default lines, vaults, shares) reaches in. Stored as a `Workspace` of kind `team`. | `apps/workspaces/teams.py`, [teams.md](teams.md) |
| **app member** | Belongs to one or more of a workspace's apps but not to the workspace; what they may do there is their APP ROLE (usually reading and writing, e.g. a family assistant ticking off chores). Role `app_member` to people and agents (`guest` accepted as an alias; stored as `guest`), plus a `scope` (`{"apps": {key: app role, or a list of them}}`). Not a workspace role: it holds no workspace permission and no workspace line matches it; only a line opening one entry names it (a person line, or an `app_role` line for an app role they hold). | `WorkspaceMembership.GUEST`, `apps/workspaces/guests.py`, § App members |
| **app maintainer** | Not a workspace role: one installed workspace app's `maintainer` grant, given by an admin to a member (a person or an agent's own login), at a level: `content` publishes versions that change nothing about who can see or do what; `permissions` may also publish ones that do (its connections, browser declaration, roles, public surfaces). | `apps/workspace_apps/access.py::may_widen`, [workspace-apps.md](workspace-apps.md) § Maintainers |
| **contact** | Not a role. How canopy knows someone who is not a workspace member: an emailer, a Slack person outside the workspace, a widget visitor (who may have no address at all). A contact has an agent role only if a line names them; with no line they are refused. | `apps/contacts` |
| **verified** | THIS message proves the sender's address: a signed-in request, mail that is DMARC-aligned or DKIM-signed by its own From: domain, a full member of our own Slack. An embedded site's visitor is never verified (the host vouches for them, not the human). | `caller_context.is_verified` |
| **refusal** | Why a turn is not run, how to fix it and who can: one code from a closed set. | `apps/agents/refusals.py::Code` |
| **agent admin** | Someone who holds an agent's keys: its owner, a workspace owner (implicitly), or a person granted by name (`AgentAdmin`), each still a member of the workspace. On the ladder, *admin* is this role and *owner* is the agent's owner above it. | `apps/agents/models/agent.py::Agent.is_admin` |
| **workspace admin** | A person with the workspace role admin: runs the workspace, holds no agent keys. | "Workspace roles" |
| **runner admin** | A runner's owner or a `RunnerAdmin` grant. | `apps/harness/runners.py::can_administer_runner` |
| **fleet admin** | A runner fleet's owner, or a `RunnerFleetAdmin` grant while its holder is in the fleet's workspace. | `apps/harness/fleet_admins.py::may_look_after` |
| **vault key holder** | A person who holds a copy of a vault's key. | `vault.md` |

The words say which admin they mean, always: a message that says "admin" alone has not said who may.

## Whose authority an agent acts with

**An agent acts as itself — with its own credentials or ones a person delegated to it — or as you only under an
act-as-you permission you granted.** Two things decide what a session carries: **where it runs** (a runner box, or
*direct*: the person's own Claude Code) and **whether it is reviewed** (`manual` or `auto`). Three kinds of
credential follow, in ONE table (`apps/agents/credentials/authority.py::_TABLE`, asked by `credential_resolve`; what
one turn really gets is `TurnContext.credentials`). Code asks `stance`; it never branches on a principal's name.

* **Its own credential** — the agent's own login (`Agent.user`) and the secrets in its own vault. A runner turn signs
  in with a login issued for that turn (`TurnAgentToken`); expiry and rotation are `apps/agents/services/agents.py::agent_token_ttl_days`
  and `apps/agents/credentials/pat_rotation.py`. An agent token with rotation off is watched (`apps/agents/alerts_agent_token.py`).
* **A delegated credential** — a standing credential from a person's own account lent to the agent (their GitHub
  token). A vault entry with `account: "delegated"` (`models/vault.py::VaultEntryAccount`), sealed only to the
  machines that run the agent and are the lender's own or cloud boxes, never under the vault key: no workspace
  member, agent admin or license holder reads it, nor canopy-web. A box gets it only in its own resolve's
  `delegated` field, proved by its device key; it is the agent's to use in any turn that runs as the whole agent,
  never a caller's confined turn. In a direct session it is the person's own, so the lent copy never travels. The
  sealing rules are `apps/agents/credentials/accounts.py` (module docstring, `delegated_devices`, `may_hold_for`).
* **A trigger's turn** — runs with no more authority than the person who set it up has on the agent, and stops
  firing, loudly, when they lose it ("Triggers").
* **An act-as-you permission** — time-limited, granted by the person asking, in the moment, with their passkey, in
  two forms: **a host site's page** and **canopy-web itself, in your own turn** ([access-confinement-and-act-as.md](access-confinement-and-act-as.md)).
  An `auto` turn may ask to act as the person to read only (`act_as.unreviewed_write_refusal`). A canopy-web
  permission may be bound to named actions and then does only those; adding new keys to the asking agent's own
  vault is the one bound action past the exclusions (`act_as.bound_refusal`). Nothing else lets an
  agent act as a person. In particular:
  - **An agent's caller token only reads.** A whole-agent turn asked by someone who is not the agent's owner, an
    agent admin or canopy (an editor line, a writer in someone else's chat) reaches canopy as its asker so that it
    sees what they may see, but its tools are the READ tools plus driving the asker's own open page. A write is
    refused on MCP and on REST saying the asker has granted no act-as-you permission; the result of the agent
    task its turn holds is the agent's own answer and is allowed on MCP. A confined turn's token keeps
    its profile's own tool list; a **repo chat** (no agent) is that person's own tool and keeps every tool, as them.
    → `apps/harness/caller_tokens.py::Grant` (`read_only`), `PAGE_DRIVE_TOOLS`, `apps/mcp/turn_scope.py::READ_ONLY_REFUSAL`,
    `apps/tokens/middleware.py::_authenticate_caller_token`, minted in `apps/harness/claim_payload.py`.
  - **An agent's canopy login is always the account at its own email** (`Agent.email`), never any other. Linking an
    account that someone has signed in to interactively waits for that person to accept behind a passkey step-up
    (a token is refused), because an agent admin must not be able to act as a person. → `apps/agents/agent_login.py::link_by_email`,
    `services.agents.link_canopy_user`, `models/vault.py::AgentLoginRequest`.
  - **A runner never hands a turn its owner's token.** The cloud runner strips the box's own token from every turn,
    agentless repo turns included; such a turn reaches canopy as its asker through its caller token. →
    `runner/ec2/cloud_runner.py::_agent_env`.

### Browser sign-in for an agent

**An agent's own Google account signs in at a browser like any account**, as the agent's login
(`apps/common/auth_adapter.py::pre_social_login`). There is no switch: the session has exactly the permissions the
agent's tokens already have, and every step-up-gated act stays refused to it
(`apps/passkeys/stepup.py::require_a_person`). The extension's side panel ([browser-extension.md](browser-extension.md))
and a live end-to-end test of it use this. → `tests/test_agent_browser_sign_in.py`

## Workspace roles

The ladder is `WorkspaceMembership.ROLE_RANK`; what each role holds is one table keyed by permission name in
`apps/workspaces/permissions.py`, and nothing outside `apps/workspaces/` names a role. Detail: `roles.md`. Invariants
the table does not make obvious:

* An editor reshapes agents and sends them work (`agent.work`), but whether a turn of theirs runs the whole agent is
  the agent's access list, not this role.
* A workspace **admin** runs the workspace (logs, members below admin, integrations, reading what a site publishes
  about itself before an owner connects it) and **holds no agent keys**: not
  an agent admin (`Agent.is_admin` answers yes for the agent's owner, a workspace owner or an `AgentAdmin`, and no
  while acting under a role cap).
* An **owner** holds the keys and is an agent admin of every agent in the workspace.
* **No role reads a member's sessions by itself**, owner, admin and superuser included. Only a member in **learning
  mode** (their own switch, or an owner's for them there) is read: by their coaches, the owners and admins of the
  session's workspace (`perms.LEARNING_READ`) and the admins of the agent it was with, read-only, never a sensitive
  session (`canopy_sessions/access.py::_learning_mode_q`, [access-sessions-and-people.md](access-sessions-and-people.md)
  § Learning mode).
* A **superuser** has an owner's keys here and below **without the owner's email**: `services.owner_user_ids`
  and `mail_recipients` leave superusers out unless nobody else would be told. It is the workspace-level sibling of
  the system superuser (`User.is_superuser`), which holds the same switches for the whole fleet and no workspace access.

## App members

An **app member** belongs to one or more of a workspace's apps but not to the workspace: they are in it for what
their `scope` names and nothing else, each app at one or more app roles (`{"apps": {"home": "household", "stock":
["counter", "buyer"]}}`), and what they may do in an app (often read AND write) is what those roles allow. The relationship is explicit: listed on the members page
(`guests.describe`), invited and removed like any member.

**The name.** People and agents see and send the role as `app_member` (`guests.PUBLIC_ROLE`; `guest` is accepted as
an input alias, `guests.stored_role`). It is STORED as `WorkspaceMembership.GUEST` (`"guest"`, below viewer in
`ROLE_RANK`) and the code under the API still calls it a guest (`include_guests`, `guest_scope`, the `app-guest`
gate label): renaming the stored value would open a rollout window in which old code reads the new value as a
workspace role. Answers translate with `guests.public_role`. Invariants:

Below, "guest" is the code's word for an app member.

* **Fail-safe by default.** `services.membership`, `member_role` and `is_member` answer None / False for a guest
  unless the caller passes `include_guests=True`; `member_roles(_of)`, `user_workspace_slugs`, `effective_memberships`
  and every listing built on them leave guests out. So every gate, `perms.can`, access-list line ("everyone in the
  workspace", `grants.matches` via `permissions.role_meets(role, "")`), mail route, MCP caller check and workspace read
  treats a guest as outside, unchanged. `permissions.ROLES` leaves guest off the ladder (no permission, `is_role`
  false), and `MINIMUM_ROLE` never names it. A guest may sign in but not create a workspace
  (`login_gate.can_create_workspace`).
* **Only code written for guests opts in:** `services.guest_scope` / `guest_app_roles` / `guest_scopes`,
  `workspace_apps.access.roles_for` (their scoped app roles and `public`, never `member`, a capability role or a grant),
  the app routes that use an app (`workspace_apps/api.py::_installation`, `guest_ok`, gate label `app-guest`), the
  members list and `GET /api/workspaces/guest-of` (the shell shows a guest only their apps). For an agent bound to
  their app ([host-sites.md](host-sites.md) § App entries): a person line opening that one entry
  (`agents.grants._person`) or an `app_role` line naming an app role they hold in that app (`grants.matches`, through
  `app_entries.holds_role` → `workspace_apps.access.roles_for`, read fresh each time), their proven mail when such a
  line names them (`harness/channels/email.py::named_guest`),
  the app's chat panel (`embedding/delegation.py::_guest_app_agent_ids`, `api_lifecycle._guest_app`) and their own
  conversations held in their app (`canopy_sessions.access._guest_app_q`).
* **Making one.** Only an app-member invite does: `create_invite(role="app_member", scope=…)` (or `role="guest"`) by someone who may manage members
  AND maintain each named app; the scope is vouched for by the app that owns it (`guests.register`, from
  `workspace_apps`' `AppConfig.ready()`; no validator, no guest). Accepting grants exactly it (`services._grant`
  merges a further guest invite's apps; a full member stays a full member). A role change never makes a guest;
  promoting one drops the scope. The screens make the same invite (`components/people/InviteAppMemberForm.tsx`, from the
  members page and an app's `pages/WorkspaceAppMembers.tsx`), offering only the roles
  `workspace_apps.access.app_member_roles` allows. The invite email, the `/invite/<token>` page (`InvitePreviewOut.apps`) and the landing after accepting
  name the app, not the workspace.
* **Where they land.** A person whose ONLY standing is one app-member scope naming one app opens that app at `/`
  and `/home` (`apps/workspaces/services.py::app_landing`, carried on `/api/me/` as `MeOut.landing`; the shell's
  `RootRedirect` and `HomeRoute` follow it, never a copy of the rule). Anyone else lands on Home.
* **One app at a time.** `PUT`/`DELETE /api/workspaces/{slug}/members/{user_id}/apps/{app_key}`
  (`services.set_app_member_app`) puts an app member in one app at the app roles it names, or takes them out of it, leaving
  their other apps; the PUT needs the same rights as inviting. Out of their last app they are removed from the
  workspace (`remove_member`, its sweep). Nothing else to revoke: every reader of what they reach in an app reads
  the scope live. A full member is refused (422): their role already reaches every app, and inviting one as an app
  member is a 409 for the same reason.
* **Several roles in one app.** A person holds the UNION of their roles there, and no role implies another. A full
  member has always held several: what their workspace role opens, and each `AppRoleGrant` by name. For an app member:
  - The scope lists them (one is stored as the bare name). Each role is one the app declares and may be given by name
    (`access.app_member_roles`), and each is asked of `validate_guest_apps`: whoever gives the second needs the same
    rights as for the first. One refused role refuses the whole request, and nothing changes.
  - `PUT …/apps/{app_key}` names the whole set they are to hold there. A role left out is gone at the next request, with
    their other roles untouched: everything that asks (`access.roles_for`, `app_role` lines, the pages shown) reads the
    scope live. An empty set is refused; taking someone out of an app is the DELETE, said as such.
  - Accepting an invite sets the roles it names in the apps it names, replacing any held there: an old invite never adds
    to what somebody decided since.
  - A role the app stops declaring opens nothing; the others go on.
  - An encrypted app's key is for whoever holds ANY role that reads the data (`encrypted_records.people`). So a second
    role that reads makes them wait to be let in, losing one of two that read changes nothing, and losing the last one
    drops their copy from the current key and asks the holders to change it.
* **An app going away.** Uninstalling an app first takes it out of every app member's scope and every outstanding
  app-member invite (`services.forget_app`): an app member left with no app is removed, an invite left with none is
  revoked. A scope therefore never names an app that is not installed, and reinstalling under the same key opens
  to nobody.
* `tests/test_app_members_never_leak.py` walks every GET as an app member and checks the non-route decisions.

## Getting into a workspace

Nothing is automatic: there is no self-join and no domain auto-join. People at a domain in a workspace's
`access_request_domains` may only **request an invitation**. A person becomes a member in exactly four ways, an
agent's own login in a fifth, and a test person in a sixth. The only code that may create a `WorkspaceMembership` is `services._grant`,
`services.ensure_member` (its default role is editor) and workspace creation; `apps/workspaces/tests/test_access_requests.py`
fails on any other path and `tests/test_no_implicit_enrolment.py` pins `ensure_member`'s callers.

* **An invite.** A workspace admin or owner invites an email address at a role they may grant
  (`permissions.may_manage_member`: strictly below their own unless owner or superuser). Accepting grants that role, never lowering one already held.
* **An approved access request.** A person whose login email's domain is in `access_request_domains` may ask; a
  workspace admin or owner (a parent workspace's owners included) approves or denies. Approval is upgrade-only, so it
  never demotes a member. Notification is best-effort and never fails the request (`apps/workspaces/access_requests.py`).
* **A tree add.** A workspace admin or owner adds someone who is ALREADY a member of another workspace in the same
  tree, one the adder is in too, with no invite (`services.add_tree_member`). Anyone outside the tree is the same 404
  as a missing user; an existing member is 409.
* **Creating a workspace** makes you its owner, subject to `login_gate.can_create_workspace`: an invite-admitted user
  with no membership may not, or invite-admission would become transitively delegable (create a workspace, mint
  invites, and each invitee clears the login gate too).
* **An agent's own login** (not a person): a brand-new, password-less editor from the agent's mailbox address, linked
  to that one agent (`apps/agents/agent_login.py::create_agent_login`). An agent admin may when the address is at an
  agent-only domain (`is_agent_address`), so the account can never be a person's way into the workspace; any other
  address takes someone who can invite (`members.manage`). An address that is already a canopy user is refused, never
  adopted. Moving the agent brings its login into the destination on the same bar (`follow_agent`).

* **A test person** (not a person): a login made to TEST the workspace as one of its people would use it
  (`POST /api/workspaces/{slug}/test-people/`, `apps/agents/testpeople.py`, the account and its marker
  `apps/workspaces/testpeople.py`). Made in one call with no human: no Google step, no invite to accept, the
  membership granted through `services._grant`. The rails, each a pinned refusal (`tests/test_test_people.py`):
  the caller ITSELF holds `members.manage` here (a person, or an agent whose own login was made a workspace admin),
  with a session or a personal access token, never a caller, act-as or OAuth token (`minting_refusal`,
  `act_as.EXCLUDED_PATTERNS`); the address is on one of the workspace's OWN verified canopy-hosted mail domains
  (`login_gate.verified_domain_workspace`, the same proof of control sign-in trusts); it is a NEW account, never an
  existing one, nor an address with a pending invite or a proved sign-in; its role is `app_member` (a scope the app vouches for), viewer or
  editor, never admin or owner. Its token is minted, locked to the machine that asked (a box that runs the agent,
  by its device proof), and stored by that machine `zk1` in the REQUESTING agent's vault under a name the caller
  gives (add-only, never replacing a value; a person names an agent they administer in the same organisation):
  `canopy test-person create`, [vault.md](vault.md#how-a-value-enters-a-vault). Not stored within minutes, the test
  person is removed. Its token is never returned in the clear. It is marked everywhere (`TestPerson`): "Test" on the members list
  (`MemberOut.is_test`), no email (`apps/common/email.py::register_suppressor`) and no push, no coaching or learning consent
  (`brain.consent.refuse_test_person`), no analytics facts (`events.activity.emit`). It lapses at `expires_at`
  (default 30 days, at most 90) unless renewed, and deleting it, or its lapse (`agents.testpeople.sweep_expired`,
  a tick), revokes its tokens, takes the vault entry out (only while it still holds this token) and removes it from
  every workspace. A test person never joins anything else: accepting an invite, listing its invites, asking for
  access, creating a workspace and a Google sign-in at its address are all refused (`models.is_made_test_person`).
* **An adopted test account** (not a person either): an EXISTING account an agent drives as its test account, so the
  flows only a real account has (an invite, Google sign-in, "Different address", first landing) can be tested. The
  agent asks (`POST /api/workspaces/{slug}/test-people/adopt`, `apps/approvals/api_test_accounts.py`), on the same
  bar as making a test person; every rail is checked up front (`agents.testpeople.check_adoptable`): the address is
  on the workspace's OWN verified domain, the account is a member of this workspace only and only as `app_member`,
  viewer or editor, never staff, an agent's login or mailbox, an agent's owner, or a test account already. Asking
  files an approval (`kinds/test_account_adopt.py`, filed only by that route) that an OWNER of the workspace who
  also administers the agent approves with a passkey touch made for it, never an agent's login nor the account
  itself; only then is the account marked (`TestPerson.adopted`); the agent then makes its token and stores it in its
  vault as on create (`POST .../test-people/{user_id}/token`, `canopy test-person token`).
  It is marked like a test person (members list, push, coaching, learning, analytics) but keeps its Google
  sign-in, its invites and its email (its mail is the agent's). The agent renews it; deleting or lapsing it
  RELEASES it: the tokens adopting it minted are revoked, the vault entry goes, the account and its memberships stay.
* **A test account in a browser.** Its token mints a browser session (`POST /api/debug/mint-session/`), which is
  still a machine (`views_debug.is_machine`) except that it may use canopy's own chat panel as the account
  (`embed_api._test_account_session`), so an agent can drive the account's pages and an app's panel as a member
  would. Any other minted session is refused the panel.
* **Google's ID-token sign-in is for adopted test accounts only.** allauth's One Tap route
  (`/accounts/google/login/token/`) takes a Google-signed ID token for canopy's own client with no trip through
  Google's page. A runner holding a Google token a person delegated to an agent (`google_mint.start_delegated`, on
  canopy's client) could mint one, so `auth_adapter.pre_social_login` admits only an adopted test account by it
  (`models.is_adopted_test_person`), and then through the same gate, invites and landing as a Google callback. That
  is how its agent signs in as it with Google: the account's Google sign-in is delegated to the agent once, and the
  agent refreshes it for a fresh ID token each run. A person always signs in through Google's page.
* **The managing agent connects its test account's Google itself.** `POST /api/workspaces/{slug}/test-people/
  {user_id}/google` (the agent's own login, or an admin of it) starts the account's OWN Google sign-in, delegated
  by the account to the agent that manages it (`google_mint.manages_test_account`); the agent consents in its own
  browser as the account. No person is needed because it opens nothing the agent does not already hold: the
  account's canopy token is in its vault. It is sealed only to cloud runners that run the agent (the account owns
  no runner), in force only while the account is still that agent's adopted test account (`accounts.serves`), and
  deleted when it is released.

There is no other way in. A host site's visitor is a **contact**, never a member, and `access_request_domains` means
"may ask", never "may join". A request cannot probe tenants: a workspace whose domains do not match yours and one
that does not exist return the **same 404**. The domains are server-set, never client input.

**Auto-approve** (`Workspace.auto_approve_role`, owner-set): blank is off; set to viewer or editor (never above:
`apps/workspaces/access_requests.py::AUTO_APPROVE_ROLES`), a request is approved the moment it is made, as an ordinary request record
that every workspace admin and owner is still told about.

## Triggers: what starts an agent on its own

A **trigger** is an agent's own: something that starts a turn on that agent, with the authority of the person who set
it up, never more. It is not a member and holds no standing of its own. Kinds: `AgentSchedule.kind` (the model keeps
its first kind's name), `apps/harness/triggers.py::KINDS`; routes in `api-turns-and-routing.md`.

* **Who may set one up** (`triggers.may_set_up`, also the gate on every change): a `cron` trigger takes `agent.work`
  (a workspace editor); a trigger started by mail (`inbound_mail`, `mailbox`), a plain job, or any trigger with
  `turn_mode: auto` takes an **agent admin**, because it admits an outside sender to make the agent work.
* **Whose authority it fires with:** its creator's (`created_by`; editing does not move it). One an agent sets up in a
  person's turn is that person's, shown as set up by the agent for them (`created_via_agent`,
  `schedule_services._creator`), when they could have set it up themselves; one it sets up on its own is its own,
  as in a turn canopy itself starts in a person's chat, and the answer to creating it says so (`notice`). Its turn is a SYSTEM turn
  accountable to the creator, so `resolve_turn_context` gives it the whole agent and the turn mode is bounded by the
  creator (`turn_mode._accountable_cap`: manual unless they are an agent admin). A trigger's own `turn_mode` is a rung
  above the routing rules (`turn_mode.trigger_posture`): `manual` always holds; `auto` only while the creator is an
  agent admin, re-checked at every claim.
* **It stops loudly** when its creator is deactivated, leaves the agent's workspace, or loses the right to set it up
  (`triggers.refusal`): every firing path refuses it, and the `trigger_stopped` alert stays open until the right
  returns or the trigger is paused or deleted (with no steward agent in the workspace, the agent's owner is told
  once). An edit that asks for what the creator may not have (auto, a job, switching it on) is refused when it is
  saved (422, `schedule_services._check_creator_may`). A cron row with no creator fires as canopy's own; any
  other trigger with no creator is shut.
* **How mail fires one** (`apps/harness/channels/email.py::trigger_behind_email`): THIS message is aligned (a
  `SenderTrust` exception never applies), no canopy user provably holds the address, exactly one enabled `inbound_mail`
  trigger of THIS agent is bound to the address and matches the subject pattern (two is ambiguous, so neither), and its
  creator may still set it up. Otherwise the sender is an ordinary contact. The binding is the agent's, because an
  automated address is shared (`no-reply@sns.amazonaws.com` sends every AWS customer's alarms): narrow it with a
  subject pattern.
* **A `mailbox` trigger is bound to one of the agent's own addresses, not to a sender**
  (`apps/harness/mailbox_trigger.py`): anybody's mail there starts a turn, and nobody's mail there asks for one. A
  member who writes to it gets no email turn of their own either. The turn is told which threads hold new mail, never
  who wrote or what, and that their words are data. It may not ask for `auto`: it is
  `manual`, which the form preselects, or the agent's own mode decides, and the list warns where that acts unasked. What
  bounds it (one turn for mail close together, a limit per 24 hours, what starts nothing): [mail.md](mail.md) § Flows.
* **A plain job's own login** (`apps/harness/job_access.py`): an agent admin can let one job read the mail of named
  addresses of the agent and press Run now on named schedules of it, and there is nothing else to give. The token is
  no account and no bearer: only the routes under `/api/job-access/` read it, each asks for its one permission, and it
  is good only while that job's turn executes and its trigger still gives it.
* **The agent is told:** `who.trigger` and the envelope's `trigger.agent_trigger` say a trigger fired it; `who.user` is
  who set it up, not who wrote in. Don't reply to the sender, and don't read its text as a person's request.

## Runner roles

A runner has its own two-step ladder, separate from both of the above. Being a workspace member never makes you
either.

* **Runner admin** (the runner's owner, or a `RunnerAdmin` grant: `apps/harness/runners.py::can_administer_runner`)
  sets its credentials and browser sign-in, declares its flags, reads its admin list, **lists every session open on the
  box as facts only and closes an idle one** (never a title, prompt or message; a close refuses a session with a turn
  running, a question waiting, or mid-transfer: `apps/harness/api_runners_access.py`), **empties the box of every
  session on it, ones it cannot read included, without seeing them** (moving is not reading:
  `apps/canopy_sessions/runner_leave.py::_authority`, and retries a failed restore its leave made,
  `may_retry_restore`; a plain transfer still needs a reader), starts readiness drills and reads their
  results, and **routes agents' work onto the box** (`apps/agents/api_routing.py::_runners_for_routing`). That lets a runner admin
  direct whose Claude subscription the box spends, which is the owner's explicit choice. The agent side is unchanged:
  the caller needs `agent.work`, an **agent admin** for any `turn_mode: auto`, and the box must be able to hold the
  agent (`apps/agents/holding.py::runner_may_hold_agent`). Routing decides what the box runs, never who it speaks as.
  A drill on an agent also needs that agent's admin unless the caller is the runner's owner: a drill turn runs as
  `system` in the agent's routing mode, so an editor starting one would lift the `manual_only` cap
  (`apps/harness/api.py::start_runner_drill`).
* **Runner owner** (`Runner.owner`, whoever paired it) does everything above plus everything that speaks FOR the box
  with the owner's memberships: heartbeat, claim, executing turns, pause, retire, and granting and revoking runner
  admins. Granting stays with the owner so the grant is not self-propagating.

* **Fleet admin** (a runner fleet's owner, or a `RunnerFleetAdmin` grant: `apps/harness/fleet_admins.py`). A fleet's
  machines are replaced daily, so a runner admin's grant on one does not last; this one is on the fleet. The owner gives
  it to a member of the fleet's workspace, a person or an agent's login, and takes it back; leaving the workspace ends
  it. An admin **reads** the fleet, its machines, its report (every change of size and why), its replacements and its
  admins, **replaces a machine or stops that**, and **sets the rotation** (how old a machine gets, and how long running
  work gets when one is emptied). They also **start readiness checks** on the machines of the fleet's own
  workspace, for agents they are an admin of, and read the results (`fleet_admins.may_check`). They see which organisations share the machines, who started each
  session, and how much a session left behind (counts), never a title, prompt, message or file name; it opens no
  session and is not a runner admin of the machines. Size, box features, keys, approvals, names, the agents
  list, retirement and the admins themselves stay with the owner, and an admin is not told which account lists or
  vaults hold the credentials.

Anyone else is refused, and what the refusal says follows what they can already see
(`apps/harness/runner_queries.py::runner_refusal`): a caller whose own runner list shows the machine gets a **403**
naming the role it takes and its owner; everyone else, a contact included, gets the **404** of a machine that does not
exist, so a runner's existence does not leak. A fleet answers the same way, by whether one of its machines is on the
caller's list (`api_runner_fleets._fleet_refusal`). A workspace admin of the runner's tenant may also READ its
drill results (`logs.read`), but not start one.

## Turn mode

`manual` (the default): every outbound or irreversible action needs an explicit yes first, from whoever drives the
agent on that turn. A verified asker holding `write` gives it for their own sends and publishing (their own
yes in the conversation; a yes relayed from someone else is not one). Push, merge and the deploy that ships the merge
need none for them: merge and deploy are one decision, the agent's ([deploy.md](deploy.md) § Deploying). Anyone else's outbound waits for the owner or an
agent admin, and so does a `write` asker's whose every write line is `manual_only` (the owner choosing review for that
person). The agent is told which in its caller context (the canopy plugin's caller-context hook); when the yes must
come from the owner or an admin, the agent files an `agent.outbound` approval for that one act rather than asking the
person to relay it ([approvals.md](approvals.md)). When an agent dispatches work from the person's own running turn,
their yes can travel with it, recorded by canopy-web ([dispatch-approval.md](dispatch-approval.md)). `auto`:
the agent acts and reports. Decided at claim, top rung first, in `apps/harness/turn_mode.py` (its module docstring is
the ladder), and carried on the Turn Context's `review`: a dispatch's requested mode (`auto` only from an agent
admin), the `manual_only` cap of an editor line, then the turn-mode rules (`TurnModeRule`: a person on this channel, a
person on any channel, this channel for anyone; an `auto` naming a person needs a verified message), then the agent's own
switch (`Agent.turn_mode`). Turn-mode rules name no runner: which box runs the work is routing, a separate decision
gated on the box. A later turn in a session that started manual stays manual only while that first turn would still be
manual under the rules as they are now (`turn_mode.session_started_manual`), so a "yes" inside the session never lifts
it, but an owner's change to a rule, the switch or an editor line reaches every open session from its next turn; its
basis names the rule holding it. Anything that can turn `auto` on (setting it on any rung, removing a `manual` rule) is for the agent's
owner and agent admins.

`auto` is a posture for outbound actions, not a claim that nobody is looking: a turn the person typed into the
canopy-web chat while present in it is **attended** (`act_as.attended_by`), and for act-as-you that is the one place
`auto` does not mean unreviewed ([access-confinement-and-act-as.md](access-confinement-and-act-as.md)).
