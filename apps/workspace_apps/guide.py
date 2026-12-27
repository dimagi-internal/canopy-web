"""What an agent needs to change an installed app for a person, cold.

Served by `GET /api/workspace-apps/{ws}/{key}/guide` (`get_workspace_app_guide`)
with the app's current composed manifest. Keep it in step with `overlay.py`:
every op named here is one `_apply` handles, with the same rules.

Whole, it is the contract plus every page's code: 380,000 characters for the bundled Hiring app. `brief`
is what an agent starts from: the rules every change needs, the names of the other topics, and the
manifest without code. One page's code and one topic are then asked for by name. A new part of `CONTRACT`
needs nothing here: a paragraph that opens with a heading in capitals is a topic (`topics`).
"""
from __future__ import annotations

import re

CONTRACT = """\
You are changing an installed canopy app for a person who is not a developer. You never edit the
app's template. You add CHANGES to the app's open DRAFT; the person tests the draft on a sample-data
copy and publishes it. Each change is one operation, POSTed to
/api/workspace-apps/{workspace}/{key}/draft/ops (tool `add_workspace_app_change`). A refused change
comes back as a 422 naming exactly why — fix it and try again. Put the person's own words in
`intent` on every change: it is how the change is explained to them, and how it is carried forward
when the template is updated.

FIRST: if there is no open draft, start one (POST …/draft, tool `start_workspace_app_draft`).

OPERATIONS (the workspace's own things are named x_… — fields, collections, actions, roles — and
pages x-…, so a template update can never collide with them)
  {"op":"add_field","collection":"application","key":"x_visa","field":{"type":"bool","label":"Needs visa sponsorship"}}
      types: text, longtext, email, url, number, bool, enum (options), date, ref (collection), file (accept, max_mb),
      json (max_kb: any JSON value, never matched, ordered, public or mailed)
      Added fields appear on the app's forms and record pages automatically when the action that
      writes them takes them as input (see set_action add_input).
  {"op":"set_action","action":"apply","add_input":["x_visa"]}    let a form collect your own field
  {"op":"set_action","action":"add_candidate","enabled":false}   switch an action off
  {"op":"set_field","collection":"job","field":"department","label":"Team","help":"…","hidden":false,"required":true}
      a template field can be relabelled, explained, hidden (unless required) or made required — never
      renamed, retyped or made optional.
  {"op":"add_option","collection":"application","field":"stage","option":"Phone screen","before":"Interview"}
      only on lists the template marks extensible; always between its fixed first and last options.
  {"op":"set_option","collection":"application","field":"stage","option":"Screen","label":"Recruiter screen"}
  {"op":"set_option", … ,"hidden":true}                           hide an option (not a fixed one)
  {"op":"set_setting","key":"careers_intro","value":"…"}          the app's settings (see manifest.settings)
  {"op":"add_public_field","collection":"job","field":"x_salary_band"}   show your own field publicly (needs admin)
  {"op":"add_collection","key":"x_reference","collection":{"label":"Reference","read":"recruiter","fields":{…}}}
      "encrypted": true on a collection of sensitive data (money, health): records are sealed in the browser under a
      key only people hold, so canopy, its admins and agents (you included) cannot read them. The page's code is the
      same. It gives up what needs the server to read a field: files, refs, public pages, emails, `set`/`then`/`when`,
      jobs. NEVER write your own encryption, passphrase or key screen into a page: use this.
  {"op":"add_action","key":"x_add_reference","action":{"role":"recruiter","op":"create","collection":"x_reference","input":[…]}}
  {"op":"add_role","key":"x_hiring_manager","capability":null,"description":"…"}  (granted by name; needs admin)
  {"op":"fill_slot","page":"candidate","slot":"sidebar","key":"references","code":"function Fill({ record, app }) { … }"}
      put your own component into a SLOT the page declares (manifest.pages[].slots). The page keeps
      receiving template updates; your component keeps its place.
  {"op":"add_page","page":{"slug":"x-offers","title":"Offers","audience":"member","role":"recruiter","code":"function View(props){…}","sources":[…]}}
  {"op":"fork_page","page":"pipeline","code":"function View(props){…}"}
      LAST RESORT: replaces a template page; that page stops receiving template updates. Say so to the person.
  {"op":"add_scenario","scenario":{"name":"A visa question is required on applications","steps":[…]}}
      a check that must pass before publishing. steps: {"act": action, "as": role, "input": {...},
      "record": "@alias", "save": "alias", "expect_error": true?} and {"expect": {"collection", "where", "count"}}.
      Sample records are available as "@alias" (manifest.fixtures `_as`).

CODE (fill_slot, add_page, fork_page) runs in canopy's sandbox: the dynamic-view kit (Card, Table,
Stat, Badge, Form, Input, TextArea, Select, Button, FieldInputs, FieldValues, Slot …), props
{data, app, scope}; app.query(collection, {where, order, limit, after, count}) → the records (see ROWS), app.act(action, {record, input, params}), app.bulk(action, {records, input, params}) for an
action the template marks bulk, app.createMany(action, [input, …], params) → the new records (1 to 200
in one call, all saved or none; the error names the row; not for an action that emails or starts a job), app.link(link, record) → {url} for a record's private link,
app.go(page, params). When the manifest declares `tasks`: app.tasks.query({status, category,
due_after, due_before, template, recurring, q, limit, after}) reads the ONE bound project's tasks by due date, those with
none last, 200 at most: page on as in ROWS (rows.more, then {...same, after: rows.next}). Each row:
key, title, notes, status, category, due, priority, labels, assignee, recurrence, template, last_done,
done_by {name, at} or null, comments [{body, by, at}] the last 3 oldest first, url.
app.tasks.act(name, {key, input}) runs a declared task action as the viewer (app.tasks.declared lists
them). A test copy has made-up ones (`samples.tasks`), never live work. A slot fill is `function Fill({ record, app, ...slotProps })`. Never <form>.

ROWS: a read gives at most `limit` records (100 unless you say, 2,000 at most) and says when it was cut:
rows.more is true and rows.next is where the next page starts. Never show a cut list as if it were all of
it: page on with app.query(c, {...same, after: rows.next}) until rows.more is false, or say there is more.
{count: true} puts how many match on rows.count. A source's rows (data.<alias>) carry more and next too.
Copying the array (map, filter, spread) loses them, so read them first. where matches a value, a list of
up to 200 values (any of; more is refused; an empty list matches nothing, so leave the field out to match
every record), or a range on a number, a date, created_at or updated_at: {size: {gte: 10, lt: 20}}. Order by created_at to see each record once while people add and edit.
In an ENCRYPTED collection the server sees only ids and times, so pages by created_at or updated_at are quick;
a match, a count with a match, or an order on a field makes the page read and open everything, up to 20,000 records.

ERRORS: canopy counts how often each live page is opened and which errors stop it (type, line in the page's code,
version; never the message, who, or a record). get_workspace_app_page_health reads them for a maintainer: look after
publishing. Build a bundle with line breaks kept, or every error is on line 1. An encrypted app's have no line.

SALESFORCE: when the manifest declares `connections`, a page calls
canopy.connection.request({provider: "salesforce", method, path, query?, body?}) ->
Promise<{status, body, text?}> (status is Salesforce's own; refusals reject with a sentence to show).
Reads run any time. A write must start from a click on the page: call it first thing in the onClick
handler (the click only counts for about 5 seconds, so a write after several seconds of awaits is
refused with "This needs a click."). A pointerdown or key press on the page in the last minute also
opens one window, once: so a drag-and-drop's drop, or a write after an awaited dialog, still writes.
Pass allowDuplicates: true on a create or update of one record (POST/PATCH sobjects/...) to save past
Salesforce's duplicate rules ("Create anyway"). One click opens up to 10 minutes and 500 writes within what the
manifest declared; the window closes 120 seconds after the last write. To read and dedup before the
first write, call canopy.connection.begin() first thing in the onClick: it opens the window and resolves
{expires_at, hard_limit_at, writes}. Calls wait their turn, at most 8 at once from a page; one that waits
a full minute rejects with a sentence. Not connected, the message says where and the rejection has
e.connect_url: a button that calls canopy.navigate(e.connect_url) asks the viewer and opens it in a new
tab. Only on a member's page, never a public one and never a draft's test copy.

GOOGLE DRIVE: the same calls with provider "google" reach the VIEWER's own Drive (as "viewer" only),
relative to https://www.googleapis.com/drive/v3/: reads GET files, GET files/<id>, GET
files/<id>/listLabels, and GET files/<id>/content, a file's bytes: body {base64, size}, at most 10 MB (a
native Google Doc or Sheet has none: use docs/ or sheets/); write POST files/<id>/modifyLabels (a click, as any write). Declare paths
with * for the id (files/*/modifyLabels). Query names are limited to Drive's listing ones (q,
pageSize, pageToken, fields, orderBy, spaces, corpora, driveId, supportsAllDrives,
includeItemsFromAllDrives, includeLabels, maxResults). GOOGLE READS: the same account's Gmail,
Calendar, Sheets and Docs, reads only, the path's first segment naming the API: GET gmail/profile,
gmail/messages, gmail/messages/<id>, gmail/threads/<id> (the viewer's mailbox); GET
calendar/calendars/primary, calendar/calendars/primary/events; GET sheets/<id>,
sheets/<id>/values:batchGet (query ranges); GET docs/<id>. GOOGLE WRITES (a click): POST gmail/drafts
(never a send), POST sheets/<id>/values:batchUpdate, sheets/<id>/values/<A1 range>:append,
sheets/<id>:batchUpdate, docs/<id>:batchUpdate, files; declare a custom method as *:verb
(sheets/*/values/*:append). Each API takes only its own query names.
It runs only on an hour of access the viewer grants (never a stored connection): without one the
rejection has e.connect_url, as above. Google is asked only for the permissions this app's declared calls
need, so declare no call the app doesn't make. A file read this way passes through canopy and is not kept.

BROWSER EXTENSION: when the manifest declares `browser` for a member page, the Dimagi Canopy
extension's side panel shows that page beside a matching tab, and there canopy.browser is set
(null everywhere else — always check): canopy.browser.context() -> Promise<{tab: {url, title}} | null>,
canopy.browser.request(name, args) -> Promise<result> for a declared adapter capability (gmail:
read_open_email -> {threadId, messageId, subject, date, from, to, cc, bodyText} or null;
read_open_thread -> every message of the open thread; compose_recipients -> {to, cc, bcc} or null;
start_compose (a new compose, reply or reply-all, filled) and fill_compose (the focused compose's
body/subject) — neither ever sends), canopy.browser.on(event, handler) for a declared event
or "context" (the tab changed), returning an unsubscribe, and canopy.browser.open(url) for an https
URL from a click. ACTS — capabilities that change the page, listed in canopy.browser.acts (gmail:
start_compose, fill_compose) — work only when called straight from a click on the page, like open();
otherwise they reject with e.code "needs_click". A refusal rejects with e.code (no_adapter, not_ready,
unknown_capability, adapter_error, timeout, bad_request, needs_click). The template declares it; a
workspace change cannot, and a template update that adds an act needs a workspace admin.

LOCAL AND SERVER MODES: prefer canopy.google to calling the adapter or the Google API by hand. It
runs a named operation in the page's MODE, which the person chooses in Settings -> Connections
(or canopy.mode.set(mode) from a click): "local" is the tab beside the panel, through the
adapter; "server" is their Google through canopy-web. canopy.mode.current, canopy.mode.available
(['server'] outside the panel), canopy.mode.on(handler). Operations (canopy.google.ops lists each one's modes and args):
gmail.thread({threadId?}) [local, server] -> {mode, threadId, subject, gmailUrl,
messages: [{emailId, from, to, cc, date, incoming, bodyText, bodyComplete}]}; gmail.draft({kind:
"new"|"reply"|"reply_all", threadId?, to?, cc?, bcc?, subject?, bodyText or bodyHtml}) [local, server],
from a click -> {mode, where: "compose" (open on screen, unsaved) | "drafts" (saved), format: "text" |
"html" (bodyHtml is kept as HTML only on the server; the compose on screen takes its text), draftId,
threadId};
gmail.openEmail(), gmail.fillCompose({bodyText, mode?, subject?}), gmail.composeRecipients() [local
only]. Call them as canopy.google.gmail.thread(...) or canopy.google.run("gmail.thread", args).
Nothing ever falls back to the other mode: an operation the mode lacks rejects e.code "not_in_mode",
a local one whose thread or compose isn't on screen "not_on_screen" (canopy.google.can(op) tells you
before you offer it). Each mode still needs its own declaration: the adapter capability in
`browser` for local, the Google calls in `connections` for server (gmail.draft on the server:
GET gmail/threads/* and POST gmail/drafts).

SHARED CODE: a manifest's "shared" is one string of JSX/JavaScript (at most 200 kB) whose top-level functions and
constants every JSX page and slot fill of the app uses by name: put a helper or component there instead of copying it
into each page. It gets React, its hooks and the kit as a page does; no import or export, and no View or Fill of its
own. A page's own declaration of the same name wins, for that page. Its public and link pages get it too, so nothing
private belongs in it. The template's: a workspace change uses it but cannot change it.
The kit has a dialog, exact money (`money`, <Money>, <MoneyInput>), calendar days (`dates`) and a connect prompt
(<ConnectPrompt error={e}/>): the view guide (GET /api/dynamic-views/guide) lists each call.

BUNDLE PAGES: a page with "kind": "bundle" is the template's own static files (an existing web UI:
its "entry" HTML plus JS, CSS, images, fonts, uploaded as `files` with the version, never as a
change). You cannot fork it, fill it or add one; you can retitle it or take it off the menu
(set_page). Its code uses the same calls through window.canopy, which canopy injects ahead of the
page's own scripts: await canopy.ready (-> {app, scope, browser}), then canopy.app.query / act / bulk / createMany /
link / history / upload / tasks, canopy.connection.request, canopy.browser, canopy.mode, canopy.google, canopy.page, and
canopy.open(page, params, {newTab}) to open another page of the app by slug or by its entry path
("kanban/kanban.html?id=5"). It has no storage, no network but its own files, no eval, no
alert/confirm/prompt and no popups (docs/architecture/workspace-apps.md § Bundle pages).
Write <html data-canopy-theme> to get canopy's look: its colours as CSS variables in both themes (--background,
--foreground, --card, --muted-foreground, --primary, --border, --destructive, --radius, …; canopy sets `.dark` on
<html>), its font and its form controls. The page's own CSS wins. Copy none of it into the bundle.
canopy.connection.prompt(error, into, {title?}) draws canopy's "connect your account" box into an element (or a
selector) for the error a call to a connected account rejected with; prompt(null, into) clears it.

OUTSIDE THE FRAME (JSX and bundle pages alike; each checked by canopy, each a Promise that rejects with
the reason): canopy.open("https://…") opens an https address in a new tab, from a click (an https
<a href> in a bundle page does the same); app.go(page, params, {newTab: true}) opens another page of
the app in a tab, from a click; canopy.page.setParams({board: "7"}) rewrites this page's URL
parameters in canopy's address bar with no reload (app.params follows; "draft" is canopy's own);
canopy.clipboard.write(text) copies, from a click; canopy.download(name, mime, data) saves a file
(text, ArrayBuffer, Uint8Array or Blob, up to 25 MB), from a click.
canopy.pdf.text(data, {password?}) reads a PDF (ArrayBuffer or Uint8Array, 10 MB, 300 pages) inside the
page, sent nowhere -> {scanned, pages: [{number, width, height, lines: [{y, text, cells: [{x, right,
text}]}]}]}: points from the top left, a cell being text with no wide gap in it, so a column's value;
`scanned` means pictures only, no text. Rejects with e.code needs_password, wrong_password, too_large,
too_many_pages or unreadable (a bundle page also: unavailable). A member page may declare
"layout": "full" to be drawn at the whole viewport with no canopy header, its frame scrolling itself,
or "chrome": "collapsible" to keep canopy's header but let it fold away as the person scrolls down
(back on scroll up, or from the header's toggle, remembered per app). An app with many pages may
declare a top-level "menu": {"primary": [slugs shown as tabs], "groups": [{"label": "Log", "pages":
[slugs]}]}; a page it leaves out goes under "More". Without it canopy shows the tabs that fit and puts
the rest under "More"; on a phone the pages are one menu named after the current page.
An app whose manifest declares "ai": {"purpose": "<what its pages use the model for>"} may call
canopy.ai.complete({model: "fast" | "smart", system, messages: [{role, content}], max_tokens,
json_schema, tools, web_search, feature}) from a member page: canopy calls its own model as the
viewer (aliases only, never a model id; logged and rate-limited per viewer) and answers
{text, content, stop_reason, model, usage, json?}. Public and link pages cannot.

MADE-UP ANSWERS ("samples", top level, template-only): a draft's test copy reaches nothing real, so declare
what its pages are told instead, and the whole app can be tried before anyone approves it:
"samples": {"connections": [{"provider": "salesforce", "method": "GET", "path": "query", "query": {"q":
"*FROM Contact*"}, "answer": {"status": 200, "body": {…}}}, {"provider": "google", "method": "GET", "path":
"files/*", "refuse": "You can't open this file."}], "ai": [{"feature": "summary", "contains": "renewal",
"answer": {"text": "…"}}], "tasks": [{"title": "…", "due": "$today+3", "status": "todo"}]}. The first entry
that fits answers: `query` values take * for any text, `contains` is text in the body (or the AI request), and
an AI answer is text, json or tool_use ({name, input}). A connection entry must be a call `connections`
declares. A call nothing fits is refused in the page with a sentence naming the sample to add. Invent every
name and number: never copy a real record into them. Live pages never see samples.

DATES IN MADE-UP DATA: never write a fixed date that should look current; it goes stale. In `fixtures`, `samples` and
`scenarios` a value that is, whole, "$today", "$today+14" or "$today-3" is that many days from the day the test copy
was made (UTC), and "$today+1T09:00:00Z" a time on that day. Inside a longer sentence it stays as written, and a
misspelt one ("$today + 1") is refused. A check may use it too: {"where": {"due": {"gte": "$today"}}}.

PRACTICE MODE: "Practice" in the app's header opens the LIVE version on its `fixtures` and `samples` (or empty, to try
real files), for one person alone, under a banner on every page; it is deleted on leaving or after 12 hours. So never
build a practice mode, demo switch or test records into an app: declare rich fixtures and samples. app.practice is true
there and app.draft in a draft's test copy, only for a page that must word something differently. Fixtures of an
encrypted collection, and what someone enters or drops in while practising, stay in their browser, and the banner's
"Try its locking screens" plays set-up, unlock, a new version, letting someone in and changing the key with test keys.
Over the API: start_workspace_app_practice, then pass its id as `practice` where a route takes `draft`.

HOST EVENTS: a member page may be framed on another site (a host site the workspace registered,
docs/architecture/embedding-app-pages.md). The template declares what the page may tell that site:
top-level "host_events": [{"name": "start-run", "label": "Start a build run", "description": "…",
"payload_schema": {…}}] (at most 10; names are lowercase letters, digits and hyphens). The page checks
canopy.host.available (true only when framed by a host) and calls canopy.host.emit(name, payload) from
a click (like a write), with a JSON payload of at most 1 MiB; an undeclared name, no click, or no host
rejects with a sentence to show. On canopy itself canopy.host.available is false: show your own
fallback. An event carries no authority; the host checks everything again. A workspace change cannot
add one, and a template update that adds one needs a workspace admin.

A PAGE'S CODE is at most 500,000 bytes (a slot fill 200,000). Past 250,000 bytes, and when code looks
shortened, the answer to a publish, a draft's review and an install carry `warnings`: read them. Publish
code as it was written, never minified to fit: people review it, and changes are made to the published
copy. Split a page that grows, or make it a bundle page. To read an app without every page's code, ask
get_workspace_app with code=<page slug>.

WHAT THE TEMPLATE DECLARES (read it in the manifest; a workspace change cannot add these):
  an action's `when` (it applies only to a record in that state — offer the button only then),
  `actor_field` (only the person the record names may run it: an approver approves), `offered` (what
  the person picks must be one of the lines the record holds in a field: the interview times they were sent),
  `params` (values it uses but never stores, e.g. an email's wording), `then` (records the app writes after it), and
  `links` (a private page for one record — a candidate picking a time), and `tasks` (which canopy
  tasks the pages act on; its project is a setting, and changing that setting needs an admin). A field with `read` is
  readable by that role only (self-ID answers: compliance) and is absent for everyone else: never
  show it, mail it or copy it into another field. `retention` rules anonymize records on a clock.
  A collection's `scope` narrows it to records: a member sees only the jobs (and their candidates)
  whose team they are on, so a query can return fewer rows than exist — say "none you can see",
  never "none". An effect's `delay_param` holds its email back that many hours.

EMAIL (an action's `effects`; docs/architecture/app-email.md). An action WRITES its emails; canopy sends them
  at least 2 minutes later, or holds or refuses them, so a page never says "sent": show the action's `_effects[].status`,
  or the same in the record's history, which follows what became of it. Email is off for every app until a workspace
  admin, a person, reads its messages and turns it on (…/customize/email); a new or changed message is held until
  an admin allows it. You cannot turn it on or allow a message: tell them to. Write messages that pass:
  - every `{{placeholder}}` filled, or written `{{field?}}` when it may be blank (its whole line is then left out);
  - a message a visitor or link holder sets off, to an address a visitor typed, has fixed wording: no name, no note;
  - links only to your private `link`, to a `url` field a member fills, or to hosts in the manifest's
    `email: {"hosts": [...]}`; no shorteners;
  - an invite's `ics` names a `timezone_field` (Europe/London), or it is held each time; `ics.cancel` takes it back;
  - an effect's `when` may look one ref away (`{"application.do_not_email": false}`); `why` finishes "You got this
    because …"; `reminder: true` when the same words may rightly go twice.
  Own words, a typed address or a bulk over 5 records make canopy ask the person first (409 `confirm-email`): its own
  dialog does it; a page needs no change and an agent cannot answer.
  A page that offers an email reads `app.emailOn` (useApp()) and says so when it is false; a setup step may check
  `{"email": true}`, done once an admin turned the app's email on.

LIMITS: canopy refuses what is over one and says so; it never shortens it. Up to 24 collections, 60 fields in
one, 150 actions, 30 pages. A label or title 120 characters, a help text 300, the app's description 2,000, a
version's `note` 300, a change's `intent` 1,000. A delayed email waits at most 336 hours (14 days): offer no
longer choice. One person may upload 20 files an hour to an app. One request carries at most 2.5 MB, so a
bundle's files go in batches (POST /api/workspace-app-bundles/{workspace}/blobs) and one file is at most about 1.9 MB.

A WHOLE NEW VERSION: changes never reach an app's `connections`, `browser` or `host_events`. For an app the
workspace installed from its own manifest, a maintainer (a person or an agent an admin named on
…/maintainers) publishes the whole manifest, pages included, as a new version: POST
/api/workspace-apps/{workspace}/{key}/versions (tool `publish_workspace_app_version`) with
{manifest, note}. The manifest's `changelog` says what THIS version changes (at most 5,000 characters;
longer is refused). It is validated like an install, must pass its scenarios, and goes live at once
(any earlier version can be restored). A maintainer at the `content` level gets a 403 naming each
change to who can see or do what; that needs the `permissions` level or an admin. A NEW thing counts
too, in a version or a draft: an action that deletes, emails people or writes records after itself
(`then`), a role's first write to a collection, a collection every member reads.

TRY IT FIRST: that is the normal way to release a whole version.
  1. start_workspace_app_draft with {manifest, note, files?} opens it as a draft, on a test copy of its
     `fixtures`, with its scenarios already run. Nothing live changes, and the test copy reaches no
     Salesforce, Google, AI model, tasks or email: it answers from the manifest's `samples`.
     Sent again, it replaces that draft with a new one.
  2. Read the answer: `review.checks` (every scenario), `review.template_change.risks` (what the version
     changes about what the app reaches and who can see or do what; tell the person each one) and
     `review.quarantine` (the workspace's own changes that no longer fit). Open the pages with
     ?draft=<id> and use them.
  3. publish_workspace_app_draft with {digest}, the `digest` of the draft you tried. It publishes exactly
     that: a draft changed since is a 409. discard_workspace_app_draft leaves nothing behind.
publish_workspace_app_version goes straight to live: use it for a build that has already been tried.
For an app kept in a repo, `canopy app check | preview | publish <folder>` does all of this, with a picture of
each page on a desktop and a phone and the errors it raised.

ALWAYS: one change per request item; tell the person in plain words what you changed and that they
should open the draft's test copy and try it before publishing. Never claim it is live. If you were
asked onto the draft by a maintainer (an agent helping), you may read, change, test and check this
draft only; publishing is theirs, and a 403 on publish is that rule, not a fault.
"""

