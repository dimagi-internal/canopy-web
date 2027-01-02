# Changelog — dimagi-canopy

The import name is `canopy_sdk` and does not change with the distribution name.

## 0.59.0 — 2027-01-01

**A product's own mail can have a button.**

- `ProductClient.send_mail` takes `html`, sent beside the text, which stays required. Laid-out text and https links only;
  anything else is refused with `bad_html`. A call without it is unchanged.

## 0.58.0 — 2026-12-30

**An agent task's caller gets what the agent said beside its result.**

- `AgentTasks.run` takes `on_notes`, called with the agent's `notes` when it left any; the task `get` and `wait` return
  carries them as `notes`.

## 0.57.0 — 2026-12-29

**A site can read what its visitors spent, to meter or charge them.**

- `canopy_sdk.host.usage`: `usage_summary` (totals, days, and the spend per person, agent, model, day or conversation) and
  `usage_records` (every record as it changes). Signed with the site's own key; only its own visitors are returned.
- `canopy_sdk.usage` is the wire, for a site that is not Python.

## 0.56.0 — 2026-12-27

**A product can send its own automatic mail.**

- `ProductClient.send_mail` sends one plain-text message to one person, from the address a canopy admin named for the
  product. The same idempotency key never sends twice.
- `ProductClient.mail_ready` says whether it is set up, and why not, without sending anything.

## 0.55.2 — 2026-12-26

**The error reporter leaves out Sentry's own log lines.**

- A failed Sentry upload, logged by `sentry_sdk` itself, is not counted as an error of the product.

## 0.55.1 — 2026-12-25

**`built_once` and a class's or module's own transaction no longer meet.**

- A fixture of wider scope that asks for `django_db_blocker` starts with no shared world open, and any opened over its
  rows is closed before it ends. They used to clash when a test using the world ran first.

## 0.55.0 — 2026-12-25

**A product can say which items of an area get used.**

- `ProductClient.report_week` takes `items` in an area: `{item key: {"opened": n, "stayed": n, "blocked": n}}`, for an area
  that is a list people pick from. Optional; reports without it are sent as before.

## 0.54.1 — 2026-12-25

**`built_once` fits more test files as they are.**

- A test that asks for a `@built_once` fixture needs no `django_db` mark of its own.
- An autouse fixture may ask for a `@built_once` fixture. It then runs after the world is built.

## 0.54.0 — 2026-12-25

**`canopy_sdk.testing.built_once`: database set-up built once per test file.**

- `@built_once` in place of `@pytest.fixture` on a fixture that makes rows: they are built once for the file, each test
  runs in its own savepoint over them, and gets its own copy of what the fixture returned. For a project's own suite
  (Django, pytest-django); nothing else in the SDK uses it. `configure()` takes a project's own arrangements.

## 0.53.0 — 2026-12-25

**`canopy_sdk.fetch` can be used for any guarded request.**

- `fetch.request(method, url, ...)` is public: one https request to an address that was checked, no redirects, bounded.
  `any_port=True` allows a port other than 443; `max_bytes=None` returns the status without reading the body.
- A host with several addresses is tried at the next one when the first does not answer, and every request names its
  client (`User-Agent: dimagi-canopy/<version>`).

## 0.52.2 — 2026-12-25

**A server that drips its answer can no longer hold a fetch open.**

- `canopy_sdk.fetch` bounded each read but not the answer, so a server sending a byte at a time could hold the caller far
  past `timeout`. A connected server now has twice `timeout` to answer in full.
- A host name or path that cannot be encoded is a `FetchError`, not a `UnicodeError`.

## 0.52.1 — 2026-12-25

**A stored agent's `config/agent.json` is completed by canopy.**

- `agent_definition.merged_paths()` includes `config/agent.json`, whose `email` and `google_account` canopy writes from the
  agent's own record. It must now be a JSON object, as `plugin.json` must.

## 0.52.0 — 2026-12-24

**In Django, a 5xx your code returned is counted at the view that answered.**

- A view that answers 503 without raising was counted as `LoggedError` in Django's own `log_message`, so every such answer
  of a product was one problem that named no view. It is now `HTTP503` at the view's function (plain, class-based, REST
  framework or django-ninja), with `request.request_id` when your middleware sets one.
- An exception your code caught, logged and turned into a 500 was counted twice. It is counted once, as the exception,
  when `request_id=` is given and `request.request_id` holds the same id.

## 0.51.1 — 2026-12-24

**A sleeping server's page no longer says who is holding it awake, or why it failed to start.**

- The waker's answers through the load balancer, which anybody can ask for, carry only what the waiting page reads:
  `state`, `ready`, `for_s` and `usual_s`. They also carried `held_by` (names of programs, hosts or people) and
  `problem`. A program that calls the function still gets everything.
- To have it, write the template again and update each waker's stack.

## 0.51.0 — 2026-12-23

**A server can sleep while nobody uses it and wake when somebody opens it.**

- `python -m canopy_sdk.ondemand wake-on-visit` writes a CloudFormation template that does this for one server that
  already exists: a stoppable EC2 instance, or an ECS service of 0 or 1 tasks. A visitor gets a "starting" page that
  takes them on when the server is ready. The server's own stack is not touched.
- `WakeOnVisit` lets a program wake it, ask its state, and hold it awake while work runs (`held(...)`).
- README § Wake on visit. Nothing else in `canopy_sdk.ondemand` changes.

## 0.50.0 — 2026-12-23

**A stored agent's definition may hold what a GitHub repository may.**

- `agent_definition.check_tree` allows code, executables, tests, hooks, MCP servers, subagents, commands, lockfiles and
  binary files. It refuses a settings file that would switch off canopy's own rails (`guard_rails`), every spelling of
  `.git`, `.gitmodules`, and a file that is also a directory (`path_conflict`).
- The limits are 10,000 files, 10 MB a file and 100 MB in all (they were 200, 256 KB and 2 MB).
- `merged_paths()` names the files an agent writes and canopy completes: `.claude-plugin/plugin.json`,
  `.claude/settings.json` and `.gitignore`. They are no longer in `generated_paths()`. `executable_paths()` is gone.
- The secret scan takes time in proportion to a file's length, and code that names a token is no longer taken for one.

## 0.49.0 — 2026-12-23

**An exception you say is expected is not counted because a library logged it.**

