# Tenancy, identity and visibility

How canopy-web decides **which tenant a row belongs to, who is asking, and what an anonymous
reader may see**: the workspace as tenant anchor, the sole workspace authorizer, how writes
pick a workspace, agent rows as instances, the two kinds of principal (user, contact), the
chat-session ACL, artifact visibility and the uploaded-HTML sandbox, sign-in and sessions,
and content retention.

What each *role* may do is not here: the glossary and the agent-turn rule are in
[`access.md`](access.md), and enforcement per surface (the permission table, nesting, read
scope, runner enrollment, session filing/moving, product ACL shapes) is in
[`roles.md`](roles.md). The MCP surface's auth is in [`mcp-surface.md`](mcp-surface.md);
the host-grant chain is in [`sdk/python/README.md` § Host grant contract v1](../../sdk/python/README.md#host-grant-contract-v1).

## The tenant: `Workspace`

- `Workspace` (`apps/workspaces`) anchors every surface that owns tenant data. Roles and how a
  person gets in: `access.md` → "Getting into a workspace".
- Tenant surfaces live under `/w/:workspace/` (browser) and `/api/w/{ws}/` (API).
  `apps/api/tenancy.py::WorkspaceResolveMiddleware` gates membership on the pinned form,
  then strips the prefix and reroutes to the flat mount, so the OpenAPI schema stays single.
  How an unpinned read or write is scoped is below and in `roles.md` → "A read that names no
  workspace stays inside one organisation". Authenticated lists filter by
  `wsvc.request_workspace_slugs(request)` (the read scope).
- **`ConnectionApp` (`apps/connections/models.py`) belongs to a workspace**: a `Connection` goes through one app, and a person's connection is usable only while they are a member (read) of that app's workspace — leaving the workspace ends its use (`not_connected`), it is not deleted. An agent uses its own workspace's apps. → [`vault-connections.md`](vault-connections.md) § OAuth connections are sealed to their owner.
- **`Agent.workspace` is NOT NULL** (`apps/agents/models/agent.py::Agent.workspace`). This is a security invariant: a nullable
  tenant FK invites `if row.workspace_id and <membership check>`, which reads a NULL tenant as
  *allow*. Don't re-nullable it, and never write a NULL-means-allow leg in any tenancy
  predicate — a row with no workspace is visible to nobody (`roles.md`).
- `Turn` derives its tenant one hop away (`turn.agent.workspace`, or its session's); only a
  project turn, which has neither, carries its own `workspace` FK, read only when both are
  null (`apps/harness/models/turn.py::Turn.workspace`). `InboundMailbox` derives through its agent.
- `Runner.workspace` (nullable, `PROTECT`) records where a box LIVES, not whom it works for —
  see "Runners and tenancy" below.

## One authorizer for workspace access (CI-enforced)

`apps/workspaces/services.py` is the only module that decides "is this user allowed in this
workspace?": `member_role`, `has_role_at_least`, `is_member`, `membership` (the row, for the
admin surface that acts on it; it also resolves inherited ownership). Every other gate goes
through these or through `perms.can(...)` (`roles.md`).

`tests/test_workspace_authorizer_is_sole_gate.py` walks the AST of every production module
and fails on a `WorkspaceMembership` **read** filtered by **both** a workspace key and a user
key outside that file — that pair is the signature of an access decision.

- Escape hatch: an inline `# authz-exempt: <why>`, for a question about someone ELSE (e.g. is
  the TARGET already a member — `apps/agents/api.py`, `apps/workspaces/services.py`).
- Deliberately narrow: user-only filters (my workspaces) and workspace-only filters (who is in
  this) are listings; writes are not decisions. Membership creation has its own guards
  (`tests/test_no_implicit_enrolment.py`, `apps/workspaces/tests/test_access_requests.py`).

## A write names its workspace

- `wsvc.creation_workspace(request)` resolves a create's target: the pinned `/api/w/{ws}/`
  workspace, else the caller's SOLE workspace, else nothing. On nothing, every create 422s
  with `wsvc.creation_refusal(request)`, which names the caller's workspaces. There is no
  fallback to an org default — a multi-workspace caller posting flat (a PAT script, the canopy
  CLI without `CANOPY_WEB_WORKSPACE`) is refused on purpose.
- Resolving is not permission: each create still checks `CONTENT_WRITE` on what came back,
  including a defaulted target.
- Absolute links are built with `links.scoped_url(workspace, path)` on
  `CANOPY_PUBLIC_BASE_URL`, never `request.build_absolute_uri` — an in-process MCP call has no
  real Host and would mint `https://localhost/…`. Every URL the API returns is under
  `/w/<workspace>/`; a row with no workspace has no address.
- Pinned by `tests/test_nothing_outside_a_workspace.py`.

## A reference to another workspace's object reaches nothing

A route's gate asks about the workspace the caller is in; the object a body, path or query
names can be in another one. A project address, a parent task key, a share's owner, a run id
or a narrative slug (free text any uploader picks) each crossed a tenant once. So a route
looks up what it is handed inside the caller's scope, or asks the gate again of the object's
own workspace (`apps/agents/services/tasks.py::_may_work_in`), and a free-text grouping
(`apps/runs/aggregate.py::EVERY_WORKSPACE`) always takes the caller's scope as a required argument.
A timeline source takes the scope the same way (`apps/timeline/sources.py::_call_source`).

`tests/test_two_tenant_isolation.py` tries the attack on every operation in the OpenAPI
schema: two mirrored tenants in different organisations (`tests/fixtures/two_tenant_world.py`),
a member of A only, and each reference parameter in turn swapped to B's twin. Nothing of B may
come back (every B row carries a canary) and no row of B, or row pointing at B, may change. A
new route is swept by default. An operation that is cross-workspace on purpose goes in
`CROSS_WORKSPACE_BY_DESIGN` with why; `MUST_REACH` and `MIN_REACHED` fail the build when the
sweep's own requests stop reaching the routes they are meant to test.

## Runners and tenancy

A runner's tenant is its pairing owner's workspaces it is enrolled in, never
`Runner.workspace` (`apps/harness/routing_orders.py::runner_tenant_slugs`; a NULL owner fails closed) —
the rule, its claim/schedule parity test and the routing hint:
[runners.md § Which workspaces a runner serves](runners.md#which-workspaces-a-runner-serves-the-tenant-gate).

- **One cloud runner, one tree.** A `kind=cloud` runner enrolls in one root's
  tree only (422 otherwise); a machine serving two trees runs a runner per tree.
  A laptop may span trees and says so on its runner row.
  → [runners.md § Several runners on one machine](runners.md#several-runners-on-one-machine)
- **On a machine, each runner is a Unix user.** Each runner's secrets, logins, mail
  tokens, transcripts and worktrees are its user's (home 0700); IMDS is root's, so a
  runner cannot act as the machine; its device key and its KMS ECDH key are its own, so
  one runner's token or proof never reads another runner's agents, and an agent's vault
  key is wrapped only to the runners that run it. Inside a runner, agents share a user:
  the runner, not a rail, is the boundary. Root on the machine is trusted.
  → [runners.md § Setting up the runners on a machine](runners.md#setting-up-the-runners-on-a-machine-runners)
- **Sessions a runner reports are filed inside its tenant.** A new agent-less
  session names its agent only among agents in `runner_tenant_slugs(runner)`
  (`harness.session_sync._agent_for_project`: `Agent.slug` is global). A session whose
  project names an agent OUTSIDE that tenant is filed nowhere — not in the agent's
  tree, and not in the runner's as a plain project (`session_home` → None; the
  report's `skipped` counts it) — and the owner's default session
  workspace applies only when it is in that tenant, else the runner's workspace
  (`canopy_sessions.filing.filing_workspace`). Tests: `tests/test_session_filing.py`.

## An agent row is an instance; its definition is the repo

- An `Agent` row is an INSTANCE in one workspace: board, credentials, turns, runner
  assignments and mailbox hang off it. Persona, skills and config live in the git repo at
  `repo_url` @ `repo_ref` (`apps/agents/definition.py`). The definition is not a database
  concept — `AgentSkill` is replaced wholesale on each
  publish so it mirrors the repo.
- Sharing = two instances pointing at the same repo; forking = pointing elsewhere.
  `definition_key()` normalises the URL (`.git`, scp-style, case, trailing slash, non-default
  ref) — a normalisation miss silently reports related agents as unrelated. `siblings()` is
  the one deliberately cross-tenant query and returns instances only, never their contents.
- **`Agent.slug` is globally unique** (`SlugField(unique=True)`): the slug is the agent's
  Slack slash command (`/hal`), which canopy registers in the Slack app itself
  (`apps/slack/commands.py`). Don't relax it to `UniqueConstraint(["workspace", "slug"])`.
  Because it is global, `POST /api/agents/` answers a non-member of an existing agent's
  workspace with 404, never 403 (`roles.md`).
- **Moving an agent is one operation** (`apps/agents/move.py`, `POST /api/agents/{slug}/move`;
  the upsert's `workspace` goes through it too). Several agent-scoped tables carry their own
  `workspace` FK, so changing `Agent.workspace` alone strands the agent's history in the old
  tenant. A table that gains a `workspace` FK and belongs to an agent must add a move
  participant (`move.register`; a product app registers from its `AppConfig.ready()`, as
  `apps/mail/apps.py` does) — otherwise moved agents leave those rows behind. People records,
  a person's grants and audit stay where they are, by design.

## Two principals: users and contacts

They are two **types**, not one shape with a flag. A contact has no membership, so one
arriving through the user lookup would be an *unspecified* permission — the NULL-means-allow
failure again.

### Users

- **Sign-in:** one page (`LOGIN_URL`, `templates/account/login.html`), two doors, one gate.
  **Google** OAuth via django-allauth, restricted to `AUTH_ALLOWED_EMAIL_DOMAIN`
  (`config/settings/base.py`; the deployed value is in `deploy/aws/canopy-web.cfn.yaml`).
  A new login domain also needs the Google consent screen to allow it. An allowlisted
  address counts only when Google marks it verified AND the account is a Google Workspace
  account of an allowlisted domain (its `hd` claim), so a consumer Google account made for
  an allowlisted address is refused; an agent's own Google account signs in as the agent's
  login, with its normal permissions (`apps/common/auth_adapter.py::CustomSocialAccountAdapter.pre_social_login`,
  [access.md](access.md) § Browser sign-in for an agent).
- **An allowlisted address signs in with Google only, never a password**
  (`apps/common/auth_domains.py::must_sign_in_with_google`: its domain is on
  `AUTH_ALLOWED_EMAIL_DOMAIN` — dimagi.com, dimagi-ai.com, dimagi-associate.com — and Google
  sign-in is configured). Why: when someone leaves, IT disables their Google Workspace
  account; a password, even behind a second factor, would keep working because the address
  still passes the allowlist. So: no password account from an invite (`refusal_for` →
  `USE_GOOGLE`); `/accounts/password/set/` and `/accounts/password/change/` answer 403
  (`password_auth.set_password`, `change_password`), and Settings → Security shows the password
  as not used (`/api/me/` `google_only`); a password sign-in is refused with a "Sign in with
  Google" page (`CustomAccountAdapter.pre_login`) — reached only with the right password, so an
  unknown address or a wrong password gets the form's usual error and the page tells nothing
  the domain does not; a password stored before the rule is kept, never deleted, and never
  opens a session; a password session opened before the rule is signed out on its next
  request, and a socket and the admin refuse it (`mfa_enforcement.is_refused_password_session`);
  no reset mail (`send_password_reset_mail`; the reset page answers the same). Off without
  Google sign-in (no door to send them to) and with an empty allowlist (dev). Bearer tokens
  and MCP are untouched — agents (hal@dimagi-ai.com) keep calling with their tokens. The same
  rule as ace-web.
- **Email + password** is for everyone else, held to the same gate on every sign-in —
  standing via `email_admitted_outside_domain`; never inactive, never an agent's login
  (`apps/common/auth_adapter.py::admits_password_sign_in`) — with its address proved by a
  code typed into the browser that asked (`ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED`).
  **A password is never enough:** a person who has a second factor — an authenticator app
  (allauth.mfa TOTP, with recovery codes) or a passkey from canopy's one passkey list
  (`apps/passkeys`, the same passkeys that confirm sensitive actions; allauth's own WebAuthn
  registry is off) — is challenged for it (`mfa_enforcement.PasswordSecondFactorStage`,
  answered on `apps/passkeys/mfa_views.py::authenticate`; never an emailed code, never a
  passkey as the whole sign-in), and
  `apps/common/mfa_enforcement.py::SecondFactorRequiredMiddleware` confines a password
  session that has none to enrolling one (the 2fa pages, plus exactly
  `/api/passkeys/register/begin` and `/finish`) and signing out — decided from how that
  session signed in (`session_needs_second_factor`), so a Google session is exempt, tokens
  are untouched, and a socket (`apps/realtime/channels_auth.py`) and the admin refuse an
  unfinished one. Removing the last factor of an account with a password — its app or its
  last passkey — is refused (`apps/passkeys/second_factor.py`). A reset proves the inbox only: it never signs in (`ACCOUNT_LOGIN_ON_PASSWORD_RESET`),
  answers the same for an unknown address, and goes only to an account that has a password
  and may use it.
- **A password account comes from an invite, never onto an existing account**
  (`apps/common/password_auth.py`): an invite's link opens signup for exactly its address,
  unless the address is allowlisted (sign in with Google; never a password) or already has an
  account (sign in, then add a password from Settings → Security). Adding a password needs a second factor
  first (`password_auth.set_password`); changing either re-authenticates, by password, factor
  or a fresh Google sign-in, never by email. **Sign-in recovery codes back up either factor**:
  a person whose only factor is a passkey may generate them too (`MFA_FORMS`,
  `second_factor.GenerateRecoveryCodesForm`, `CanopyMFAAdapter.is_mfa_enabled`) and answer
  the challenge with one, once each; deactivating the authenticator app keeps them while a
  passkey remains (`mfa_views.deactivate_totp`). They are never a factor alone — they satisfy
  neither enrolment nor the last-factor rule — and an unfinished session can neither make nor
  read them (`mfa_enforcement._REFUSED_PREFIXES`). **A locked-out person** is let back in by
  staff with the admin's **Reset two-step sign-in** (Users list; `apps/passkeys/admin.py`):
  it removes their authenticator app, recovery codes and every passkey
  (`second_factor.reset_second_factors`), each passkey by the same
  `services.remove_passkey` as the person's own delete, so its vault-key seal goes with it.
  The confirmation says what is lost — above all a vault key whose only seals were those
  passkeys, which nothing opens after — and the reset is recorded in the settings audit
  (`SettingChange`, operation `reset_second_factors`, via `admin`), the admin's history and
  the vault log. Their next password sign-in enrols anew.
- **Personal access tokens** (`apps/tokens/`) authenticate machine callers with
  `Authorization: Bearer <raw>`; `apps.tokens.middleware.BearerTokenAuthMiddleware` resolves
  them after `AuthenticationMiddleware` and before `LoginRequiredMiddleware`. An MCP OAuth
  access token is a `PersonalToken` too. A `DelegatedToken` (a host site acting for a
  visitor who has an account) resolves to a `User`; every surface applies that user's ACL.
  A token acts with exactly its person's role (`roles.md` → "A token can do whatever its
  person can").
- **`/admin/` has no login form:** it opens only to an active staff user's complete browser
  session (Google, or a password with its second factor), never a token or a token-minted
  session (`apps/common/admin_access.py`). The step-up passkey relying party is pinned to `canopy.dimagi.com`
  in production (`config/settings/production.py`; `PASSKEY_RP_ID` / `PASSKEY_ORIGINS`
  override), never the request's Host.
- **One resolver, and a prefix per kind.** REST, MCP and the WebSocket handshake all resolve a
  bearer with `apps/tokens/principal.py::resolve_bearer`. Tokens name their kind by prefix (each model's `PREFIX`, listed in
  `apps/tokens/principal.py`). A prefixed token is looked up in its own table only, and refused
  by a route that does not take its kind; a bare 43-character token (`principal.LEGACY_LENGTH`)
  resolves by trying each kind. `.gitleaks.toml` (`canopy-token`) and the transcript scrubber
  (`apps/session_sharing/redact.py`) recognise the prefixes: a new prefix goes into both.
- **What each kind may do is one table**, `apps/tokens/kinds.py`: every credential type a
  route records (`request.auth_credential["type"]`; none = `session`), what it reaches, whether
  it may mint another credential (a session or a PAT only, and not a login issued for one turn or
  machine, nor a session a token opened: `middleware.minting_refusal`), whether it is a turn speaking for
  its asker (a caller token or an act-as-you token: refused where only the person may act), and whether it may carry
  `X-Canopy-On-Behalf-Of` (a PAT). Ask the table (`kinds.speaks_for_a_turn(request)`,
  `kinds.kind_of(cred).may_mint`); `tests/test_token_kinds.py` fails a comparison against a
  kind's name written out anywhere else. A type the table does not know is never the person
  and never mints.
- **An agent's own login (`Agent.user`) is an account the agent IS** — its token signs in
  as that account — and it is ALWAYS the account at the agent's own email. canopy creates it
  when there is none, and links one nobody has ever signed in to; an account there that has
  signed in is linked only when its person accepts, in
  their browser behind a passkey step-up (`AgentLoginRequest`, `apps/agents/agent_login.py::decide_link`). Its stored token expires (`PAT_DEFAULT_TTL_DAYS`); an agent turn's caller token
  reads as its asker and never writes (`access.md` → "Whose authority an agent acts with").
- `POST /api/debug/mint-session/` (`apps/tokens/mint_session.py`) trades a PAT for a
  short-lived browser session (the macOS menubar's web view). A minted session is still a
  machine (`views_debug.is_machine`), and the MCP OAuth consent page refuses it, so a token
  cannot sign an MCP client in on its own.
- **Browser or machine** is one question, `views_debug.is_machine` (`stepup.is_browser` asks
  it): a machine is a request a token authenticated (`request.auth_method`, stamped by every
  bearer route in `apps/tokens/middleware.py`), an in-process MCP call, or a session minted
  from a token. An `Authorization` header alone proves nothing: a signed-in cookie user
  skips the token lookup, so a junk `Authorization: Bearer x` sent with a stolen cookie
  leaves `auth_method` unset and the request is still a browser, which every passkey
  step-up and browser-only route applies to. Never read the header to decide this.
- `apps/common/middleware.py::LoginRequiredMiddleware` is **default-deny** with an allowlist;
  the public surfaces and their two-halves rule are in `roles.md` → "The first tier has no
  account at all".

### Contacts

- `ContactToken` (`apps/tokens/models.py`) is its own model. `BearerTokenAuthMiddleware` sets
  `request.contact` and leaves the request **anonymous**, so `LoginRequiredMiddleware` refuses
  everything outside the one prefix opened to it.
- **`/api/contact/` is the entire contact surface** — one tuple entry in
  `apps/common/middleware.py`, not a per-view decision. The trailing slash is load-bearing:
  `/api/contacts/` is the tenant-admin list and must not match.
- `visible_session_q` (users) and `contact_session_q` (contacts) in
  `apps/canopy_sessions/access.py` are disjoint predicates.
- A host vouches for a visitor with a **signed assertion** (`apps/embedding/assertions.py`:
  asymmetric algorithms only, `aud` enforced, `exp` capped at `contract.ASSERTION_MAX_LIFETIME`, single-use `jti` failing closed).
  canopy holds only the host's public key. Arrival resolves to an account the person already
  has that is a member of the site's workspace, or to a contact — it never creates a user or a
  membership. **Don't add a shared-secret-plus-email route**; a signature is the only way a
  site speaks for somebody.
- The other direction — canopy calling the site's tools as the visitor — is the host grant
  chain: the host issues an ID-JAG at arrival, canopy redeems it (`apps/host_grants/host_grants.py`,
  stored DPoP-bound in `HostGrant`) and attaches it server-side in `site_tools`/`site_call`
  (`apps/host_grants/host_gateway.py`). No runner holds it; an expired grant is a refusal, never a
  fallback to the agent's credential. **A grant is one page's arrival, not the visitor's:** each
  arrival is its own `HostGrant` row, the token minted with it points at it, and a conversation
  reads through the grant of the page that last acted in it (a send, a page-state declaration —
  `canopy_sessions.services.note_host_grant`, read by `host_grants.grant_for(session=)`), so a
  host that holds a page's grant to what that page shows sees each tab's own. canopy's client identity is the CIMD served at
  `/oauth/client.json` + `/oauth/jwks.json` (`config/urls.py`). Contract: [`sdk/python/README.md` § Host grant contract v1](../../sdk/python/README.md#host-grant-contract-v1).
- Guarded by `tests/test_contact_surface_is_bounded.py`.

## Contacts (`apps/contacts/`): a person canopy knows who is not a member

- A `Contact` lets an agent remember an outside correspondent (email sender, Slack guest,
  widget visitor) and lets routing depend on who they are, without a `WorkspaceMembership`.
- **Recording a contact grants nothing** — not the workspace, not the agent. `promote_to_user`
  (`apps/contacts/services.py`) links a contact to a user and still grants no membership.
  Asserted by `tests/test_contacts.py`.
- Per-tenant by design: the same human known to two workspaces is two contacts; merging would
  leak one tenant's dealings into another.
- **Email identity is an assertion.** `From:` is forgeable, so `apps/contacts/email_auth.py`
  grades the receiver's `Authentication-Results` (`Contact.AUTH_*`: graded, not boolean).
  Only OUR receiver's header is read, selected by `authserv-id`; an unknown or
  absent one fails closed. `dmarc=pass` proves the domain, not the human.
- Grades are a high-water mark (a forwarded message must not downgrade a correspondent), with
  the latest grade kept beside it so a drop stays visible.
- Recorded best-effort from the email channel (`apps/harness/channels/email.py`) — mail
  is answered even when the bookkeeping fails.
- What agents learn about a person (`PersonFact`, HCP): `access-sessions-and-people.md` → "What agents know about
  a person".

## The rest of tenancy, by subject

- [tenancy-session-access-and-retention.md](tenancy-session-access-and-retention.md) — The chat-session ACL, artifact visibility and uploaded HTML, rolling sessions, content retention and a person deleting their own session's content.
- [tenancy-sensitive-conversations.md](tenancy-sensitive-conversations.md) — What makes a conversation sensitive (`apps/harness/sensitivity.py`), who may mark and read it, and what it changes.

