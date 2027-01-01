# Workspace apps

A **workspace app** is a self-contained application a workspace installs from canopy's
app store, switches on or off, customizes, and can serve publicly (a careers page). The
bundled one is **Hiring**, an applicant tracker (`apps/workspace_apps/bundled/hiring/`).
`workspace_apps` is a product app (it imports the dynamic-view sandbox; tier in
`ARCHITECTURE.md`). Start reading at `apps/workspace_apps/models.py` (module docstring),
`manifest.py`, `overlay.py`, `services.py` and `api.py`.

**An app is a manifest, never server code.** Installing or changing one, even one a
workspace wrote, runs nothing on the server. Customizations are **data over declared
anchors** (an overlay), never an edit of the vendor's artifact, so a template update
keeps arriving.

## Three layers (`models.py`)

| Layer | Model | Who changes it |
|---|---|---|
| Template: what an app is | `AppTemplate` + immutable `AppTemplateVersion` (a manifest). canopy's own are synced from `bundled/<key>/` (bump `version` to ship); a workspace's own app is a template it owns | canopy (PRs), or the workspace for its own apps |
| Installation: the app in one workspace | `AppInstallation`: a template + the live `AppVersion`. Never a copy of the template | admins (`integrations`) |
| Version: the workspace's changes | `AppVersion`: the template version it runs on + an **overlay** (keyed ops). Drafts, the published one, superseded ones; append-only | maintainers (`access.may_maintain`) |