- A class in `ignore=` (or Django's 404, 403 and bad requests) was still counted, as `LoggedError`, when a framework
  wrote its own error line while handling it. Now only the product's own `logger.error` about one counts.

## 0.48.0 — 2026-12-23

**canopy being away no longer makes healthy products look stopped, and an installed copy can report.**

- After a report that did not arrive, the reporter tries again within 10 minutes (it waited up to an hour, longer than
  the 30 minutes after which canopy calls a product stopped). Worth taking for that alone.
- `errors.install(..., source="installed", packages=["my_tool"])` is for a copy on somebody's own machine: a CLI, a
  desktop app. It reports only when it has errors, and canopy never calls it stopped. `packages` says which installed
  packages are the product's own code rather than a library's.
- `ProductClient.send_areas` is the name of `propose_areas`, which still works: areas apply at once.
- The contract refuses a word that ends in a newline, and `null` for a field that may be left out.

## 0.47.0 — 2026-12-23

**canopy notices a background worker that died while the website is fine.**

- `errors.install(..., source="web" | "worker")` says what kind of process is reporting, and nothing more about it. In
  Django it is worked out from how the process was started (a web server, `celery ... worker`).
- `python -m uvicorn` and its like count as a server that keeps running, so they report with no errors too.
- Needs a canopy that knows the field: an older one refuses the whole report.

## 0.46.1 — 2026-12-22

- `ProductClient.propose_areas`: canopy applies a product's areas at once, and its answer lists what a person changed
  and canopy kept (`kept`). An area may say `kind: foundation`. No code change.

## 0.46.0 — 2026-12-22

**A product tells canopy which errors it has.**

- New `canopy_sdk.errors`: `install(client, release=…, root=…)` groups a process's errors and sends canopy a summary
  every few minutes: the class, the code path of the latest time (file, function, line), how often, first and last
  seen, the release and a request id. Never a message, a log line, a local variable, the request or a person. It covers
  web requests, background jobs and threads, and an error that was caught and logged. It never raises, never blocks, and
  waits quietly when canopy is away or does not take error reports.
- In Django: `canopy_sdk.django.errors.install("my-product", release=…)` from `AppConfig.ready`, and `manage.py
  canopy_test_error` to prove the connection.
- `ProductClient.report_errors`, and `errors.check_report`: the contract, checked by both halves.

## 0.45.0 — 2026-12-22

**A site calls Claude through canopy, with Anthropic's own SDK and no Anthropic key.**

- New `canopy_sdk.claude`: `anthropic.Anthropic(**claude.client_options(config))` (or `AsyncAnthropic`) talks to
  canopy's mirror of Anthropic's Messages API (`/api/sites/anthropic`), signing with the key the site already has.
  A canopy runner answers on its Claude subscription. Requests, answers, streams and errors are Anthropic's own;
  canopy's `docs/architecture/site-claude.md` lists what differs. A canopy superuser authorizes the site first.
- The wire, both halves: `access_token` / `verify_token`, `typ` `canopy-claude+jwt`, at most 15 minutes, reusable
  until it expires. The `anthropic` package is imported only when `SiteCredentials` is called.

## 0.44.0 — 2026-12-22

**A product's report says who used it, what its numbers mean and how whole the week is.**

- `ProductClient.report_week`: an area takes `by_actor` (`person`, `agent`: how much of its totals was people using it
  themselves and how much was agents); new `definitions` (what each metric counts, with a version to raise when the way
  of counting changes), `areas_version` (`manifest_version(manifest)`), `counted_at` (now, when not given) and
  `complete`. Nothing already sent changes meaning.
- canopy now replaces the WHOLE week a report names: an area left out of it loses its numbers for that week. Send every
  area each time, with its zeros.
- A signed request is also bound to its method and query (`method`, `query_sha256`). `verify_request(method=, query=)`
  checks them when present; `require_bound=True` refuses a request without them. canopy will require them: signing
  through `ProductClient` needs only this upgrade; a caller of `request_token` passes `method=` and `query=`.
- `ProductClient.usage` returns `metrics` (what each counts, whether it adds up) and `reports` (how each week was
  counted).

## 0.43.0 — 2026-12-21

**A product reports its area usage with the site key it already has.**

- New `canopy_sdk.products`: `ProductClient` (`report_week`, `propose_areas`, `areas`, `usage`) for canopy's product
  API (`/api/product/v1/`). It signs each request with a host site's own key (`ProductClient.from_host(config,
  product)`), so no new secret exists, or sends a product key (`key="cprk_..."`) for a product that is not a
  host site.
- The wire, both halves: `request_token` / `verify_request`, `typ` `canopy-product-request+jwt`, at most 60 s,
  single-use, bound to the URL and the exact body.

## 0.42.0 — 2026-12-11

**PS256 over RSA-4096: switching a party's algorithm is swapping its key.**

The crypto policy rules out Ed25519 and the NIST curves for keys we hold. Every JWS in the
contract now also accepts `PS256` (RSASSA-PSS, SHA-256, MGF1-SHA-256, 32-byte salt) over an RSA
key of at least 4096 bits, and the algorithm a party signs with follows from its configured key.

- `contract.GRANT_ALGORITHMS` and `ASSERTION_ALGORITHMS` include `PS256`. New:
  `TARGET_ALGORITHMS` (`PS256`), `LEGACY_ALGORITHMS` (`EdDSA`, `ES256`), `RSA_MIN_BITS` (4096),
  and `restrict_algorithms(base, accepted)`, the policy switch that turns a legacy algorithm off
  without a release (it only narrows; an unknown name is an error).
- `keys`: an RSA-4096 private key loads and signs `PS256`; RSA under 4096 bits is refused for
  signing, and a `PS256` signature is never verified by one (`public_key_for`, and every
  verifier that takes PEMs, via `too_weak_for`). `public_jwk` publishes RSA keys with their
  RFC 7638 thumbprint as `kid`; `contract.jwk_thumbprint` takes RSA JWKs.
  `generate_private_key()` now defaults to `PS256` (RSA-4096); pass `"EdDSA"` / `"ES256"` for
  a legacy key.
- `HostConfig.accepted_algorithms` (Django: `CANOPY_HOST["ACCEPTED_ALGORITHMS"]`, a list or a
  comma string): what the host accepts on everything canopy signs (client assertions, execution,
  subject and view statements, replies, DPoP proofs) and on its own ID-JAGs, also what its
  metadata advertises. Unset accepts all of `GRANT_ALGORITHMS`.
- `verify_dpop_proof(..., algorithms=)`: a software DPoP key may be RSA (`PS256`); a
  hardware-bound key stays ES256.
- Conformance: an RSA JWK of at least 4096 bits passes for a grant-signing host, with its `kid`
  checked as the thumbprint; a smaller one only for a site that signs visitor assertions alone.

Moving a host: deploy this version (it verifies both), set the new RSA-4096 key as the signing
key and the old public key in `RETIRED_KEYS`, then drop the retired key after the window.

## 0.41.1 — 2026-12-02

**An on-demand capability's broker can launch only the stack's instance type.**

- `ondemand-capability.cfn.yaml`: `RunTaggedInstancesFromThisLaunchTemplate` now also requires
  `ec2:InstanceType` to equal the stack's `InstanceType`. `RunInstances` may override a launch
  template's type, so before this a compromised consumer could launch any size (a GPU box) from
  the template. The SDK never overrides the type, so launches are unchanged. Redeploy a
  capability stack to pick it up.

## 0.41.0 — 2026-11-25

**A relay says when its site received the message.**

- `RelayClient.send(..., received_at=)` takes when the host stored the person's message (an
  aware `datetime` or epoch seconds) and sends it as `received_at`. canopy starts the turn's
  reply-latency trace there (`GET /api/harness/turns/{id}/latency`), so the wait it measures
  includes the host's own handling. Optional; a canopy that predates it ignores the field.

## 0.40.0 — 2026-11-23

**An ephemeral capability can run Windows machines.**

- `ondemand-capability.cfn.yaml` takes `Platform` (`linux`, the default, or `windows`). On
  `windows` the exec document's one step is `aws:runPowerShellScript` with the bash step's
  contract: decode the NUL-terminated argv, refuse an `argv[0]` off `ExecAllow` (exit 126),
  export `CANOPY_LEASE_ID`/`_IN`/`_OUT`, and run the argv verbatim (each argument quoted by the
  CommandLineToArgvW rules and started through .NET, since Windows PowerShell 5.1's `&` drops
  empty arguments and mangles quotes). Still ONE step, because the broker reads an invocation
  with no `PluginName`. A linux stack renders exactly the document it had, so updating it makes
  no new document version.

## 0.39.0 — 2026-11-23

**The site agents response has its own size cap.**

- `contract.MAX_SITE_AGENTS_BYTES = 64 * 1024` (the most `canopy_sdk.fetch` reads at all).
  `verify_site_agents` checks canopy's signed answer against it instead of `MAX_JWT_BYTES`.
  That answer has one entry per agent allowed on the site, and six agents outgrew 8 KB: a host
  then refused it as `malformed` ("not a compact JWS of acceptable size") and, once its cached
  copy expired, showed no agent at all.
- `jose.unverified_header(..., max_bytes=)` takes the cap; it defaults to `MAX_JWT_BYTES`, so
  visitor assertions, ID-JAGs, DPoP proofs and every other token keep the 8 KB cap.

## 0.38.0 — 2026-11-23

**A relay site declares its reply webhook in its signed `site.json`.**

- `site.json`'s `site` block takes optional `reply_url` (where canopy POSTs the agent's
  replies in the conversations the site relays, `canopy_sdk.host.replies`) and `reply_mode`
  (`final` | `stream`, `canopy_sdk.site.REPLY_MODES`). `SiteFacts.reply_url` / `reply_mode`
  read them back.
- Django hosts declare them from settings they already have: `CANOPY_HOST["REPLY_URL"]`
  (the `aud` `verify_reply` requires) and the new `CANOPY_HOST["REPLY_MODE"]`; a bad
  `REPLY_MODE` fails `canopy_host.E012`.
- canopy adopts a declared `reply_url` as the host site's reply webhook only when the
  document verifies against the site's registered keys, the URL is https, its origin is one of
  the site's registered origins and it passes canopy's outbound checks; a webhook a person set
  in canopy wins. Additive under contract v1.

## 0.37.0 — 2026-11-22

**A site may declare surfaces: parts of it that serve different people.**

- `site.json` takes an optional top-level `surfaces`: `{name: {sensitive, mcp_resource?,
  person_scheme?, title?}}` (`canopy_sdk.site.SURFACE_NAME`, at most `MAX_SURFACES`).
  `sensitive` is required on each. `SiteNeeds.surfaces` / `SiteNeeds.surface(name)` and
  `SiteSurface` read it back; `site_document(..., surfaces=)` builds it.
- Django hosts declare them with `CANOPY_HOST["SURFACES"]`, or `SITE_NEEDS` returning
  `"surfaces"`.
- An agent's host-site entry names the surface it serves (`surface:`). canopy lets a site's
  contact hold a conversation on a surface the site declares `sensitive: false`, and sends that
  contact's subject-bound tool calls (`canopy_sdk.host.verify_subject`) to the surface's
  `mcp_resource`, which is then the statement's `aud`. Additive under contract v1: a site with no
  surfaces is one surface, as before.
- `canopy_sdk.host.verify_subject(..., resource=)` checks a statement against a surface's
  `mcp_resource` (its `aud` and the proof's `htu`) instead of `HostConfig.resource`, so one host
  serves its pages' resource and a surface's from the same config.

## 0.36.1 — 2026-11-22

- The on-demand capability's backstop Lambda (`ondemand-capability.cfn.yaml`) runs on the
  `python3.13` runtime, matching the rest of canopy. Its inline handler is stdlib only; a
  stack picks the new runtime up on its next update.

## 0.36.0 — 2026-11-22

**Stored agents are git repositories canopy hosts.**

- `canopy_sdk.agent_definition`: `git_url(base_url, workspace, slug)` (the repository's address,
  `<base>/git/<workspace>/<slug>.git`) and `is_git_url(url, base_url)` (whether a clone's origin is
  one). Additive.

## 0.35.0 — 2026-11-21

**Stored agents: an agent whose definition canopy keeps, with no git repo.**

- `canopy_sdk.agent_definition`: `manifest_root(files)` (the sha256 of the canonical manifest,
  `[{"path","sha256","size","executable"}]` sorted by path, compact JSON with sorted keys),
  `manifest_entry`, `manifest_root_of_files`, and the file policy `check_tree(files, slug=,
  allow_generated=False) -> list[Problem]` (editable paths, server-generated paths, one executable,
  caps of 200 files / 256 KB a file / 2 MB in all, UTF-8 only, secret-shaped strings refused),
  `editable(path)`, `generated_paths(slug)`, `secret_kinds(text)`, `policy()`. Additive.

## 0.34.0 — 2026-11-21

**Reply push: canopy POSTs an agent's replies to a relay host.**

- `canopy_sdk.host.replies`: `verify_reply(token, *, config, audience=None, client_keys=None,
  replay_store=None) -> Reply` (`site`, `sub`, `session`, `turn`, `seq`, `text`, `ended`, `error`),
  `ReplyRefused`, and canopy's half, `sign_reply` (`typ: canopy-reply+jwt`, signed with canopy's
  client key, five minutes). The host treats `(turn, seq)` as its idempotency key.
- `HostConfig.reply_url` (`CANOPY_HOST["REPLY_URL"]`): the `aud` a reply must carry. Additive.

## 0.33.0 — 2026-11-21

**Context a host attests on one message.**

- `canopy_sdk.attested_context`: `sign_context(site_name, site_key, *, sub, session, format, body)`
  (`typ: canopy-context+jwt`, 60 s, single-use `jti`, `format` `markdown` | `json`, `body` at most
  16384 characters) and `verify_context`, canopy's check (`ContextError`; `mismatch` for another
  person's or conversation's context).
- `RelayClient.send(..., context={"format", "body"})` signs it and sends it as the send's `context`;
  `RelayClient.sign_context`. Additive.

## 0.32.0 — 2026-11-21

**Relay channels: a host site carries a person's conversation server-to-server.**

- `contract.CHANNEL_CLAIM` (`canopy_channel`, `^[a-z0-9_-]{1,32}$`), `contract.parse_channel_claim`
  and `contract.RELAY_ORIGIN` (`site_message`). A visitor assertion carrying the claim is a relay
  arrival: canopy records its turns as `relay:<site>:<channel>`, lets its sends name
  `site_message`, and always serves it as a contact.
- `sign_visitor_assertion(..., channel=, workspace=)` and `arrival_payload(..., channel=)`.
- `canopy_sdk.host.relay.RelayClient(config)`: `token_for`, `open_session`, `send`, `turn`,
  `messages`, over canopy's `/api/contact/` routes; `RelayError` carries canopy's refusal code
  (`rate_limited` when a person sends past canopy's per-contact budget). Additive; nothing
  existing changed.

## 0.31.0 — 2026-11-21

**Host tools bound to one subject: an agent asks you about ONE of your own people.**

- `canopy_sdk.host.verify_subject(request, *, config, client_keys=None, replay_store=None,
  method=None, rpc=None) -> Subject(site, sub, agent, turn, session, capability, claims)`:
  canopy's `Authorization: CanopySubject <jws>` (`typ: canopy-subject+jwt`, signed by its
  client key) with a DPoP proof carrying no `ath`, for a contact's turn on a
  `contact_scoped` entry. Raises `SubjectRefused`. Django: `canopy_sdk.django.execution.verify_subject`.
- canopy's half: `consumer.subject_statement`, `consumer.subject_authorization`;
  `contract.SUBJECT_AUTH_SCHEME`, `SUBJECT_TYP`, `SUBJECT_MAX_LIFETIME`, `SUBJECT_REQUIRED_CLAIMS`.
- `Execution.sub`: `Canopy-Execution` names the contact (`sub`) when the turn's initiator is
  one of the host's own contacts. Additive; nothing existing changed.

## 0.30.0 — 2026-11-21

**A host site is the system of record for the people it brings.**

- `canopy_sdk.contacts` (both halves) and `canopy_sdk.host.contacts`: `update_contacts(config,
  contacts)` keeps canopy's copy of your people current — each `{sub, display_name?,
  record_uri?, profile?, version}`, written only when `version` is newer — and
  `erase_contacts(config, subs)` makes canopy forget them. Both POST a JWS signed by the
  site key as the body (`application/jwt`) to `/api/sites/contacts[/erase]`.
- `site.json`'s `site` block gains `person_scheme` (the scheme of your records of people;
  `CANOPY_HOST["PERSON_SCHEME"]`) and `retention_days` (`RETENTION_DAYS`); `SiteFacts`
  carries both. System check `canopy_host.E012` refuses a bad value at startup.
- `canopy_sdk.fetch.post_bytes`. Additive; nothing existing changed.

## 0.29.2 — 2026-11-09

Comment wording only in a bundled CloudFormation template; no behaviour change.

## 0.29.1 — 2026-11-09

Comment and docstring wording only; no behaviour change.

## 0.29.0 — 2026-11-07

**Runner attestations: a host site learns which approved runner made a request.**

- `canopy_sdk.runner_attestations`: the shared contract for a runner to prove a request to a
  site (`bound_url`, `header_value` / `parse_header`, the `X-Canopy-Runner-Proof` header) and
  `request_attestation`, the site's signed ask to canopy (`POST /api/sites/runner-attestations`)
  for who holds the approved device key, and whether that runner serves the agent the
  request names. Additive; nothing existing changed.

## 0.28.0 — 2026-11-07

**`site.json` can say the site's name and what each scope means, in words.**

- New optional `title` (the site's display name) and `scope_labels` (`{scope: phrase}`), built
  by `site_document(title=, scope_labels=)`, returned by the Django `SITE_NEEDS` hook
  (`{"title": ..., "scope_labels": {...}}`) and read back as `SiteNeeds.title` /
  `SiteNeeds.scope_labels`. canopy's permission prompt prints them ("ACE needs your permission
  to interact with this page and data on <title>", one line per scope), beside the raw scope
  names, as what the site says its own scopes cover. Descriptive only: never enforced, and a
  site that publishes neither is as it was. Each is one short line (80 and 160 characters, at
  most 64 labels); anything else is a `malformed` document.

## 0.27.1 — 2026-11-06

**Words only: a "Connected site" is now a host site.**

- canopy-web renamed the sites it hosts agents on from "Connected sites" to "Host sites"
  (Settings › Host sites, `/w/<workspace>/settings/host-sites`). The README and docstrings
  say host site. No code, setting or wire name changed: `APP_NAME`, `site_agents`,
  `/api/sites/agents` and `AgentCapability` are as they were.

## 0.27.0 — 2026-11-03

**Removed: `AgentCapability.callers`.**

- canopy retired per-capability `callers` (and `role`) from the agent interface; who may use
  a capability is the agent's access list. The site-agents listing never carried the key,
  so the field was always `()`. Code that read `capability.callers` or passed `callers=` to
  `AgentCapability` must drop it.

## 0.26.0 — 2026-10-28

**Site sign-offs on the site's own page: approve with a passkey without leaving it.**

- `{% canopy_sign_off asked.id then=collect_url %}` (`{% load canopy_host %}`): opens
  canopy's passkey dialog over the page (the widget's `canopy.signOff`, framed by canopy
  at `/embed/sign-off`; no launcher, no chat). When the person decides, the browser POSTs
  `sign_off` and `state` to `then`, where the host reads and checks the approval itself
  with `sign_offs.status` + `sign_offs.verify`; the page is never given the approval.
  Put away undecided, the page stays, and any `data-canopy-sign-off-open` element reopens
  it. With no id it only defines `window.canopySignOff(id) -> Promise<{id, state}>`.
- `canopy_sdk.django.pages.sign_off_context`: what the tag renders. The frame mints its
  token at the panel's own endpoint (`TOKEN_URL`), with no page and so no page scopes.
- Needs a canopy with `/embed/sign-off` and `/api/embed/sign-offs/`; on an older one
  the dialog fails to load, and `approve_url` (the full-page trip) still works.

## 0.25.0 — 2026-10-27

**Agent tasks: call a canopy agent inline and get a schema-validated result back.**

- `canopy_sdk.agent_tasks.AgentTasks(base_url, token)`: `create(agent, name, input,
  output_schema, ...)`, `get(id, wait_s=0)` (the server's 0–20 s long-poll), `wait(id,
  timeout_s)`, `cancel(id)`, and `run(...)`, which returns the result or raises
  `AgentTaskFailed` (failed or cancelled) / `AgentTaskTimeout`. Refusals are
  `AgentTaskError` with the HTTP `status`, its `detail` and, for a refused result, its
  `errors`. A plain script with a canopy PAT is enough; `workspace=` routes through
  `/api/w/<slug>/`, `transport=` replaces the https client.
- Exported as `canopy_sdk.AgentTasks`.
- Needs a canopy with `POST /api/agent-tasks/`; an older one answers 404.

## 0.24.0 — 2026-10-27

**Site sign-offs: a site asks canopy for a person's passkey approval of one action.**

- `canopy_sdk.sign_offs`: `request_sign_off` (the site asks, signed with its own key, and
  gets the `approve_url` to send the approver to), `fetch_status` (reads one request,
  approval included), and `verify_approval` (checks canopy's signed approval: canopy's
  client key, this site, the action, the pending action's `site_ref`, a passkey step-up,
  optionally the subject). canopy's half is `verify_request` and `sign_approval`.
- `canopy_sdk.django.sign_offs`: `request`, `status` and `verify` from `CANOPY_HOST`. The
  host spends the approval's `jti` itself, in the transaction that acts on it.
- Needs a canopy with `POST /api/sites/sign-offs`; an older one answers 404 (`refused`).

## 0.23.0 — 2026-10-26

**An act-as-you permission lasts 30 minutes, and the panel asks for one only after the person sends.**

- `contract.ACCESS_TOKEN_MAX_LIFETIME` is 1800 (was 900): a host access token lives at
  most 30 minutes. `HostConfig.access_token_ttl` defaults to it, so an SDK host issues
  30-minute tokens unless configured lower. A canopy older than this clamps them to 15
  minutes, which still works; upgrade canopy first to get the full half hour.
- `canopy_sdk.django`'s `panel_token` issues an ID-JAG only when the mint's JSON body is
  `{"grant": true}`. canopy's panel sends that once the person has sent a message in it
  (and while that tab stays open after), never on page load, so the agent acts as the
  person only after they used the panel. A mint with `{}` (or no body) gets a token and
  no grant, whatever the page. **Behaviour change** for a host on this view: no grants
  until canopy's widget sends the flag (canopy-web serves `widget.js`, so it does once
  canopy is deployed). A host with its own token endpoint should do the same.

## 0.22.1 — 2026-10-24

**The panel tells its page which conversation is open, and opens one by id.**

- `canopy_host/panel.html` passes the widget's `onSession` (canopy-web's embedding guide
  §5e): the conversation open in the panel, `{id, resource, private}` or `null`, is kept
  for `canopyHost.session()` and announced as a `canopy:session` event on `document`.
  Never its title or words — a pointer, for a page that keeps conversations (`resource`
  is where it began, as canopy recorded it).
- `canopyHost.openSession(id)` opens the panel on a conversation by its canopy id; canopy
  reads it as the visitor, so its session ACL decides. Returns false on a widget older
  than the call.

## 0.22.0 — 2026-10-23

**A kept link is `<scheme>://<id>` and nothing more; the request digest is unambiguous.**