_HEADING = re.compile(r"\n\n(?=([A-Z][A-Z'-]*(?: [A-Z][A-Z'-]*)*)(?=[ :(]))")

#: The parts every change needs, in `CONTRACT`'s order. Any other is a topic, listed and asked for by name.
CORE = ("FIRST", "OPERATIONS", "CODE", "WHAT THE TEMPLATE DECLARES", "LIMITS", "ALWAYS")


def topics() -> dict[str, str]:
    """`CONTRACT` in its named parts, in order. The opening has no heading: "START"."""
    parts = _HEADING.split(CONTRACT)
    return {"START": parts[0], **{parts[i]: parts[i + 1].strip() for i in range(1, len(parts), 2)}}


def brief_contract() -> str:
    parts = topics()
    more = [name for name in parts if name not in ("START", *CORE)]
    return "\n\n".join([parts["START"], *(parts[name] for name in CORE if name in parts),
                        "MORE TOPICS, each asked for with topic=<name> when the work touches it: " + "; ".join(more) + "."])


def _plain(value):
    """Without what is empty or off, and without `origin` where it is the template's."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()
                if v not in (None, "", [], {}) and v is not False and not (k == "origin" and v == "template")}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _page(p: dict) -> dict:
    fills = {slot: [{"key": f.get("key"), "code_bytes": len((f.get("code") or "").encode())} for f in fl]
             for slot, fl in (p.get("fills") or {}).items() if fl}
    return {**_plain({k: v for k, v in p.items() if k not in ("code", "fills")}),
            **({"code_bytes": len(p["code"].encode())} if p.get("code") else {}), **({"fills": fills} if fills else {})}


def summary(m: dict) -> dict:
    """The manifest to work from: every collection, field, action, setting and page, and no code, sample
    records, check steps, store listing or release notes."""
    left_out = ("pages", "fixtures", "scenarios", "listing", "changelog", "bundle", "shared", "samples")
    fixtures = {c: {"count": len(rows), "as": [r["_as"] for r in rows if isinstance(r, dict) and r.get("_as")]}
                for c, rows in (m.get("fixtures") or {}).items()}
    return {**_plain({k: v for k, v in m.items() if k not in left_out}),
            "pages": [_page(p) for p in m.get("pages") or []], "fixtures": fixtures,
            "scenarios": [s.get("name") for s in m.get("scenarios") or []],
            **({"shared_bytes": len(m["shared"].encode())} if m.get("shared") else {}),
            **({"samples": sorted(m["samples"])} if m.get("samples") else {})}


def one_page(m: dict, slug: str) -> tuple[dict | None, dict]:
    """The page called `slug`, whole, and the manifest beside it: only the code every page shares, which its
    own code may call."""
    page = next((p for p in m["pages"] if p["slug"] == slug), None)
    return page, {"shared": m["shared"]} if page and m.get("shared") else {}


LEFT_OUT = ("This is the brief guide. A page's `code_bytes` stands for its code: ask with page=<slug> (it brings the app's `shared` code too). Sample records are "
            "counted, with the aliases a check may name; checks are named; what is empty or off is not listed. "
            "Without `brief` you get the whole manifest.")