What runs is `overlay.compose(template manifest, overlay)`, validated again by
`manifest.py`. A template update is the same overlay over the newer version. Who may do
what: `access.py` (manage = `integrations`, maintain = managers or a member granted the
app's `maintainer` role, grant = `members.manage`).

## Maintainers: who publishes new versions (`access.py`)

An admin (`integrations`) names who may publish new versions of ONE installed app without
an admin each time: a person, or an agent's own login, either way a member of the workspace
(`…/maintainers`; the grant is the `maintainer` `AppRoleGrant`, with a `level`). The level
is the admin's decision, made ahead of time:

- **`content`** publishes only versions that change nothing about who can see or do what.
- **`permissions`** may also publish ones that do: `connections`, `browser`, roles, who
  reads a collection or field, public and link surfaces, deletes, emails (a new one, its
  recipients, or what holds it back), follow-on steps, retention, `tasks`. The admin
  pre-approved widening this one app.

The one judge of "changes who can see or do what" is `template_diff.changes(live manifest,
the manifest going live)` (with `overlay.is_risky` for a draft's own ops), on every way a
version goes live: a draft, a new version, a rollback (going back is judged like going
forward). Something new is judged like a change: a new delete, a new email, a new collection
every member reads, a role's first write to a collection. An action switched off counts as
absent, so switching it on is adding it. Another action by a role that already writes a
collection is ordinary (`apps/workspace_apps/tests/test_new_things_that_widen.py` lists both sides). A finding
without `access.may_widen` is a 403 naming each one in plain words.
Every published version records what it changed (`AppVersion.reach_changes`), who published
it and under which right (`published_under`: `admin`, `maintainer:content`,
`maintainer:permissions`); grants, level changes and revocations are settings, audited as
`SettingChange` rows. Revoking ends the right at once; versions already live stay.

## Who has which role (`access.roles_for`)

A person holds an app role through the workspace capability it names, or a grant
(`AppRoleGrant`, `…/grants`, given by `members.manage`). A grant names one member (`email`) or
one **team** (`team`), never both (`workspace_app_grant_one_holder`). A team's grant is held by
each of its people who is also a member of the app's workspace (`access.granted_roles`), an
agent's login like anyone; someone in the team but not the workspace holds nothing, and leaving
the team ends it at once. Only someone in the team names it (a team they are not in, or of
another organisation, is the same 422 as none), and a team gets the app's own roles, never
`maintainer`. Outside the team the grant reads "a team elsewhere" (`kind: team`, `team:
elsewhere`), which an admin may still take back by its id. The panel is the shared *Shared with*
list and picker (`frontend/src/components/sharing/`).

**A new version from a repo** (`POST …/versions`, `services.release`): for an app whose
template the workspace owns (installed from its own manifest), a maintainer or admin sends
the whole manifest, pages included, in the shape install takes. It is validated exactly as
an install is (`manifest.validate`, so `browser.py` and the connection declarations too),
the workspace's live overlay is carried onto it (refused if any op no longer fits), its
scenarios must pass, and it goes live as a new `AppTemplateVersion` plus a new `AppVersion`
(`origin` `release`), so rollback reaches every earlier one. This is how an app's
`connections` and `browser` change after install: overlays never reach them. Refused while a
draft is open, for a version string already used, for release notes over
`manifest.MAX_CHANGELOG`, and for canopy's own templates (theirs
arrive as updates). Nothing is kept when it is refused.

**Trying it first** is the normal way (`POST …/draft` with `manifest`, `services.start_release_draft`): the
same version opens as a draft with a test copy, its scenarios run, and what it would reach is listed
(`review.template_change.risks`: the composed new manifest against the live one, the same judgement as a
direct release). Its `AppTemplateVersion` is stored `pending`, which the store, installs and updates skip
(`services.released_versions`); publishing releases that same row, and discarding or uninstalling deletes
it. Publishing names the draft's `digest` (its template manifest and overlay), so a draft replaced or
changed since somebody tried it is a 409. Sending a manifest again replaces the open draft with a NEW one,
never one of the workspace's own changes. The Customize page takes a manifest file or an app's folder
(`frontend/src/workspaceApps/versionFiles.ts`).

**A trial app nobody needs** leaves the store with `DELETE /api/workspace-app-store/{ws}/detail`
(`services.remove_listing`): an admin, the workspace's own template, installed nowhere, its key repeated.

## The manifest (`manifest.py`)

Its module docstring lists what an app can declare: `roles` (each a **workspace
permission** via `permissions.can`, or grant-only; no workspace role is named, pinned by
`tests/test_roles_named_only_in_workspaces.py`), `collections`, `actions` (the ONLY
writes), `pages`, `settings`, `fixtures`, `scenarios`, `links`, `retention`, and the
guards on actions (`when` is a 409 on a record in the wrong state, `actor_field`,
`offered`: the inputs must be one of the lines the record offers in a field, `params`, `then`, `bulk`) and on fields (`read`: absent from queries, history, emails and
links). A field's name is one key of the record's data, never a lookup path: queries alias
it (`services._data_keys`), and a NEW field may not hold `__` (`manifest.refuse_new_dunder_fields`,
asked at install, release and draft changes, never on re-validation, so a field an app
already has keeps working). Record-level access is `scope.py`. An optional top-level `connections` declaration
(same shape as a dynamic view's, composed through overlays unchanged) lets member-only
pages call Salesforce through canopy-web; public pages never do. A shared agent connection
is approved per app on the agent's Accounts tab ([`vault-connections.md`](vault-connections.md) § Calls from screens).
A viewer's own account works the same way, per app: the app asks for itself, and the grant the person makes is for that app's pages alone, never another app's or a
view's; removing the app ends it ([`vault-connections.md`](vault-connections.md) § What a grant for screens is for).

An optional top-level `ai` declaration (`{"purpose": …}`) lets member pages ask canopy's model with
`canopy.ai.complete`, as the viewer, logged and rate-limited ([`app-ai.md`](app-ai.md)).

An optional top-level `browser` declaration says which member pages the browser extension's
side panel shows beside which tabs, and what each may ask of the tab's adapter
([`browser-extension.md`](browser-extension.md)).

An optional top-level `host_events` declaration (template-only; shape and limits
`manifest.py::_validate_host_events`) says what a member page may tell a host site that frames it: such a page is drawn
inside another site at `/embed/app` as the visitor, and calls `canopy.host.emit(name, payload)` from a
click; `canopy.host.available` is false on canopy itself. Adding one is an admin's change
(`template_diff.changes`). The shell, the app-scoped token and the event's journey to the host:
[`embedding-app-pages.md`](embedding-app-pages.md).

Do not let a workspace declare what acts beyond the caller: overlay `add_action` refuses
`then` and link actions (`overlay.py`, `add_action` branch); only a template declares them.

## Shared code (the manifest's `shared`)

What an app's JSX pages have in common (helpers, components) is one string in its manifest, `shared`, at most the size
of a page. It is part of the template version, so it is released, rolled back and reviewed with the pages that use it;
a workspace's changes and forks use it and cannot change it.

- **By name, by scope.** `frame/compile.ts` evaluates the page in a function inside the shared code's, inside the
  kit's: a page sees every name of both, and its own declaration of a name wins without touching the others' use of
  it. So a name added to the kit or to `shared` cannot break a page that already declares it.
- **Delivered once** with the app (`InstallationOut.shared`, `PublicAppOut`, `LinkPageOut`), not per page. Public and
  link pages get it, so it holds nothing private, and a template update that changes it is a reach change when the app
  has such pages (`template_diff.changes`), as a change to the page itself is.
- **Refused** (`manifest.check_shared_code`): a `View` or `Fill` of its own, `import`/`export`, and what the sandbox
  ignores (`<form>`, `confirm()`).
- Each page load and each slot fill evaluates its own copy: state kept in it is not shared between them.
- A bundled app keeps it in `shared.jsx` beside `manifest.json`. A bundle page has its own files instead.

## Bundle pages (`apps/workspace_apps/bundles.py`)

A member page may be an existing web UI instead of JSX: `{"slug": "kanban", "kind": "bundle",
"entry": "kanban/kanban.html"}`, drawn from static files (HTML, JS, CSS, JSON, images, fonts)
uploaded with the version. The module docstring holds the rules; the ones to keep:

- **Upload is a plain list, `[{path, content_base64 | text | sha256}]`**, given as `files` with the
  manifest (`install_workspace_app`, and `publish_workspace_app_version`, where sending none keeps the
  live version's files). Every route that releases a template version passes it through
  `bundles.attach`, which drops any `bundle` the author wrote and stores the server's own index
  (`{id, size, files}`); `manifest.py::_bundle_page` checks each `entry` is one of those files. A
  bundle over one request body goes first to `upload_workspace_app_bundle_blobs` in batches and is then
  named by `sha256`; a blob no bundle names is swept after a day (`bundles.sweep_unused_blobs`, on the
  retention tick). Limits are `bundles.MAX_*` and the type table `bundles.TYPES`.
- **Template-only.** A bundle page has no code, slots or sources; overlay `fork_page` and `fill_slot`
  refuse one and `add_page` cannot make one (`overlay.py::_not_bundle`). `set_page` (title, menu) works.
- **Content-addressed and immutable.** `AppBundleBlob` holds bytes once by sha256; `AppBundle` is the
  {path: sha256} mapping, its id the hash of it. Files are served at `/app-bundles/<id>/<path>` with a
  year's `immutable` caching (HTML excepted: each carries a fresh nonce).
- **The same sandbox, one step wider.** `bundles.BundleMiddleware` answers before sessions, like the
  dynamic-view frame, so no cookie is read or set; every file carries `bundles.csp`: `sandbox
  allow-scripts allow-forms` (opaque origin; `allow-forms` only so a form's submit event fires, while
  `form-action 'none'` keeps anything from being submitted), scripts only from the bundle's own path,
  canopy's client and its PDF reader (no inline script but canopy's nonce'd config, no `eval`), `connect-src` only the
  bundle's own files (it may fetch its JSON or templates; data still goes only through `canopy.*`),
  images, fonts and media from the bundle or `data:`/`blob:`, no workers, frames or plugins, and the
  same `frame-ancestors` as the frame (canopy's origins plus the browser extension's), so a bundle page
  also renders in `/ext/panel/`. The host frames it with the same two flags
  (`DynamicViewFrame.tsx::BUNDLE_SANDBOX`), never `allow-same-origin`.
- **canopy's client is injected into every HTML file**, first in `<head>`: `bundle_client.js`, a classic
  script, so `window.canopy` exists before the page's own scripts run. It speaks the dynamic-view
  protocol (`frontend/src/dynamicViews/protocol.ts`), so the canopy page answers a bundle page exactly
  as it answers a JSX one: `canopy.app` (query, act, bulk, link, history, upload, tasks),
  `canopy.connection`, `canopy.browser`, `canopy.page`, `canopy.read`, `canopy.navigate`. Because its
  code runs before canopy has spoken, it adds `canopy.ready` (a promise of `{app, scope, browser}`).
- **`canopy.pdf.text` runs in the bundle's sandbox**, the reader a JSX page has. The client imports it from
  canopy's build on the first call (`bundles.PDF_ENTRY`), and the document's `script-src` names that entry's
  files one by one, never `/assets/` whole.
- **canopy's look is one attribute.** A document whose `<html>` says `data-canopy-theme` is served with a link to
  canopy's stylesheet (`bundles.THEME_ENTRY`, built from the same tokens, font and control rules the app uses) ahead
  of its own, and its `style-src` and `font-src` name those files alone. Everything in it that styles an element is in
  a cascade layer, so the page's CSS wins. It follows canopy's releases, which is the point: a bundle never carries a
  copy of the palette. `canopy.connection.prompt(error, into)` is the matching connect-your-account box.
- **Moving between pages** is `canopy.open(page, params, {newTab})`, by slug or by a bundle path
  (`"kanban/kanban.html?id=5"` opens the page whose `entry` that is, with `id` as a param); a click on a
  link to another file of the bundle does the same, any other link leaves through `canopy.navigate`.
  It is a full canopy page each time; the frame never navigates itself (a frame that loads a second
  document is no longer answered, as for any view). Page params also ride in the file's query string,
  for code that reads `location.search`. A new tab needs a click on the page. An https link (or
  `window.open` of one) opens in a new tab (§ What a page can do outside its frame).
- **What a bundle cannot do**, so a port plans its shim: no `localStorage`, `sessionStorage`,
  IndexedDB or cookies (an opaque origin has none: keep state in a collection through `app.act`); no
  network but its own files (outside calls go through `canopy.connection`); no remote scripts, fonts
  or images (vendor them, or turn a fetched image into a `blob:` URL); no `alert`/`confirm`/`prompt`
  (no `allow-modals`: they return without asking); no popups, downloads or clipboard of its own
  (`window.open` is routed to `canopy.open`; the rest are the calls in § What a page can do outside its
  frame); no workers; no inline `<script>` or `on*=` attributes; and no
  assignment to `location` (use `canopy.open`).

## What a page can do outside its frame (`frontend/src/dynamicViews/frameOut.ts`)

A page (JSX or bundle) never gets `allow-popups`, `allow-downloads`, clipboard access or
`allow-same-origin`: popups escaping the sandbox would open anything, with an opener, from no click. Each
of these is instead a message the canopy page checks and carries out (`DynamicViewFrame.tsx`), the same
for a JSX page's `canopy` prop and a bundle's `window.canopy`:

| Call | What canopy checks |
|---|---|
| `canopy.open(url)` (also `canopy.openExternal(url)`) → Promise | `frameOut.ts::externalUrl` (https, no credentials); a live click on the frame; opened `noopener,noreferrer` (in the extension's panel, through `canopy.browser`'s gate) |
| `canopy.reload()` | `DynamicViewFrame.tsx` (`reload`): a bundle page is drawn again in a fresh frame. A page must never reload or navigate its own frame: canopy treats a second load of a frame as a replaced document and stops answering it |
| `canopy.open(page, params, {newTab})`, `app.go(page, params, {newTab})` | the page is the app's; a new tab only from a live click, else this tab |
| `canopy.page.setParams(params)` → Promise | `frameOut.ts::cleanParams` (≤ `MAX_PARAMS`, never `draft` or `practice`); the host rewrites its own address (`WorkspaceAppPage.tsx`, `history.replaceState` keeping the router's state), so nothing reloads and the frame stays; `app.params` follows. The panel has no address bar |
| `canopy.clipboard.write(text)` → Promise | a live click (or a believed gesture, below); ≤ `MAX_CLIPBOARD_CHARS` |
| `canopy.download(name, mime, data)` → Promise | `frameOut.ts::checkDownload`: a plain file name, a type that never renders as a document (HTML, SVG, XML and script are saved as bytes, since the blob has canopy's origin), ≤ `MAX_DOWNLOAD_BYTES`; a click or a believed gesture |

**Gestures** (`frontend/src/dynamicViews/gestures.ts`). A click's activation lasts seconds and a drag's
`drop` is not one, so a kanban drop or a write after an awaited dialog would be refused. The frame
reports every pointerdown and keydown (`gesture`, no claim in it); the page believes one only when it
sees a live click on that same frame as it arrives, and remembers it for `GESTURE_WINDOW_MS`. A
connection write with neither a live lease nor a live click may open ONE lease on it
(`ConnectionCalls`' `recentGesture`, spent), and a download or copy may use it. That grants nothing one
click did not already (`canopy.connection.begin()` from a click holds a lease for ten minutes); the
server's lease, write budget and audit are unchanged.

**Full-bleed pages.** A member page may declare `"layout": "full"` (`manifest.py::_layout`, the default
`page` is never stored). On canopy (`WorkspaceAppPage.tsx`) the frame alone is fixed to the whole
viewport above the shell, with no header, tabs or connection note; canopy's dialogs and its AI bubble
stay above it. The frame scrolls itself and ignores its content height (`DynamicViewFrame`'s `fill`), so
`position: fixed` inside it is the viewport's. In the extension's panel it fills the panel below the
picker, unpadded. A draft's test copy and a switched-off app keep the normal page.

## The app's header on canopy (`frontend/src/workspaceApps/AppHeader.tsx`)

An installed app's page (`WorkspaceAppPage.tsx`) gets the whole width under canopy's top bar,
unpadded (`AppLayout.tsx`, `appChrome.ts::isAppPagePath`): one compact row of the app's name, its page
menu and its actions, then the frame. A bundle page is drawn edge to edge and at least the rest of the
screen tall (the page measures where the frame starts and hands it to `DynamicViewFrame` as
`--canopy-app-chrome`); a JSX page, drawn by the kit with no margin of its own, gets a narrow gutter.
What the screen may do in your accounts is an info button there (`DeclaredConnectionsInfo`), not a line
above the screen.

- **Pages.** Wide, the pages are tabs; whatever does not fit the row folds into "More", measured on
  every resize (`appNav.ts::fitCount`), and the page you are on always stays a tab (`splitTabs`). On a
  phone they are one menu named after the current page, every page in it under its group: a scrolling
  strip of a dozen tabs hides most of them with no sign they are there. Customize and the public pages
  sit in a "…" menu there and Canopy AI is an icon, so none takes a page's place.
- **`menu` (optional, top-level; `manifest.py::_validate_menu` holds the shape).** Primary pages are
  tabs, each group a menu; each slug is a member page, listed once. A page it leaves out (one a workspace adds, say) goes under "More"; a listed page the
  viewer cannot open, or one taken off the menu (`nav: false`), is skipped (`appNav.ts::buildMenu`).
  Without it every page is a tab and the fitting alone decides what folds.
- **`"chrome": "collapsible"` (a member page's; `manifest.py::_chrome`).** Canopy's top bar slides away
  while the person scrolls down and comes back on scroll up (`appChrome.ts::nextAway`), and the app's
  header sticks to the top as the thin bar. The header's toggle folds the top bar away until it is
  toggled back, remembered per app in the browser (`appChrome.ts::foldedKey`). The page owns this state
  and `AppLayout` only reads it, so no other page is affected. Not with `"layout": "full"` (there is no
  chrome to collapse); a draft's test copy keeps the fixed chrome.

### In the account menu

A person can add any app they can open to the menu behind their picture (the star on the header, or Settings → Your
menu): it opens the app, with its pages beneath it as the header groups them. That menu is shared with local apps and
is its own subsystem: [account-menu.md](account-menu.md).

## Personal collections (a per-person store)

A collection marked `"personal": true` holds each person's own records: settings, layouts and
caches a page keeps as it goes, the way a browser extension keeps its own storage. Rules
(`manifest.py::_validate_personal`, `services.py::_own`):

- **Its writer's alone.** Every member read and write — query, history, update, delete, a file it
  holds, an agent acting for the person — is narrowed in the database to `created_by` the caller. No
  role reads past it: not an admin, not the collection's `read` role, not `read_also`. Only the app
  itself (scenarios, retention) and a subject export (by the writer's address) see all of them.
- **Nothing reaches it another way.** It has no public projection and no `scope`; no ref field points
  at it, no link opens it, no `then` step writes it; its actions are a member's own, with no email and
  no `then`. Fixtures in a draft's test copy are written by nobody, so nobody sees them there.
- **One record per key.** It may name a `key` (a required text field): a `create` whose key the writer
  already has updates that record (`services.act`), and if two tabs created it at once, the next write
  keeps the newest and removes the others.
- **A `json` field** holds any JSON value up to `max_kb` serialized (default `DEFAULT_JSON_KB`, at most
  `MAX_JSON_KB`, in `manifest.py`); any collection may have one. It is never matched (`where` anywhere),
  ordered, public, `set` by an action or mailed, and its history records only that it was set, updated
  or removed (`services.py::_masked`), so saving a store often does not copy it into the log.
- **Saves need no click.** An app action is the viewer's own write, unlike a connection write; a page
  saves its store without a gesture.
- Turning `personal` off in a template update is a finding for an admin (`template_diff.changes`).

A page loads its store once (`app.query("person_store", {limit: 2000})`) and saves a key with
`app.act("store_put", {input: {key, value}})`; deleting is a `delete` action on the record's id.

## Encrypted collections

`"encrypted": true` keeps a collection's records sealed under a key only people hold: canopy-web stores what it cannot
read, and the page opens it after a passkey. [app-encryption.md](app-encryption.md).

## Acting on one project's tasks (`apps/workspace_apps/tasks.py`)

An app may declare `tasks` (`manifest.py::_validate_tasks`): the app role that reads, and named
actions, each one `do` (create, done, reopen, comment, spawn, patch) by one role over a fixed field
allowlist (`TASK_FIELDS`: title, notes, due, priority, labels; a create also recurrence and
`assignee_email`). Never agent, assignee, status, project, parent, template or `on_approve`.

- **The project is bound, not named.** The template names a text setting (`project_setting`);
  its value is a project handle in the app's workspace. `tasks` is template-only (an overlay op
  carrying it is refused, one that changes it is quarantined), and rebinding the setting is risky
  (`overlay.is_risky`), as is any template update to either (`template_diff.changes`): an admin's.
- **The app role replaces the workspace task gates, for exactly that.** The admin's install is the
  consent: a holder of the action's role runs it AS THEMSELVES through the task writers, recorded
  under their name. Everything outside the bound project or the declared actions is a 404; reads are
  `task_read_q` AND the project, so a personal project stays its lead's.
- **Never a turn.** Done and reopen go through `task_actions.finish_or_reopen` (shared with a
  dynamic view's task actions), comment through `task_actions.act`; reopen and patch are field
  writes; create files with no agent assignee (a person assignee must hold the `read` role); spawn
  copies a template. Status moves only through done and reopen.
- **Live work only.** A draft's test copy has none of the project's tasks: the routes refuse `?draft` (409), its
  pages get the manifest's made-up ones (`samples.tasks`), changed in the tab's memory only, and a scenario names only the app's own actions.
- **An agent for a person.** `tasks.act_task(..., on_behalf_by_agent=)` runs as the asker's own app
  role and records "<agent> for <person>" (`TaskEvent.by_user` and `by_agent`). Its caller verifies
  the asker.

Pages call `app.tasks.query(filters)` and `app.tasks.act(name, {key, input})`; `app.tasks.declared`
says what exists (the data model's `_tasks`). A row is `tasks.task_out`; a query's rows also carry
`done_by` (who last moved a done task to done, a person named over the agent acting for them) and
`comments` (the newest `ROW_COMMENTS`, oldest first), read for the whole page in two queries
(`tasks.annotate_activity`). Reads page like a collection's (`paging.by_due`): `next`, given back as `after`. An action's response leaves them null / empty.

## Creating many records in one call (`services.create_many`)

`app.createMany(action, inputs)` in a page, `POST …/actions/{action}/create-many` over REST: any member create action, up
to `MAX_BULK` rows, in one transaction. Each row runs through `services.act`, so roles, checks, limits and history are
those of one create; one refused row undoes the rest and the error names it. An action that sends email or starts a job
is refused, as are a visitor's and a link's. For an encrypted collection the page seals each row first (`sealedCalls.ts`).

## Reading more than one page (`paging.py`)

Every read of records or tasks says when it was cut. The body stays a plain list; whether more match, where the next
page starts and how many match (when asked) travel beside it: headers over REST (`answer_headers`), properties on the
array in a page, fields beside the rows for an agent and an MCP tool. The next page starts at the last row's sort value
and id, never at a row number, so records added or deleted meanwhile shift nothing; by `created_at` each record is seen
once. A filter list above `MAX_LIST` values is refused, not cut, and an empty one matches nothing. `where` also takes a
range (`gt`, `gte`, `lt`, `lte`) on a number, a date or a record's own times. Tasks say `more` but have no next page: narrow
the read instead. What an encrypted collection can do of this is in [`app-encryption.md`](app-encryption.md).

There is no index on a record's fields: a match or an order on one reads the app's records of that collection, which
stays well under a tenth of a second at 20,000 small ones. Reads by `created_at` use an index.

## How the live pages are doing (`page_health.py`)

canopy counts, for each page, version and day, how often it was opened and in how many of those openings each error
happened (`AppPageTotal`): the error's type and its line in the page's code. Never who, the message, the stack or a
record. The app's settings screen shows the totals to its maintainers and admins (`GET …/{key}/page-health`).

The page is sandboxed code reporting on itself, so nothing it says is believed. The frame sends a type and a line
(`frame/faults.ts`; `bundle_client.js` for a bundle page); the canopy page around it lets only known types and a plain
number leave the browser (`pageReport.ts`), and the server checks them again, against the app's own pages and versions.
An app with encrypted collections keeps no line: a page that can read them could spell something out in numbers. A line
in a minified bundle says little; build with line breaks kept.

Only live pages count, never a draft's test copy, a practice, a visitor preview or a private link's page. When a new version makes a
page fail (`page_health.failing`), whoever maintains the app is told once for that version, or its workspace's admins
when nobody does (`alerts_failing.py`).

## Jobs: work outside canopy, started from an app (`jobs.py`)

A manifest's `jobs` names a **plain job** (a command from a repo's `main`, run on a cloud machine with no model:
[runner-flags-and-schedules.md](runner-flags-and-schedules.md) § Plain jobs), the record it works for and what it may use.
An action with `"job": name` makes the record and asks for the approval in one step. TEMPLATE-ONLY, and a version that
adds or changes a job is an admin's to publish.

- **A person approves each run.** An owner of the workspace, with a passkey (`jobs_kind.AppJob`, `app.job`), never an
  agent. The page says the command, the hours, the AWS roles and the vaults' secret names, rendered from
  `AppJobRun.spec`: a copy, taken when it was asked, of the manifest's entry, what the person filled in and which
  vaults open. A later version of the app, an edit of the record or a vault attached afterwards changes nothing: the job
  reads the approved values, and an edit before the yes makes it fail. One run of a job is open at a time.
- **What the yes unlocks**, for the one turn running that run, on the machine holding it: the **locked vaults**
  (`Vault.approved_jobs_only`, [vault.md](vault.md) § Workspace vaults) attached to the project in `vault_project`, and
  AWS roles by name. `settings.CANOPY_APP_JOB_AWS_ROLES` binds each role to one app and one repo's job (`owner/name`; a manifest's bare `repo` is one of its agent's own organisation, written out in `spec`); an app cannot
  name its way to another's, and each role's own trust policy names canopy-web's task role.
- **It ends twice.** Roles in `aws.while_approved` stop at the approved time (AWS's shortest session is 15 minutes, so the
  last keys can outlast it by up to that). The vaults and `aws.until_done`, which should only be able to clean up, last until the
  record stops matching `running`, at most `CLEANUP_HOURS` more. Then everything locks at once, though the turn may still
  be finishing. Keys already handed out live to their own expiry, an hour at most.
- **The job's file.** The runner writes `$CANOPY_JOB_TOKENS/canopy-run.json` before the job starts and again every 15
  minutes: `{url, token, secrets, aws, access_until}`. With `X-Canopy-App-Job: <token>`, `GET url` is the record and
  `POST url/actions/<name>` runs an update the manifest gives the job's own `role`, on that record and no other
  (`api_jobs.py`). The file goes away when the run is over.
- **`tick` keeps it going.** While the record says the work is on and no turn is on it, the job is started again, with a
  growing wait if it keeps ending quickly. If no start ever collected its access, it is given up after 20 minutes
  (`NEVER_OPENED`) and the reason goes in `note_field`. So **a job must be safe to start twice** and find its own work again.
- **One that failed raises an alert** (`alerts_job.py`: when it closes): one canopy gave up, and one whose record looks as
  the job's optional `failed` says (`{"status": "failed"}`). An app that does not declare `failed` hears only of the first. The workspace's steward agent
  has it first and may hand it to whoever started the job; with no steward nobody is mailed.
- A **test copy** of the app asks for nothing.

## The overlay (`overlay.py`)

The module docstring holds the rules. The ones to keep: the workspace **adds** only in
its own namespace (`x_` fields/collections/actions/roles, `x-` pages) so a template
addition can never collide; it changes a template element only through narrow openings
(never un-require; options only into lists the template marks `extensible`); `fork_page`
is a fork and is shown as one; ops apply one at a time, validated after each, and one whose
anchor is gone is **quarantined** with its reason, never dropped, never breaking the app.
Template pages draw what the workspace adds without knowing it (`FieldInputs` /
`FieldValues` in `frontend/src/dynamicViews/frame/kit.tsx`, and `Slot`).

## The life cycle (`services.py`, routes in `api.py`)

1. **Draft** starts as the live app with a **test copy** seeded from `fixtures`: never
   live data, nothing is emailed, the maintainer holds every app role. Its pages may be code nobody
   approved, so they reach nothing real: no connected account, AI model, task or live canopy read
   (`AppFrame.tsx`, `api.py::_live_only`). What they would ask is answered by the manifest's **`samples`**,
   made-up answers the template declares (`apps/workspace_apps/samples.py`: shape, limits, matching): a connected account and the
   tasks in the browser, behind the same declared-call and click rules as live
   (`frontend/src/workspaceApps/sampleAnswers.ts`), AI on the server (`ai.test_copy_answer`). No sample fits: a
   sentence naming the one to add. A date in made-up data may count from the day the copy was made (`$today+14`,
   `relative_dates.py`), so it does not go stale.
2. **Change** into the same draft by an agent the maintainer lets onto THIS draft
   (`AppVersion.helpers`: read the guide, add/remove ops, open the test copy, run checks;
   never publish, discard, roll back or start a draft; publishing or discarding ends
   the access), by the person's own MCP client (`get_workspace_app_guide` →
   `start_workspace_app_draft` → `add_workspace_app_change` → `check_workspace_app_draft`,
   under the person's own rights), or by the page's own forms.
   The guide is whole by default (every rule, every page's code: 380,000 characters for Hiring).
   `brief=true` gives the rules every change needs and the app without code, sample records or
   check steps; `page=<slug>` one page whole; `topic=<name>` one part of the rules (`guide.topics`:
   each paragraph of `CONTRACT` that opens with a heading in capitals). Agents are pointed at brief.
3. **Check**: the scenarios run on a scratch copy; the workspace can add its own.
4. **Publish** (`services.publish`) is refused while anything is quarantined or a check
   fails. A change to what the public sees or who can do what needs a workspace admin:
   the workspace's own changes judged op by op (`overlay.is_risky`), a template UPDATE by
   comparing the two template versions (`template_diff.changes`).
5. **Restore** (`services.rollback`): an earlier version becomes live again as a new
   version; overlays only add, so it reads today's records. Judged like a publish.

**Practice mode** (`practice.py`, `?practice=<id>`) needs no draft: anyone who may open the app gets the live version on
made-up records of their own, in a third kind of space (`practice-<id>`), one per person and app. They act with their
own roles; a maintainer has them all. Like a test copy it sends no email, starts no job, and answers connections, AI and
tasks from `samples`; it makes no private link. Leaving, starting again or `practice.HOURS` deletes it, files included.
It is offered when the app declares `fixtures` or `samples`, and always to a maintainer.

A template update is taken as a draft (`upgrade=true`), and so is a whole new version (`manifest`), then the same steps.

## Reused, not rebuilt

- **Access**: every route declares `@gate`.
- **A limit refuses; it never shortens** (`manifest._words`, `services.checked_note`, `overlay.new_op`): the message gives
  the size, the limit and what to do. Every compose validates the stored definition again, so before lowering
  a limit check that what is stored fits it. A member's uploads are counted per person (an office shares one
  address), a visitor's per address. A delayed email over `MAX_DELAY_HOURS` is refused before anything is written.
  A bundle file is sent as base64 in one request, so about 1.9 MB is the most one can be.
- **Pages**: the dynamic-view sandbox (`apps/dynamic_views/frame.py`: opaque origin,
  `connect-src 'none'`, no `allow-forms`), compiler, kit and protocol. An app page gets an
  `app` prop; a plain view still refuses writes. A bundle page is the same protocol from
  its own files (§ Bundle pages).
- **A page's code has its own limit** (`manifest.MAX_PAGE_CODE_BYTES`, 500,000 bytes; views and slot fills keep
  `dynamic_views.services.MAX_CODE_BYTES`). The frame compiles it on the reader's device each time the page
  opens: 500 kB took 0.7 to 0.8 s at a mid-range phone's speed and 1.1 to 1.2 s at a slow one's (Chromium's
  page-thread time, slowed 4 and 6 times). Past `WARN_PAGE_CODE_BYTES`, and for code whose names were
  shortened, the publisher gets `warnings` (`manifest.page_warnings`); neither refuses.
- **The browser gets the open page's code only**: `GET …/{key}?code=<slug>` sends that page's and marks the
  rest `code_left_out`; `useOpenPage` fetches another when it is opened. A page from a newer version never
  joins the app opened before it: the whole app is replaced, so an encrypted app asks about the version
  first. Without `code` the answer is whole, as agents and the Customize page read it.
- **Seeing a page as an agent**: an agent QAs an app page it builds by opening
  `/w/<ws>/apps/<key>/<page>` in a headless browser that sends `Authorization: Bearer
  <its own PAT>` on every request (Playwright `extraHTTPHeaders`, gstack `browse` headers);
  never a token in the URL, which signs nobody in. It sees exactly what its login reads
  through the REST routes (its app roles, app-member scope and gates). The sandbox frame's
  scripts are then preflighted cross-origin requests (opaque origin plus the header);
  `config/static_middleware.py::asset_preflight` answers that preflight for `/assets/`
  only, which are public files, so it grants nothing.
- **Public pages**: scoped path `/w/<ws>/app/<key>/`, `auth=None` routes that 404 alike
  when the app is off or not public, a honeypot (`api.py`), a DB-counted per-address
  limit (`services._rate_limit`). Files use the chat-attachment bucket.
- **Agents**: changes go through canopy's own chat and MCP tools; canopy-web holds no
  model key.
- **Email**: an action writes stored rows and one sender sends them later, once. Off for every app until a
  workspace admin reads its messages and turns it on. [`app-email.md`](app-email.md).
- **Retention**: a run takes each rule's `services.RETENTION_BATCH` oldest due records; the preview counts all of them.

## Security, said plainly

- A **visitor** reads only public projections of enabled, public apps, creates only
  through public actions (declared, typed, size-limited inputs; refs only to allowed
  records; files only for a public form's file field; rate-limited) and gets back `{id}`.
- An **app member** of the workspace (`access.md` § App members) holds, in the app their scope names, exactly those app
  roles plus `public` (`access.roles_for`), and reaches only the routes that use an app (`_installation(guest_ok=True)`:
  read it, query, act, history, files, the declared project's tasks), never its drafts, setup, grants or any other
  app; everything else is the stranger's 404. Uninstalling an app takes it out of every app member's scope and every
  outstanding app-member invite first (`workspaces.services.forget_app`; one left with no app is removed or revoked),
  so an app later installed under the same key opens to nobody who was in the old one.
- **An agent in the app.** A live member page is the page canopy's panel is on (`AppFrame` → `pagePanel`): the panel
  offers the agents with an entry for the app and holds the conversations it starts in it; such an agent reaches the
  app only through `app_query` / `app_act` / `app_tasks_query` / `app_tasks_act`, as the person asking
  (`agent_host.py`, [host-sites.md](host-sites.md) § App entries). An app member's scope may name only roles the app declares (never `maintainer`, `member`, `public`;
  `access.app_member_roles`, which `InstallationOut.app_member_roles` shows a maintainer), given by someone who may
  maintain the app (`access.validate_guest_apps`). A role the app later stops declaring opens nothing
  (`access.guest_roles_for`) until it is declared again.
- **Test copies** are separate spaces of records; nothing in one reaches live or sends email.
- **On a host site** (`/embed/app`), a member page is drawn as the visitor with a token that reaches only
  that app's own use routes (`delegation.reaches_app`), exchanged from the site's chat token for a person
  who may open the page; a host event carries no authority ([`embedding-app-pages.md`](embedding-app-pages.md)).
- An **app author or agent** cannot run server code, write access rules, or read what its
  viewers could not; page code can see what its page shows.