- `validate_link` keeps a link only when its URI is `<scheme>://` and a url-safe id
  (`resources.id_of`: `A–Z a–z 0–9 _ -`, no path, query or fragment; at most
  `MAX_ID_LENGTH`, 64) and its `mimeType` is one of `resources.MIME_TYPES`
  (`application/json`, `application/pdf`, `image/jpeg`, `image/png`, `text/csv`,
  `text/markdown`, `text/plain`). `resource_link(...)` raises on anything else. **Breaking**
  for a host whose result URIs have a path or query: give each result an opaque id.
- `schemes` may be `{scheme: id length}`: the id must then be exactly that long.
- `site.json`: new optional `site.resource_id_lengths` (`{"labs-result": 24}`), from
  `CANOPY_HOST["RESOURCE_ID_LENGTHS"]`; `SiteFacts.resource_id_lengths` and
  `SiteFacts.resource_policy()`. Each length is 16–64 (`resources.check_id_length`) and
  names a declared scheme; a bad entry fails `canopy_host.E011`. A canopy on 0.21 or older
  reads a document carrying the new key as malformed, so canopy upgrades first.
- `contract.rpc_digest`: a `resources/read` URI's query is decoded, sorted and re-encoded
  (`urlencode`) instead of joined decoded, so `%26` and `&` no longer hash the same; a
  non-UTF-8 escape stays distinct, and a lone surrogate (in a URI or a tool's arguments)
  is hashed instead of raising. `tools/call` digests are unchanged.
- `contract.rpc_matches(claimed, method, params)`: what `host.verify_execution` and
  `host.verify_view` now check. **For one deploy window** it also accepts the pre-0.22
  `resources/read` form, so a 0.22 host verifies a canopy that has not upgraded, and a
  0.21 host verifies an upgraded canopy for every URI whose query needs no escaping (every
  Labs read). The old form is dropped in 0.23.

## 0.21.0 — 2026-10-23

**What canopy keeps of a `resource_link` is an address, and only that.** In a sensitive
conversation the link is the one thing canopy keeps of a tool's result, in plaintext, so it
can no longer double as a place to put data.

- `resources.MAX_URI_LENGTH` 2048 → **256**; `resources.MAX_LINKS` 20 → **10**.
- `validate_link` / `validate_links` keep `{type, uri, name, mimeType}` and **never
  `description`** (nor `_meta`, `annotations`). New `keep_name=False` keeps the URI's
  scheme as `name` instead of the host's words (canopy uses it for a sensitive
  conversation). `resource_link(..., description=)` still returns the description to the
  model; canopy does not keep it.
