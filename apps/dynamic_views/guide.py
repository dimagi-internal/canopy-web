"""What an author (usually an agent, over MCP) needs to write a view cold.

Served by `GET /api/dynamic-views/guide/` together with the catalog. Keep it in
step with the frame runtime (`frontend/src/dynamicViews/frame/`) — the props,
the `canopy` API and the kit named here are exactly what the frame provides.
"""
from __future__ import annotations

CONTRACT = """\
A dynamic view is JSX that defines `function View(props)`. canopy compiles it and runs it in a
sandboxed frame inside the workspace (or project) page, and draws what it returns.

PROPS
- props.data[alias]   the result of each declared source, read before the first draw.
                      A source that failed arrives as {"error": "<why>"} under its alias.
- props.scope         {workspace: {slug, name}, project: {handle, name} | null,
                       view: {id, slug, title, version}, viewer: {email, name}}
- props.canopy        the only way out of the frame:
    canopy.read(model, {params?, path?}) -> Promise<json>   any catalog model, on demand
    canopy.refresh()                     re-read every declared source (props.data updates)
    canopy.navigate(path)                open a canopy page: "/tasks/CON-12", "/projects/<handle>"
                                         (relative to the workspace) or "/w/<ws>/..."
    canopy.open(url) -> Promise          an https address in a new tab, from a click (no confirm step)
    canopy.clipboard.write(text) -> Promise   copy text, from a click
    canopy.download(name, mime, data) -> Promise<{name}>  save a file (text, ArrayBuffer, Uint8Array
                                         or Blob, up to 25 MB), from a click
    canopy.pdf.text(data, {password?}) -> Promise<{scanned, pages: [{number, width, height, lines: [{y,
                                         text, cells: [{x, right, text}]}]}]}>  a PDF's text (ArrayBuffer
                                         or Uint8Array, 10 MB, 300 pages), read in the view and sent
                                         nowhere; e.code needs_password, wrong_password, unreadable, ...
    canopy.runAgentTask({agent, name, input, output_schema, instructions?, timeout_s?, routing?,
                         onStatus?}) -> Promise<result>
                                         give an agent a task the view DECLARES (AGENT TASKS below)
                                         and resolve with its result; rejects with the reason when
                                         it fails, is cancelled, times out or the viewer may not
                                         give that agent tasks
    canopy.connection.request({provider, method, path, query?, body?, as?, agent?}) -> Promise<{status, body}>
                                         a Salesforce or Google Drive call the view declares (see
                                         SALESFORCE CALLS, GOOGLE DRIVE CALLS)
    canopy.connection.begin() -> Promise<{expires_at, hard_limit_at, writes}>
                                         open this click's window before any write (see SALESFORCE CALLS)
    canopy.agentTask(id) -> Promise<task>  re-read a task this view started (status, error, ...)
    canopy.tasks.act(key, action) -> Promise<task>
                                         on a PROJECT view: mark one of its project's tasks "done", or
                                         "reopen" it, as the viewer, from a click (TASK ACTIONS below)
    canopy.googleAccess.start({agent, account?, services?: ["gmail"], minutes?: 60, purpose?})
                                         -> Promise<{ok, account, until}>  the VIEWER lends an agent
                                         the view declares tasks for their own Google account for
                                         1-60 minutes, without leaving the page: canopy explains it
                                         in its own dialog and opens Google in a small window. No
                                         refresh token: it ends by itself (read `my_connected_accounts`
                                         for `session_until`). Rejects when they cancel.
    canopy.googleAccess.end({agent, account?})  end it now
    canopy.connections.connect({agent, provider, minutes?, ownerTurnsOnly?})
                                         the VIEWER connects their own account and lends it to an agent
                                         the view declares tasks for: this page leaves for the provider's
                                         sign-in and canopy's connection page (the agent offered, limits shown,
                                         their passkey) and comes back here. `minutes` 5-10080 ends it by
                                         itself and revokes it; `ownerTurnsOnly` keeps it to turns they
                                         started. Read `my_connections` for its state and `expires_at`.
    canopy.connections.connect({agent, provider, temporary: true})
                                         the same, for about an hour and with no passkey or sharing: the
                                         viewer signs in at the provider and comes back here, and the agent
                                         gets the token only on turns they start. It can't be renewed, so they
                                         sign in again when it runs out. Google only. Read `temporary` in
                                         `my_connections` (`{id, provider, workspace, agent, account_label,
                                         expires_at}`); disconnect ends it with the same call below.
    canopy.connections.outcome() -> Promise<{provider, status, reason} | null>  how the connect that
                                         brought them back here went (a failure's `reason` is a code; for
                                         `no_vault_key`, canopy.navigate("/settings#vault-key") sets one up)
    canopy.connections.disconnect({id, agent}) -> Promise<{outcome}>  end one the viewer lent `agent`:
                                         a machine, or canopy-web, revokes it at the provider
    canopy.page.setState(obj)            tell canopy's chat panel what the view shows now (plain JSON, at
                                         most 64 KB; replaces the last). The agent in the panel reads it.
    canopy.page.registerAction(name, run, {description, parameters})  offer the panel's agent an
                                         action: `run(args)` runs here, as the viewer (throw to refuse,
                                         return JSON to answer). Give `parameters` (JSON-Schema) or the
                                         agent cannot call it. At most 20; gone when the page closes.
    canopy.page.unregisterAction(name)   withdraw one
    canopy.page.ask(text)                from a click: open the panel with this question
- Plain <a href="/tasks/CON-12"> links work too: the frame routes them through navigate.

THE CHAT PANEL (canopy.page.*; only when the view is the page, /w/<ws>/views/<slug>, not on a
project page drawing several). The panel offers the agents of the view's workspace. An action can
do only what the view can do, as the viewer, while the page is open. Keep anything the person must
decide themselves (sending, applying changes, connecting an account) as a button the person
presses, and never offer it as an action: let the agent change what the screen proposes, not do it.
Call setState again whenever the screen changes (after the agent's own actions too).

SOURCES (declared on the view, read for it as the viewer before it draws; `example_sources` beside
this contract are the example's)
  [{"alias": "open", "model": "tasks", "params": {"category": "started,unstarted", "limit": 200}},
   {"alias": "proj", "model": "project", "path": {"handle": "unga-2026"}}]
- `model` is a catalog name; `params` only the parameters the catalog lists for it.
- `path` fills the model's path parameters. On a PROJECT view, `handle` may be omitted: it is the
  view's own project. `{workspace}` is always the view's own workspace and is never yours to set.
- Each model returns exactly what its REST route returns (see /api/docs/ for the schema): most lists
  are a plain JSON array (tasks, projects, agents, members); a few are a page ({"items": [...]}).
  Read one with canopy.read first if unsure of its shape.

AGENT TASKS (the one thing a view may make happen; docs/architecture/agent-tasks.md)
- Declare each task the code may start on the view: "agent_tasks": [{"agent": "bailey",
  "name": "gmail-triage.review"}]. The agent must be in the view's workspace and one its author may
  give tasks to. canopy refuses any runAgentTask whose {agent, name} is not declared.
- The task runs AS THE VIEWER: canopy starts it with the viewer's own session, so the server's own
  gate decides — a workspace viewer (or anyone the agent does not take work from) gets the refusal
  as a rejected promise. Show its message.
- `output_schema` is the JSON Schema of the result; the agent's answer is validated against it, so
  the promise resolves with JSON of exactly that shape. `input` is any JSON (at most 1 MiB).
  `timeout_s` 30-3600 (default 900). `name` names the agent's skill (`gmail-triage.review`).
- `onStatus(task)` is called as the task moves: {id, status: "queued"|"running"|"done"|"failed"|
  "cancelled", error, notes, ...}; when it is done, `notes` is what the agent said beside the result
  (a figure it doubts, a source it could not read; "" for nothing): show it with the result. Keep task.id to show progress. Leaving the page cancels a running task.
- Example:
    const [rows, setRows] = useState(null), [status, setStatus] = useState("")
    async function review() {
      try {
        const out = await canopy.runAgentTask({
          agent: "bailey", name: "gmail-triage.review", input: { count: 50 },
          output_schema: { type: "object", required: ["rows"], properties: { rows: { type: "array" } } },
          onStatus: (t) => setStatus(t.status),
        })
        setRows(out.rows)
      } catch (e) { setStatus(e.message) }
    }

TASK ACTIONS (a project view changing its own project's tasks, without opening each task page)
- Declare the moves the code may make on the view: "task_actions": ["done", "reopen"] (either or
  both; nothing else). Only a view on a project may declare them, and only its workspace's editors
  may write such a view. canopy refuses any canopy.tasks.act whose action is not declared.
- canopy.tasks.act(key, action) marks the task `key` ("CON-12") done, or reopens a done or declined
  one (back to todo), and resolves with the task as it now is ({key, title, status, ...}, the shape
  of a `tasks` read). It runs AS THE VIEWER: the task must be in the view's project, and the viewer
  must be able to change it on its own page (an editor of the workspace, or its assignee) — anyone
  else gets the refusal as a rejected promise. Show its message. It never starts an agent's turn,
  and the task's history names the viewer.
- It must start from a click on this screen, as a Salesforce write does: call it straight from an
  onClick handler. Otherwise it rejects with a sentence and nothing is sent. A view that has not
  been saved yet cannot call it.
- Example, a list where each row is marked done in place:
    <Table rows={tasks} columns={[
      { key: "title", label: "Proposed email" },
      { key: "status", label: "", render: (t) => t.status === "done"
          ? <Button size="sm" onClick={() => canopy.tasks.act(t.key, "reopen").then(canopy.refresh)
              .catch((e) => setError(e.message))}>Reopen</Button>
          : <Button size="sm" tone="primary" onClick={() => canopy.tasks.act(t.key, "done").then(canopy.refresh)
              .catch((e) => setError(e.message))}>Done</Button> },
    ]} />

GLOBALS (no imports — the code is not a module)
- React, and its hooks as bare names: useState, useEffect, useMemo, useCallback, useRef.
- The kit, styled in canopy's look:
    <Card title? actions?>…</Card>            a bordered panel
    <Stat label value hint? tone?/>          a big number; tone: "default"|"success"|"warning"|"destructive"
    <Table rows columns={[{key, label, render?(row), align?, compare?(a, b)}]} empty?/>   dense, sortable by header
    <Badge tone?>text</Badge>
    <BarChart data={[{label, value}]} height?/>   a simple horizontal bar chart
    <Link to="/tasks/CON-1">text</Link>
    <Empty>nothing here</Empty>, <Loading/>
    Grid({cols, children}) and Stack({gap, children}) for layout.
    Form controls (a view rarely needs them; a workspace app's pages write with them):
    <Form onSubmit>…</Form>                  NOT <form>: the sandbox has no allow-forms, so a <form>
                                             never submits. Checks fields' own validity, then onSubmit().
    <Button tone? size? type?="submit" onClick? confirm?/>   tone: "default"|"primary"|"destructive";
                                             confirm="Send it?" asks inline first. NEVER window.confirm/alert/prompt:
                                             the sandbox has no allow-modals, so confirm() is silently false.
    <Input label? value onChange={(v) => …} type? required?/>, <TextArea …/>,
    <Select label? value onChange options={["a", {value, label}]}/>   onChange gets the VALUE.
    <Dialog title onClose actions? size?="sm"|"md"|"lg">…</Dialog>   a dialog over the page, drawn while your
                                             state says it is open; ✕ and Escape call onClose. It opens where the
                                             person is looking, however tall the page. Never build your own overlay.
    <Money value currency?="USD" places?/>, <MoneyInput label? value onChange={(v) => …} required?/>   the input
                                             takes "1,234.50" or "(12.30)" and gives "1234.50", or null while it
                                             is not an amount (a <Form> then does not submit).
    <ConnectPrompt error={e} title?/>        what canopy.connection or canopy.google rejected with: its reason and,
                                             when connecting would fix it, the button. Draws nothing for null.
- money: exact decimals, never floating point. Amounts go in as text or numbers and come out as text ("12.30");
  a blank one is nothing. money.add(a, b, …), .sum(rows, r => r.amount), .subtract(a, b), .times(a, factor) (not
  rounded), .round(a, places = 2), .divide(a, b, places = 2), .split(total, n) (shares that add up exactly),
  .compare(a, b) (-1, 0, 1), .parse(text) (throws when it is not an amount), .format(a, {currency, places}),
  .number(a) for a `number` field. Never add amounts with + or test them with ===. Sort a column of them with
  {key, label, align: "right", compare: (a, b) => money.compare(a.amount, b.amount)}.
- dates: a `date` field is a day, "2026-03-05", with no time zone; new Date() on it shows the day before in the
  Americas. dates.today(), .add(day, {days, weeks, months, years}), .daysBetween(from, to), .startOfMonth(day),
  .endOfMonth(day), .isDay(value), .dayOf(moment), .format(day or moment, "medium"|"short"|"long"|"full"|"month"|
  "day"|"time"|"datetime").
- A name of your own wins over the kit's: a page that declares its own Dialog or money keeps it.
    Only on a workspace app's page (they read the app; a view has none): FileInput, FieldInput,
    FieldInputs, FieldValues, Slot — see the app guide (GET /api/workspace-apps/{ws}/{key}/guide).
- Tailwind utility classes that canopy itself uses, and canopy's semantic colours:
  bg-card, bg-muted, text-foreground, text-muted-foreground, border, text-success,
  text-warning, text-destructive. Never raw palette colours (stone-*, red-*).

SALESFORCE CALLS
- Declare the calls the code may make on the view: "connections": [{"provider": "salesforce",
  "as": "viewer", "reads": [{"method": "GET", "path": "query"}], "writes": [{"method": "PATCH",
  "path": "sobjects/Lead/*"}]}]. `as` is "viewer" (the viewer's own connection) or "shared" (an
  agent's shared connection, with "agent": "<slug>" naming an agent in the workspace).
- A path is relative to the Salesforce API root, in plain form: no dots, queries or encoding. `*`
  stands for exactly one segment. A write names its object exactly (sobjects/Lead/*, never
  sobjects/*/*), and a flow or Apex write names the exact flow or class. People, permissions and
  code objects (User, Profile, PermissionSet, ApexClass, ...) are never writable. Running a report
  (POST analytics/reports/*) is a read.
- Every line is checked on save against the allowlist and refused with a sentence naming it; at most
  5 entries and 50 lines each.
- Call: canopy.connection.request({provider: "salesforce", method, path, query?, body?, as?, agent?})
  -> Promise<{status, body}>. `status` is Salesforce's own, also when it refused the call (a 400 is a
  resolved answer; look at it). canopy refuses in a sentence (not connected, not declared, over the
  limit, ...) as a rejected promise: show its message. Query values are text. Not connected, the
  message says where ("Connect Salesforce in Settings → Connections.") and the rejection also has
  e.connect_url. A frame can't go there itself: offer a button that calls canopy.navigate(e.connect_url),
  which asks the viewer and opens it in a new tab.
- Calls wait their turn: at most 8 at once from a page, the rest first come, first served. Fire as many
  reads in parallel as you like; a call that waits a full minute rejects with a sentence.
- A READ can run any time. A WRITE must start from a click on this screen: call it straight from an
  onClick handler, never on load or on a timer. The page checks for the click itself and rejects
  "This needs a click." otherwise. The click only counts for about 5 seconds, so the write must be
  the first thing the handler does: a write that comes after several seconds of awaits in the same
  handler is refused. One click opens up to 10 minutes and 500 writes within what the screen declared (a screen whose
  only writes are Drive label changes gets an hour, 20000 writes, 15 minutes idle; begin() says which);
  later writes in that window need no new click. The window closes 120 seconds after the last write
  (reads don't count), so keep writing or click again. To read and dedup before the first write, call
  canopy.connection.begin() first thing in the onClick instead: it opens the window and resolves
  {expires_at, hard_limit_at, writes} (what can be written now), and the first write must then come
  within 120 seconds. A view that has not been saved yet cannot call ("Save this view to use
  connections.").
- The answer is {status, body, text?}: `body` is Salesforce's JSON; when its answer was not JSON,
  `body` is null and `text` holds the start of it.
- Example, a read and a click-driven write:
    const [leads, setLeads] = useState(null);
    useEffect(() => {
      canopy.connection.request({provider: "salesforce", method: "GET", path: "query",
        query: {q: "SELECT Id, Name, Status FROM Lead WHERE OwnerId = '005...' LIMIT 20"}})
        .then((r) => setLeads(r.body.records)).catch((e) => setError(e.message));
    }, []);
    <Button onClick={() => canopy.connection.request({provider: "salesforce", method: "PATCH",
      path: "sobjects/Lead/" + lead.Id, body: {Status: "Contacted"}})
        .then(() => canopy.refresh()).catch((e) => setError(e.message))}>Mark contacted</Button>

GOOGLE DRIVE CALLS
- The same canopy.connection.request and begin(), with provider "google", on the VIEWER's own Google
  account only (as "viewer"; "shared" is refused). Paths are relative to
  https://www.googleapis.com/drive/v3/, and these are all there are:
    reads:  GET files (list; query q, pageSize, pageToken, fields, orderBy, spaces, corpora, driveId,
            supportsAllDrives, includeItemsFromAllDrives, includeLabels), GET files/<id>,
            GET files/<id>/listLabels (query maxResults, pageToken, fields)
    writes: POST files/<id>/modifyLabels, body {labelModifications: [...]} (a click, as any write)
  Any other query name (alt, uploadType, ...) is refused. Declare them with * for the id:
  "connections": [{"provider": "google", "as": "viewer",
    "reads": [{"method": "GET", "path": "files"}, {"method": "GET", "path": "files/*"},
              {"method": "GET", "path": "files/*/listLabels"}],
    "writes": [{"method": "POST", "path": "files/*/modifyLabels"}]}]
- Gmail, Calendar, Sheets and Docs, reads only, on the same account: the path's first segment names
  the API and the rest is under its root.
    gmail/profile, gmail/messages (q, maxResults, pageToken, labelIds, includeSpamTrash, fields),
    gmail/messages/<id>, gmail/threads/<id> (format, metadataHeaders, fields) — the viewer's mailbox
    calendar/calendars/primary, calendar/calendars/primary/events (q, timeMin, timeMax, singleEvents,
    orderBy, maxResults, pageToken, timeZone, showDeleted, updatedMin, iCalUID, fields)
    sheets/<id> (fields), sheets/<id>/values:batchGet (ranges — repeat it as a list —, majorDimension,
    valueRenderOption, dateTimeRenderOption, fields)
    docs/<id> (fields, suggestionsViewMode)
  Declare each as a read with * for the id (gmail/messages/*, sheets/*/values:batchGet).
- Writes (each a click, as any): POST gmail/drafts (body {message: {raw, threadId?}}; a draft or a
  reply, never a send), POST sheets/<id>/values:batchUpdate (query valueInputOption...), POST
  sheets/<id>/values/<A1 range>:append (valueInputOption, insertDataOption), POST
  sheets/<id>:batchUpdate, POST docs/<id>:batchUpdate, POST files (a new file's metadata). Declare a
  custom method with *:verb: sheets/*/values/*:append, docs/*:batchUpdate, sheets/*:batchUpdate.
  The workspace's Google app must ask for each API's scope (Read mail, Write drafts, Read calendars,
  Read files in Drive, Read and change spreadsheets, Read and change documents, Create files in Drive).
- It never uses a stored Google connection: only an hour of access the viewer grants for their own
  screens. Without one (or once it ends) the call rejects with code "not_connected" (or
  "session_ended") and e.connect_url: offer a button that calls canopy.navigate(e.connect_url) in
  its click; the page goes to Google in the same tab, with no extra prompt, and comes back to this
  page, where the viewer tries again. Nothing renews it. A workspace with no Google app rejects with code
  "not_configured" and no connect_url: show its message (an admin sets the app up in Settings →
  Connections); there is nothing for the viewer to click. The
  workspace's Google app must ask for "See and change file details and labels in Drive" (an admin,
  in Settings → Connections).
- Example, a folder's children: canopy.connection.request({provider: "google", method: "GET", path:
  "files", query: {q: "'" + folderId + "' in parents and trashed = false", fields:
  "nextPageToken, files(id, name, mimeType, labelInfo)", includeLabels: labelId, supportsAllDrives:
  "true", includeItemsFromAllDrives: "true", pageSize: "1000"}}).

RULES (the frame enforces them; breaking one fails, it is not "best effort")
- No network: fetch, XHR, WebSocket and remote images are blocked by the frame's CSP.
  Everything comes through props.data, canopy.read, canopy.runAgentTask, canopy.connection.request
  or canopy.tasks.act.
- No writes, except starting an agent task the view declares, the Salesforce or Drive writes it declares
  (only from a click) and the task moves it declares (only from a click): the catalog is read-only,
  canopy.runAgentTask is refused for any {agent, name} not in the view's agent_tasks,
  canopy.connection.request for any call not in its connections, and canopy.tasks.act for any
  action not in its task_actions.
- No storage, cookies or access to the page around the frame.
- What a view shows, its viewers may see — and so may its author. Read only what the view needs.

STYLE
- Dense and readable: tables, not cards of cards. Lead with the number or the list that matters.
- Handle empty and error states for every source.
"""