- Django: a system check, `canopy_host.E011`, fails startup on a
  `CANOPY_HOST["RESOURCE_SCHEMES"]` entry `check_scheme` refuses — one bad scheme made the
  whole signed `site.json` malformed, and canopy then read none of the site's facts.

## 0.20.0 — 2026-10-23

**`Canopy-View`: canopy's positive word that a request is the person's own View.** A host
that gives a person's MCP Apps View more than an agent (Connect Labs: the rows of a
sensitive result) must decide it on a signed statement, never on a missing
`Canopy-Execution` — anything that makes canopy issue a delegated request without a
statement would otherwise read as the person.

- `contract.VIEW_HEADER` (`Canopy-View`), `VIEW_TYP` (`canopy-view+jwt`), `VIEW_ACTOR`
  (`"view"`), `VIEW_MAX_LIFETIME` (60s), `VIEW_REQUIRED_CLAIMS`.
- `consumer.view_statement(key, client_id, audience, *, subject, uri, session, jkt,
  access_token, viewer="", agent="")` — canopy's half: `actor: "view"`, bound to the person
  (`sub`, the host's id for them), the resource (`uri`), the conversation (`session`), the
  DPoP key (`cnf.jkt`) and the access token (`ath`, required); 60s, single-use `jti`.
- `canopy_sdk.host.verify_view(request, *, config, client_keys, replay_store, uri,
  subject)` → `View`, or `ViewRefused` (`no_statement`, `agent_call` — a request that also
  carries `Canopy-Execution` —, `bad_typ`, `bad_signature`, `bad_audience`, `bad_issuer`,
  `bad_actor`, `expired`, `too_long`, `unbound`, `wrong_person`, `wrong_resource`,
  `replayed`, ...). `same_resource(stated, actual)` compares scheme, authority and path
  (a page of a result is the result). Django: `canopy_sdk.django.execution.verify_view`.
- **Both statements bind the JSON-RPC request they ride** (`rpc` claim,
  `contract.rpc_digest(method, params)`: the method plus, for `tools/call`, the tool name
  and arguments, for `resources/read` the URI with its query sorted; `_meta` and `id` are
  not part of it). `execution_statement(..., rpc=)` / `view_statement(..., rpc=)` sign it;
  `verify_execution(..., rpc=(method, params))` / `verify_view(..., rpc=...)` refuse a
  statement for another request (`wrong_request`), or one with no `rpc` when the host asks.
  Helpers: `contract.rpc_digest_of_body`, `contract.rpc_of_body`. A host that does not pass
  `rpc` sees no change.
- Unchanged: 0.19.0's migration `canopy_host.0003_drop_artifact` still drops the
  `canopy_host_artifact` table on a host that upgrades from 0.18.x.

## 0.19.0 — 2026-10-23

**Breaking: kept results moved out of the SDK; a host keeps its own MCP results; the SDK
only declares link schemes and relays updates.** Keeping a tool's result is the host's
MCP business, not canopy's: a host returns facts plus a standard MCP `resource_link` to a
result it keeps, and answers `resources/read` on its own scheme (README, "Host-held
results").

- Removed: `canopy_sdk.host.artifacts` (`Artifacts`, `ArtifactRefused`,
  `MemoryArtifactStore`, `ArtifactStore`, `current_subject`, `summarize_rows`, the
  module-level helpers); `canopy_sdk.django.artifacts` (`save`, `read`,
  `resource_handler`, `template`, `mount_fastmcp`, `update`, `notify_updated`, `sweep`,
  `DjangoArtifactStore`); `manage.py canopy_artifacts_sweep`; the `Artifact` model; the
  `CANOPY_HOST["ARTIFACTS"]` settings (now ignored).
- Migration `canopy_host.0003_drop_artifact` drops the `canopy_host_artifact` table. Its
  rows were 24-hour results, so nothing is carried over.
- Kept: `CANOPY_HOST["RESOURCE_SCHEMES"]` is now the only source of `site.json`'s
  `site.resource_schemes` (no longer derived from `ARTIFACTS["SCHEME"]`), and
  `canopy_sdk.resources` (`resource_link`, `check_scheme`, `notify_updated` — the signed
  "resources updated" POST to canopy — and canopy's checks) is unchanged.

## 0.18.0 — 2026-10-23

**Host-held results** (spec `2026-10-23-host-held-results-design`): a tool returns facts
for the model plus an MCP `resource_link` to an artifact the host keeps; canopy carries the
link, never the data, and the person's View and the agent read it back as themselves.
Additive: nothing a 0.17 host calls changes shape.

- **`canopy_sdk.host.artifacts`**: `Artifacts(store, scheme=, ttl=, may_read=, on_read=,
  notify=)` — `save(owner, kind, payload, *, tool_call_id, ttl, scheme, name, description)`
  → a `resource_link` dict; `read(uri, reader)` → `Artifact` or `ArtifactRefused`
  (`bad_uri`, `not_found`, `expired`, `forbidden`); `contents(uri, reader)` → the MCP
  `resources/read` contents (JSON text, `_meta["canopy/artifact"]`, a table paged by
  `?page=&page_size=`); `update(uri, payload)` (calls `notify`); `sweep()`; `template()`.
  `MemoryArtifactStore`, the `ArtifactStore` protocol, `current_subject()` (the
  `DPoPGate`'s delegated principal), `summarize_rows(columns, rows, sample=5)`, and
  module-level `configure` / `save` / `read` / `contents` / `sweep`.
- **`canopy_sdk.resources`**: the link (`resource_link`, `validate_link(s)`, `check_scheme`,
  `RESERVED_SCHEMES`, bounds) and "it changed" (`updated_notification`,
  `verify_updated_notification`, `notify_updated`, `UPDATED_PATH` =
  `/api/sites/resources-updated`, typ `canopy-resources-updated+jwt`).
- **`site.json`**: the `site` block gains `resource_schemes` (`SiteFacts.resource_schemes`).
  canopy keeps a host's links only under a scheme it declares there, reading it live.
- **Django**: model `Artifact` + migration `canopy_host.0002_artifact` (table
  `canopy_host_artifact`); `canopy_sdk.django.artifacts` (`save`, `read`,
  `resource_handler`, `template`, `mount_fastmcp`, `update`, `notify_updated`, `sweep`,
  `DjangoArtifactStore`); `manage.py canopy_artifacts_sweep`; settings
  `CANOPY_HOST["ARTIFACTS"]` (`SCHEME`, `TTL`, `MAY_READ`, `ON_READ`, `READER`, `NOTIFY`,
  `EXTRA_SCHEMES`, `MIME_TYPE`) and `CANOPY_HOST["RESOURCE_SCHEMES"]`; `canopy/site.json`
  declares them.

## 0.17.0 — 2026-10-23

**Breaking: real data → sensitive data in `site.json`.** A site's concept is "this agent
may work with my sensitive data" — the vocabulary canopy uses everywhere else (a sensitive
conversation, a capability that handles sensitive data, a sensitive-data runner). canopy
reads only the new names; a host must move in lockstep.

- Wire (`site.json`): `real_data` → `sensitive_data` (still `{"requires": {"handles_sensitive",
  "runner_flag"}}`), and `uses.real_data_agents` → `uses.sensitive_data_agents`.
- `canopy_sdk.site.site_document(..., real_data=...)` → `site_document(..., sensitive_data=...)`.
- `SiteNeeds.real_data_requires` → `SiteNeeds.sensitive_data_requires`;
  `SiteNeeds.uses_real_data_agents` → `SiteNeeds.uses_sensitive_data_agents`.
- Django: the `CANOPY_HOST["SITE_NEEDS"]` hook returns `{"sensitive_data": {...},
  "uses": {"agents": [...], "sensitive_data_agents": [...], ...}}`; `views.site_document`
  reads `needs["sensitive_data"]`.
- The `pages` part of `site.json` is informational for canopy: it shows it, but never
  enforces it or tells an agent. Agents declare only `sites:` and `data: sensitive`; the
  host enforces its own page scopes.

## 0.16.0 — 2026-10-23

A host is set up from what it already knows, names its canopy tenant directly, and can
say why canopy showed it nothing. Additive: nothing a 0.15 host calls changes shape.

- **`CANOPY_HOST["WORKSPACE"]`** (`HostConfig.workspace`): the canopy workspace slug the
  Connected site is registered in. When set, the SDK signs it as the new claim
  `canopy_workspace` (`contract.WORKSPACE_CLAIM`, `contract.parse_workspace_claim`) into
  every visitor assertion and site agents request, and canopy selects the site's
  registration by it — so deleting or moving the agent in `AGENT_SLUG` no longer leaves
  the site unresolvable. `AGENT_SLUG` keeps working (and keeps its other jobs); with both,
  canopy refuses a disagreement with `workspace_mismatch`. The site agents request sends
  the workspace alone when it is set.
- **`canopy_sdk.site_agents`**: `request_assertion(..., workspace="")` and
  `fetch_site_agents(..., workspace="")`. A refusal canopy answered is no longer
  `unreachable`: `SiteAgentsError.code` is canopy's own code (`unknown_issuer`,
  `ambiguous_issuer`, `workspace_mismatch`, `bad_signature`, `rate_limited`…, or `refused`
  when it named none) and `SiteAgentsError.status` its HTTP status; `unreachable` means
  canopy could not be reached. `SiteAgentsError.as_dict()` / `from_dict()`.
- **Links in the answer**: `SiteAgents.site_settings_url` (this site's page in canopy,
  the wire's `site.settings_url`) and `SiteAgent.problem_links` — `AgentProblem(text, url)`,
  each problem with the URL of the page that fixes it (wire `problem_links: [{text, url}]`,
  beside the unchanged `problems` sentences). Both empty from an older canopy.
- **`canopy_sdk.django.site_agents`**: `last_error() -> SiteAgentsError | None` — the last
  refresh's failure (`not_configured` at once for an unusable `CANOPY_HOST`), kept in the
  host's cache and cleared by the next success. `refresh()` is a host view's "re-read now":
  it bypasses the cache and the retry pause, raises `SiteAgentsError` (including
  `not_configured`, no longer `HostNotConfigured`), and records the failure. The cache key
  now includes the tenant selector (`WORKSPACE` / `AGENT_SLUG`), so changing it takes
  effect on the next read.
- **`canopy_sdk.site`**: an optional `site` block — `{"origins", "jwks_url", "issuer",
  "mcp_resource"}` — in `site_document(..., site=...)`, read back as `SiteNeeds.site`
  (`SiteFacts`, or None). `WELL_KNOWN_PATH = "/.well-known/canopy-site.json"`.
- **`canopy/site.json`** fills the `site` block from the host's settings: `ORIGINS`
  (default: the origin of `ISSUER`, else of the request), `JWKS_URL` (default: the SDK's
  `jwks.json` route), `ISSUER` and `RESOURCE` while the grant is on. canopy's Connected
  sites page adopts them on its owner's confirm ("Fill from the site"); mount
  `views.site_document` at `/.well-known/canopy-site.json` so the site's address alone
  finds it.
- `canopy_sdk.fetch.FetchError` carries `status` and `detail` when the server answered.

## 0.15.0 — 2026-10-22

**Breaking.** The sensitive-data vocabulary replaces ZDR / PHI (spec
`2026-10-22-sensitive-data-agents-design`). "ZDR" now names only the zero-data-retention
API key a sensitive-data runner uses; the runner is a sensitive-data runner, and the
capability handles sensitive data. No aliases: the old names and tokens are gone, and a
host must move with a canopy-web that speaks the new ones.

- The runner flag / runner requirement token `zdr` → `sensitive_data`
  (`contract.RUNNER_FLAGS == {"sensitive_data"}`); `runner_posture.data_mode` `zdr` →
  `sensitive_data`.
- `canopy_sdk.host.execution`: `ZDR` → `SENSITIVE_DATA`, `PHI` → `SENSITIVE`;
  `Execution.phi_clearance` → `Execution.sensitive_clearance(agents=, require=("sensitive_data",))`;
  the `declaration`'s `data` `phi` → `sensitive` (the interface setting `data: sensitive`).
- `canopy_sdk.site_agents`: `SiteAgent.phi_safe` → `handles_sensitive`; `AgentCapability.phi_safe`,
  `phi_set_by`, `phi_set_at` → `handles_sensitive`, `sensitive_set_by`, `sensitive_set_at`, and
  the same keys on the wire.
- `canopy_sdk.site`: `real_data.requires` keys `{"phi_safe", "runner_flag"}` →
  `{"handles_sensitive", "runner_flag"}`; `runner_flag` is `sensitive_data`.
- Hosts: `RUNNER_REQUIREMENTS` / `runner_requirements=["zdr"]` → `["sensitive_data"]`.

## 0.14.0 — 2026-10-22

The site agents API: canopy tells a connected site, signed, which agents it may show
and on what terms, and the site publishes what it needs back (connect-labs spec
`2026-10-22-canopy-site-agents-api-design` §1–2). No new secrets: the site asks with
its own signing key, canopy answers with its client (`Canopy-Execution`) key.

- **`canopy_sdk.site_agents`.** `fetch_site_agents(canopy_url, site_name, site_key, canopy_keys, *,
  client_id=None, agent="")` → `SiteAgents` (`version`, `site_name`, `tenant`, `runner_flags`,
  `agents`, `agent(slug)`, `stale`, `age`), with `SiteAgent` (`capabilities`,
  `phi_safe`, `flags_available`, `ready_with` / `ready_with_flag`, `ready`, `problems`)
  and `AgentCapability` (`phi_safe`, `phi_set_by`, `phi_set_at`); `SiteAgentsError(code)`
  otherwise. Also `request_assertion` and `verify_site_agents`, and canopy's `verify_request`,
  `sign_site_agents`, `content_version`. `typ` `canopy-site-agents-request+jwt` / `canopy-site-agents+jwt`.
- **`canopy_sdk.django.site_agents.current()`**: cached in the host's cache for 5 minutes,
  refreshed on a miss; a failed refresh serves the last good response marked `stale=True`
  for up to 24 hours (retried at most once a minute), then `None` — show no agent.
- **`canopy/site.json`** (`views.site_document`, in `canopy_sdk.django.urls`): the
  host's `PAGE_SCOPES` (titled by `PAGE_TITLES`) plus `SITE_NEEDS()` (`real_data`,
  `uses`, `titles`), signed with the host key, `typ` `canopy-site+jwt`.
  `canopy_sdk.site` holds both halves (`site_document`, `sign_site_document`,
  `verify_site_document` → `SiteNeeds`, `site_document_url`).
- `canopy_sdk.fetch.get_text` — the pinned, bounded GET for a compact JWS; a refusal's
  RFC 7807 `detail` is carried in the `FetchError`.

Needs a canopy-web that serves `GET /api/sites/agents`; until then `current()` is
`None`.

## 0.13.0 — 2026-10-22

`Canopy-Execution` no longer pins a commit: PHI-safe is an interface setting
(`data: phi`) and the agent runs its current code.

- `Execution.phi_clearance` drops the commit check (`sha_mismatch` is gone). The
  `declaration` claim is `{data, capability, declared_by, declared_at}` — who last
  published the interface holding the setting, and when.
- `Execution.agent_sha` stays, always `""` from a current canopy, so a host that logs
  it keeps working; it is no longer stated.

A host on 0.12 refuses every call with `sha_mismatch` once canopy stops stating a
commit: upgrade before relying on real data.

## 0.12.0 — 2026-10-22

`Canopy-Execution`: canopy vouches for each call an agent's turn makes to a host, and the
host can verify it (spec `2026-10-22-phi-agents-on-zdr-runners` §6).

- **Host:** `canopy_sdk.host.verify_execution(request, *, config, client_keys, replay_store)`
  → `Execution` (agent, `agent_sha`, the PHI-safe `declaration`, `runner` with its flags in
  force and who declared them, `runner_posture`, `requirements`, `turn`, `session`), or
  `ExecutionRefused(code)`. Checks canopy's client-key signature and `typ`, `iss`, `aud` (your
  MCP resource), a ≤ 60s life, a single-use `jti`, `cnf.jkt` against the DPoP key proved on the
  request (`presented_dpop_jkt` by default) and `ath` against its access token.
- `Execution.phi_clearance(agents=, require=("zdr",))` — `None` when real data may be released,
  else the refusal: `agent_not_allowed`, `undeclared`, `sha_mismatch`, `runner_flags`,
  `runner_posture`, `requirements`.
- **Django:** `canopy_sdk.django.execution.verify_execution(request)`, wired to `CANOPY_HOST`,
  the jti table and a cached key resolver.
- **canopy's half:** `consumer.execution_statement(...)`; `contract.EXECUTION_HEADER`,
  `EXECUTION_TYP`, `EXECUTION_MAX_LIFETIME`, `EXECUTION_REQUIRED_CLAIMS`.

Needs a canopy-web whose gateway sends the header; until then `verify_execution` refuses
with `no_statement`, so a host that requires it fails closed.

## 0.11.0 — 2026-10-22

A page chooses its own agent and runner requirements; the panel passes more options through.

- **Per-page agent.** `panel_context(request, ..., agent="labsdata", runner_requirements=["zdr"])`
  (and `{% canopy_panel agent=... runner_requirements=... %}`) signs the page's choice into its page
  token. The mint signs it into the visitor assertion as the new `canopy_agent` claim
  (`contract.AGENT_CLAIM`), and canopy binds the token — and the host grant it redeems — to that
  agent. `AGENT_SLUG` stays the default for every other page, unbound.
- **Per-page runner requirements** add to `RUNNER_REQUIREMENTS`; a page can raise the floor, never
  lower it. `sign_visitor_assertion(..., agent=, runner_requirements=)`,
  `arrival_payload(..., bind_agent=True, runner_requirements=)`.
- **Key mode:** `CANOPY_HOST["PAGE_AGENTS"] = {key: {"agent": ..., "runner_requirements": [...]}}`;
  `panel_context(agent=...)` raises there, since a browser-named page cannot be signed.
- `PageRegistry.page(value, user_id)` / `PageTokens.read(...)` return a `Page` (scopes, agent,
  runner requirements); `django.conf.page_for(value, user)`. `scopes_for` / `page_scopes` unchanged.
- **Panel options pass through:** `PANEL` (and a per-render `panel_context(..., panel={...})`, merged
  key by key) now carries `width`, `open`, `target` (inline mode), `expandable` and
  `initial_display` to the widget. Unknown `panel=` keys raise.

Needs a canopy-web that understands `canopy_agent` to bind; an older canopy ignores the claim and
serves the token unbound.

## 0.10.0 — 2026-10-15

Ships `canopy-runtime` 0.3.0 at this tag: the capability manifest schema gains `kind: pool`.

- **`kind: pool`** (canopy-web#1509): a capability that leases a NAMED SLOT instead of a machine.
  `slots` is required (1–50 unique names); `aws`, `exec` and `params` are refused. Concurrency is
  the slot count. The broker hands each lease one free slot (`params.slot`, `ready_info.slot`) or
  queues it; the database refuses two live leases on one slot. First user: ACE's `test-worker`
  pool of Connect test workers (dimagi-internal/ace#2955).
- `canopy-runtime publish-capabilities` omits null fields, so `ec2-ephemeral` manifests publish
  unchanged to a broker that predates pools.

## 0.9.0 — 2026-10-14

`canopy_sdk.ondemand`, ephemeral capabilities: the stack guards itself, independent of the broker.

- **The instance role no longer carries `AmazonSSMManagedInstanceCore`** in ephemeral mode. That
  policy grants `ssm:GetParameter(s)` on `*`, so with the default `aws/ssm` key any process on a
  lease machine could decrypt every SecureString parameter in the account. The role now carries
  exactly what the SSM agent needs (registration, Run Command, Session Manager, associations,
  inventory) and an explicit Deny on `ssm:GetParameter*`. Persistent mode is unchanged (the
  render-equality test against 0.7.2 still holds).
- **Per-machine object prefixes.** Each instance reads and writes only `vm/${aws:userid}/*`; a
  lease's `in/`, `out/` and `exec/` live under `vm/<InstanceRoleId>:<instance-id>/lease/<lease-id>/`.
  The `leases/*` grants are gone, so no machine can read another lease's inputs or overwrite its
  results. New output `LeaseObjectScope: instance` tells the broker.
- **An exec document** (`ExecDocument`, output `ExecDocumentName`), the only document
  `BrokerPolicy` may send (no more `AWS-RunShellScript`): it takes the argv base64-encoded, NUL
  per argument, and runs it only if argv[0] is on the new `ExecAllow` parameter. Every parameter
  is pattern-restricted, so no argument is ever script text. `ExecAllow` is required in
  ephemeral mode.
- **A lifetime backstop** (`BackstopFunction`): a stack-owned Lambda, every 5 minutes, terminates
  any instance tagged with the stack's capability and owner older than the new
  `MaxInstanceLifetimeSeconds` (default 16200 = 4 h + 30 min). Its role can describe instances and
  terminate only those. Outputs `MaxInstanceLifetimeSeconds`, `BackstopFunctionName`.
- `send_command(..., document_name=, parameters=, document_version=)` and
  `EphemeralInstance.run_document_async(...)`: send a named document with its own parameters.
- `TAG_BROKER` (`canopy:broker`): the broker's deployment id, which canopy-web now tags on every
  launch (`launch(tags=...)` already took extra tags); `BrokerPolicy` allows it.

- **Root-volume performance parameters** (both modes; empty or `0` = unset, which is the old
  behaviour): `RootVolumeIops` (gp3, 3000–80000), `RootVolumeThroughput` (gp3 MiB/s, 125–2000)
  and `RootVolumeInitializationRate` (EBS Provisioned Rate for Volume Initialization, MiB/s,
  100–300 — how fast a fresh volume pulls the AMI's snapshot blocks instead of hydrating them
  lazily on first read). An ephemeral machine starts from a cold volume on every lease; on the
  Android emulator image `300` / `500` / `6000` cut `boot_completed` from ~50 s to ~37 s.
  Setting any of them on a persistent stack edits the launch template, which replaces its
  instance.
- **`EphemeralInstance.launch()` defaults to the launch template's `$Latest` version**, not
  `$Default`. A stack update adds a version, and `$Default` (which a template cannot set) need not
  follow it — a launch could keep using the stack's first version and silently ignore an update.
  Only the stack writes versions (`BrokerPolicy` cannot), so `$Latest` is what it last deployed.

Upgrading an ephemeral stack needs `ExecAllow=<the manifest's exec.allow, comma-separated>`.
Update it while no lease is live: a lease running under the old layout loses its `leases/`
grants the moment the stack updates.

## 0.8.1 — 2026-10-14

`BrokerPolicy` may read the launch template's AMI parameter (`ssm:GetParameter(s)` on
`/canopy/capabilities/<Owner>/<Capability>/ami`): EC2 resolves `resolve:ssm:` as the
RunInstances caller, so every launch failed with SsmAccessDenied without it.

## 0.8.0 — 2026-10-14

`canopy_sdk.ondemand`: ephemeral capabilities — one fresh instance per lease, terminated after.

- `EphemeralInstance(region=, launch_template_id=, capability=, owner=)`: `launch` (RunInstances
  from the launch template with `ClientToken=lease_id`, so a retry returns the same instance;
  user data is JSON; instances tagged `canopy:capability`, `canopy:owner`, `canopy:lease`),
  `describe`, `run_async` (SSM `SendCommand`, returns the CommandId at once, full output to S3),
  `invocation` (read a command back from SSM), `terminate`, `list_tagged`. `LaunchFailed.transient`
  says whether a retry can help. `OnDemandInstance` is unchanged.
- `send_command`: the fire-and-forget half of `run_command`, with `executionTimeout` and S3 output.
- `ondemand-capability.cfn.yaml` gains `Mode: persistent | ephemeral` (default `persistent`).
  Persistent renders exactly the resources and outputs 0.7.2 did (a test compares the two), so
  existing stacks update to a no-op. `AmiId` and `ConsumerTaskRoleName` now default to `""`
  (Rules require them in persistent mode); new parameters `Mode`, `Owner`, `BrokerRoleName` all
  have defaults. Ephemeral mode: no Instance and no idle alarm; the launch template resolves its
  AMI from `/canopy/capabilities/<Owner>/<Capability>/ami` at every launch, terminates on halt and
  tags instances `canopy:capability` / `canopy:owner`; `BrokerPolicy` grants the broker exactly the
  lease lifecycle on those tags; the instance role writes only `vm/${aws:userid}/*` and the lease
  `out/` and `exec/` prefixes and reads `in/`. Outputs `LaunchTemplateId`, `ArtifactsBucketName`,
  `InstanceRoleArn`, `InstanceRoleId`, `Capability`, `Owner`.

## 0.7.2 — 2026-10-08

`canopy_sdk.ondemand`: three public methods, so consumers stop reaching into private ones.

- `OnDemandInstance.state()`: the EC2 state name from a single describe call, with no SSM. Use it for cheap warm/cold checks; `status()` still adds the idle age over SSM.
- `OnDemandInstance.wait_ec2_ok(timeout_s)`: waits for the instance and system status checks.
- `JobStore.put(job)`: stores an edited job record.

## 0.7.1 — 2026-10-08

`canopy_sdk.ondemand` fixes from the first live run:

- `OnDemandInstance.ensure_running`: the default `boot_timeout_s` goes from 180 s to 420 s.
  A real m8i.xlarge took about 230 s from start to passing its status checks, so 180 s
  failed every cold start.
- The EC2 gate now waits for **system** status ok as well as instance status ok, which is
  the check ace-web's mobile runner always used. A `ClientError` during the wait is now
  raised as `OnDemandError` instead of escaping.
- `ondemand-capability.cfn.yaml` (the first real stack exposed these):
  - CloudFormation rejects `"$Latest"` as an instance's launch-template version, so no
    stack could be created. The template now pins `LatestVersionNumber`, which means a
    launch-template edit replaces the instance (new id).
  - The bucket now expires only `requests/` and `results/`. Worker files and caches no
    longer vanish after 7 days.
  - The CloudWatch backstop window is a parameter, `IdleStopMinutes`, defaulting to 60
    (it was a fixed 5 minutes). That matches the watchdog's 3600 s, so a box no longer
    stops between interactive requests.
  - The instance can read the bucket, and the consumer can put under `requests/`.

## 0.7.0 — 2026-10-08

`canopy_sdk.ondemand`: run a dedicated capability on a stopped-when-idle EC2
instance. Minor: a new optional module (the `ondemand` extra: boto3 + redis),
nothing in the core changed.

- `OnDemandInstance` — start on demand, wait for EC2 status checks and the
  capability's ready file (`/run/<capability>/ready`) over SSM, touch the
  activity marker (`/var/run/<capability>/last-activity`), stop; never terminate.
- `run_command` / `CommandResult` — SSM `AWS-RunShellScript` exec with polling
  and one throttling retry (ported from ace-web's mobile runner).
- `Lease` — a cross-process Redis lease per capability; `JobStore` / `Job` —
  Redis records for long-running operations.
- Errors: `OnDemandError`, `InstanceGone`, `SSMFailure`, `SSMTimeout`.
- Package data, via `canopy_sdk.ondemand.assets.asset_path(name)`: the in-VM
  idle watchdog (`idle-shutdown.sh`, `ondemand-idle-shutdown.service` /
  `.timer`) and `ondemand-capability.cfn.yaml`, the per-capability stack
  (instance, egress-only SG, SSM instance role, artifacts bucket, CPU idle-stop
  alarm, and the consumer's IAM policy scoped by the `capability` tag).

## 0.6.1 — 2026-10-05

`protected_resource_metadata` no longer adds the grant's tool scopes to
`scopes_supported`. An interactive MCP client registers for exactly that list,
so on a host whose registration accepts only its sign-in scopes, every new
sign-in failed (canopy-web#1157; connect-labs worked around it in #2220). The
RFC 8414 document still lists them, and that is where canopy reads them.

## 0.6.0 — 2026-09-30

A host can require runner flags of its visitors' conversations. Minor: new
public API, nothing removed.

- `contract.RUNNER_REQUIREMENTS_CLAIM`, `RUNNER_FLAGS` (`zdr`), `parse_runner_requirements`.
- `HostConfig.runner_requirements` / `CANOPY_HOST["RUNNER_REQUIREMENTS"]`; every
  visitor assertion carries the claim, and `extra` cannot forge or drop it.

## 0.5.0 — 2026-09-29

A page that changes what it shows without reloading can tell the agent. Minor:
new public API, nothing removed, contract version unchanged.

- **`window.canopyHost` + the `canopy:ready` event** — the panel template kept the
  widget in a closure, so a page that drills, filters or selects a row without a
  reload had no way to update what the agent sees. `canopyHost.updatePageState(patch)`
  merges the patch into the declared state and pushes the whole (canopy replaces
  state on every push); `resource` and `backing_tool` stay what the server
  rendered, since a script on the page may narrow the view but not change what
  the page is. The selection is trimmed to the same byte budget `pages.py` uses.
  `canopyHost.pageState()` reads the current state; `canopyHost.widget` is the
  widget itself, for the rest of its API.
- `panel_options` carries `stateByteBudget` and `maxVisibleIds` for that trim.

## 0.4.1 — 2026-09-28

- **`DPoPGate` refuses a DPoP-bound token presented as a plain `Bearer`** (401
  `invalid_token`, RFC 9449 §7.1), instead of leaving it to the host's own
  verifier to fail. A correctly built host already refused it; a looser one let
  it reach the tool layer. Found by canopy's live probe. `ResourceVerifier.is_bound`.

## 0.4.0 — 2026-09-28

The live probe: canopy can exercise a REAL grant against a host on a schedule,
without a visitor. Minor: new public API, nothing removed, contract version
unchanged (every new field is an optional extension).

- **`canopy_sdk.host.ProbeIdentity` + `ProbeHandler`** — a host configures a
  dedicated low-privilege probe principal, one read-only scope, one tool (+
  arguments), an optional out-of-scope `denied_tool` and page key. The probe
  endpoint accepts ONLY canopy's configured client (`private_key_jwt`, verified
  by the token endpoint's own code, `aud` = issuer or the probe URL) plus a
  DPoP proof; refuses any request naming a principal, tool, arguments, or a
  scope/resource other than the probe's; spends every `jti` only after all
  checks; and returns a real ID-JAG for the probe principal (≤ 300 s,
  single-use `jti`, marked `canopy_probe: true`). `HostConfig(probe=...)`,
  `HostConfig.probe_enabled`. Unconfigured = `ProbeDisabled` (404).
- **Metadata** — `authorization_server_metadata` adds
  `canopy_probe_endpoint` while a probe is configured.
- **Django** — `CANOPY_HOST["PROBE"]` (`ENDPOINT`, `SUBJECT` or
  `SUBJECT_RESOLVER`, `SCOPE`, `TOOL`, `ARGUMENTS`, `DENIED_TOOL`, `PAGE`),
  `views.probe_endpoint` at `canopy_host:probe` (`probe/`). A broken `PROBE`
  block logs and turns the probe off — never the grant. `SUBJECT_RESOLVER` is
  never called on the event loop (the MCP DPoP gate builds its config there,
  where a database read is forbidden, and never needs the probe).
- **`issue_id_jag(..., extra_claims=)`** — claims beside the contract's, which
  always win.
- **`GrantHandler` logs `probe=True`** for a probe ID-JAG it redeems.
- **`canopy_sdk.conformance.live`** — `request_probe`, `check_live_grant`
  (probe → normal redemption → token material), and the three assertions:
  `check_probe_tool` (a), `check_out_of_scope_refused` (b),
  `check_requires_dpop` (c: no proof, a stranger's key, a plain bearer);
  `run_live` for all of it.

## 0.3.0 — 2026-09-27

Fixes for the gaps three hosts (connect-labs, ace-web, canopy-web) found
moving onto the SDK. Minor, not patch: new public API. Nothing is removed.

- **The DPoP gate never 500s on configuration.** `DPoPGate` answers 401
  `invalid_dpop_proof` when its verifier factory raises `HostNotConfigured`
  (or cannot be built at all), and non-DPoP traffic still passes through
  untouched, so `canopy_sdk.django.asgi.dpop_gate` is safe to install while the
  grant is off. `canopy_sdk.django.asgi.resource_verifier()` now raises
  `HostNotConfigured` whenever the grant is off (not only without a key), so a
  token issued while it was on stops resolving. New `resolve_delegated(raw,
  jkt)` for a host's bearer verifier: `None`, never an exception, while off.
  `dpop_gate(..., run_sync=)` takes a host's own sync runner. The Django
  metadata views 404 (were 500) while the grant is off; the panel-token view
  503s (was 500) on an unreadable key.
- **`CANOPY_HOST` may be a callable** (or a dotted path to one) resolved on
  every read, for values that derive from settings overridden later. A plain
  dict still works; what the SDK reads is always a real `dict`.
- **`PANEL_TOKEN_URL_NAME`** — name a URL of the host's own for the panel to
  mint at, reversed per request.
- **`panel.html` renders its options through `json_script`**, not `escapejs`,
  so the token URL reaches the page literally (`=` stayed `\u003D` before).
  A host that overrides the template gets a new `canopy_panel.options` dict.
- **`mint_contact_token` returns canopy's whole response** (`kind`,
  `host_grant`, `contact_id`, …), defaulting `kind`/`host_grant` for an older
  canopy. The panel-token view passes `kind` on to the browser. `MintFailed`
  carries `status` (canopy's HTTP status for a refusal, else `None`).
- **SPA page keys — two modes of one API.** `canopy_sdk.host.PageRegistry`
  (key mode: the browser names a page key, or a path `patterns` recognises;
  read-only scopes only unless `writable_scopes`) and `PageTokens` (signed
  mode, now a subclass) share `scopes_for(value, user_id)`. Django:
  `CANOPY_HOST["PAGE_MODE"] = "key"` + optional `PAGE_PATTERNS` /
  `WRITABLE_SCOPES`, `conf.page_registry()`, `conf.page_scopes(value, user)`.
- Docs: opt in to the pytest fixtures with `-p canopy_sdk.conformance.pytest_plugin`
  (or `addopts`); `pytest_plugins` works only in the rootdir conftest.

## 0.2.0 — 2026-09-27

- `canopy_sdk.conformance.check_client` — does a host accept canopy as its
  client, provable WITHOUT the host's signing key: the real `private_key_jwt`
  assertion and DPoP proof, carrying an ID-JAG signed by a throwaway key.
  `invalid_grant` means the client authenticated; `invalid_client` means it
  did not; a 200 means the host accepted a grant it never issued. Nothing is
  spent at the host. `run()` includes it when given `credentials` and no
  `id_jag`. canopy-web's Connected sites "Test connection" uses it.

## 0.1.0 — 2026-09-27

First release. Implements host grant contract v1 (`CONTRACT_VERSION = "1"`).

- `canopy_sdk.contract` — the contract's constants and pure helpers, defined once.
- `canopy_sdk.host` — the host half, extracted from connect-labs PR #2060 and
  generalised: visitor assertion + ID-JAG signing, the page registry and page
  token, the jwt-bearer `GrantHandler`, the MCP-side `ResourceVerifier` and ASGI
  `DPoPGate`, metadata helpers.
- `canopy_sdk.consumer` — canopy's half, extracted from canopy-web
  `apps/tokens/`: visitor-assertion and ID-JAG verification, the client
  assertion and DPoP proofs, token request/response handling.
- `canopy_sdk.django` — optional Django wiring (settings, views, models +
  migration, the DPoP gate, `{% canopy_panel %}`).
- `canopy_sdk.conformance` — live checks and opt-in pytest fixtures.
- `canopy_sdk.fetch` — SSRF-safe, address-pinned outbound fetches (stdlib only).