EXAMPLE = """\
function View({ data, scope, canopy }) {
  if (data.open?.error) return <Card title="Open work"><Empty>{data.open.error}</Empty></Card>;
  const tasks = Array.isArray(data.open) ? data.open : [];
  const byAssignee = {};
  for (const t of tasks) {
    const who = t.assigned || t.assignee_email || "Unassigned";
    byAssignee[who] = (byAssignee[who] || 0) + 1;
  }
  const bars = Object.entries(byAssignee)
    .map(([label, value]) => ({ label, value }))
    .sort((a, b) => b.value - a.value);
  return (
    <Stack gap={4}>
      <Grid cols={3}>
        <Stat label="Open tasks" value={tasks.length} />
        <Stat label="People with work" value={bars.length} />
        <Stat label="Scope" value={scope.project ? scope.project.name : scope.workspace.name} />
      </Grid>
      <Card title="Open tasks by assignee"><BarChart data={bars} /></Card>
      <Card title="Open tasks" actions={<button className="text-sm underline" onClick={canopy.refresh}>Refresh</button>}>
        <Table
          rows={tasks}
          columns={[
            { key: "key", label: "Key", render: (t) => <Link to={`/tasks/${t.key}`}>{t.key}</Link> },
            { key: "title", label: "Title" },
            { key: "status", label: "Status", render: (t) => <Badge>{t.status}</Badge> },
          ]}
          empty="No open tasks."
        />
      </Card>
    </Stack>
  );
}
"""

EXAMPLE_SOURCES = [
    {"alias": "open", "model": "tasks", "params": {"category": "started,unstarted", "limit": 200}},
]
