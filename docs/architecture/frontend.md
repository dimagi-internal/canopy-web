# Frontend: design system, themes, and the PWA shell

How the React SPA (`frontend/`) is styled and how it is served so a deploy is never hidden behind a stale cache. Deployment of the container itself is in [`deploy.md`](deploy.md).

## UI style

App UI is **dense and readable: tables, not cards.**

A core object's page (agent settings, workspace settings, a runner, a vault) is
built from `components/objectPage/` — `ObjectPage`, `ObjectTabs`, `Section` /
`Setting` — so they share one frame and one tab row, and improving the style is
one change (`pages.md` § One editor per object).

## API clients and errors

- Every `src/api/*` module calls the server through `apiV2` (`src/api/client.v2.ts`), so it gets the `/api/w/{ws}` rewrite, the 401 login bounce and the passkey step-up retry. Response types alias `components['schemas'][...]` from `generated.ts`; only free-form JSON fields (a review's `request_json`, a narrative's `narration`) are written out by hand. `chat.ts` uses raw `fetch` for routes that are not in the schema.
- A failed call throws the one `ApiError` (`src/api/problem.ts`). Its fields are documented on the class; use `unwrap(res, what)` for a call that returns data and `ensureOk(res, what)` for a 204, and branch on `e instanceof ApiError && e.status === …`. The per-area names (`MailApiError`, `VaultApiError`, …) are re-exports of the same class.
- Token-gated public viewers (`/w/<ws>/review|storyboard|narrative|ddd-release|share|walkthrough/…`) are scoped viewer paths. `apiV2` does not rewrite them and does not bounce their 401s to login, and `shareQuery(token, {ws})` passes the undeclared `?t=` token.

## Polling and live sockets

- **Poll with `usePolled(fn, {ms, deps})`** (`src/hooks/usePolled.ts`), never a hand-rolled `setInterval`. It drops results that land after unmount or a `deps` change, chains each tick on the settled fetch, and **stops while `document.visibilityState === 'hidden'`**, refetching at once on return — /supervisor is a phone PWA. `ms` may be a function of the last result (poll an open thread, stop once closed). Returns `{data, error, loading, refresh, setData}`.
- **A live WebSocket is `useReconnectingSocket(url, onFrame, opts)`** (`src/hooks/useReconnectingSocket.ts`): JSON frames, reconnect on a backoff ladder (`RECONNECT_BACKOFFS_MS`), `connectUrl` to resume from a cursor. The published `canopy-ui` chat and presence sockets keep their own loops (heartbeats, send receipts).

## Shared kit: `canopy-ui`

- The two-pane shell (left rail + scrolling main) used by the DDD and Agent workspaces, plus the design-system primitives, live in `frontend/packages/canopy-ui`, imported as `canopy-ui` with the subpath exports in its `package.json` `exports`. Surfaces consume it instead of re-implementing chrome.
- **Use its primitives instead of re-implementing them:** `StatusBadge tone=` (a status pill), `Segmented` (one-of-N, a radiogroup), `CopyButton` (copy with a "Copied" moment), `IconButton` (icon-only, `label` required) from `canopy-ui/ui`; `toneClasses`/`toneText`/`toneDot(tone)` (a status → class map is a `Record<status, StatusTone>`, not hand-written classes) and `copyText`/`useCopy` (never a raw `navigator.clipboard.writeText`) from `canopy-ui/lib`.
- It is published to public npm as the unscoped `canopy-ui`; naming, the version-bump CI check and release-on-merge: [embedding-internals.md § npm packages](embedding-internals.md#npm-packages).

## Choosing an agent

**One agent dropdown: `src/components/agents/AgentPicker.tsx`.** The screen decides which agents it offers and passes `empty`, the sentence shown instead of a dropdown with nothing in it; the picker groups by workspace and keeps a saved choice that dropped off visible. A hand-built agent `<select>` fails `src/agentPickerIsShared.advisory.test.ts`.

## Design tokens (no raw palette literals)

The whole authenticated app styles off semantic tokens. `frontend/packages/canopy-ui/src/tokens/tokens.css` holds the per-theme values; the token names (`--color-*`) are mapped in `frontend/packages/canopy-ui/src/tokens/preset.css`. **Do not introduce raw Tailwind palette literals** (`stone-*`, `red-*`, `emerald-*`, …), and do not use `dark:` variants — components reference token names only, which is what makes both themes work.

- **Surfaces:** `bg-background` (page), `bg-card` (cards/popovers), `bg-muted` (fills/hover), `bg-input` (elevated controls).
- **Borders:** `border-border` (default), `border-input` (elevated/controls).
- **Brand:** `bg-primary` / `text-primary` / `border-primary`; `hover:bg-primary/90` for the button-hover darken.
- **Text emphasis ladder** (brightest → dimmest): `text-foreground` (headings) → `text-foreground-secondary` (body) → `text-muted-foreground` (meta/captions) → `text-foreground-subtle` (faint).
- **Status / categorical accents:** `success`, `warning`, `info`, `special`, `destructive`. Each has a `-foreground` for solid fills; tinted badges use `bg-<token>/10 text-<token> border-<token>/30`.
- **Placeholders:** `placeholder:text-placeholder` on an input surface (the `--placeholder` token: no one value clears 3:1 on both themes' `--input`, so it differs per theme in `index.css`, the one value kept there).
- **The one exception:** the public share viewer `/w/:workspace/share/:token` (`frontend/src/pages/SessionSharePage.tsx` + `frontend/src/components/transcript/` + `frontend/src/components/ShareRouteErrorBoundary.tsx`) is a deliberately light-themed page mounted outside the app shell (`bg-white`) and uses neutral literals.
- **Enforced** by `frontend/src/designTokens.advisory.test.ts`, which scans `frontend/src/` and `frontend/packages/canopy-ui/src/` for palette literals and `dark:` variants. Its allowlists (`ALLOWED`, `PLAIN_ALLOWED`, each entry with a reason) are the share viewer above, the stock shadcn `dark:` variants and categorical per-person hues in `canopy-ui`, and media backdrops. A colour no token covers gets a token in `tokens.css`, not an allowlist entry. The same test bans literal `text-white` / `bg-white` / `bg-black` (a fill's text is `text-primary-foreground` or its own `-foreground`; a scrim is `bg-background/80`).

## Which control

One control per job, all from `canopy-ui/ui` unless a path is given. `frontend/src/sharedControls.advisory.test.ts` fails on a hand-built copy.

| The job | Use |
| --- | --- |
| A setting that is on or off, applied when pressed | `Switch` |
| Pick several, or a yes/no field saved with a form | a native checkbox |
| Pick one of two to four short, fixed choices | `Segmented` |
| Pick one of more, or of a list that changes | a native `<select>`, or its shared picker (`AgentPicker`) |
| Narrow a list by things that are each on or off | `Chip` |
| Views of one page | `ObjectTabs` when each has an address, else `ViewTabs` (`components/objectPage/ObjectTabs.tsx`) |
| Search a list by words | `components/SearchBox.tsx` |
| Search a list that also has selects to narrow or order it | `components/FilterBar.tsx`: the search in view, each `FilterSelect` behind "Filter and sort" |
| Take back what was just done to a row that left its list | `components/UndoBar.tsx` |
| Actions behind a button | `DropdownMenu` |
| Actions at a point (right-click, long press) | `ContextMenu` |
| Do something | `Button` |
| An action that is only an icon | `IconButton`, with a `label` |
| Ask first, tell, or ask for one line | `confirmAction`, `showNotice`, `askText`, never the browser's own boxes |
| Wait for the first data of a page, section or panel | `Loading`, with `rows` near the height to come, or `inline` inside a line. A busy button changes its own label |
| Go back to the list a page is on | `components/BackLink.tsx`, naming where it goes |
| A page's name, purpose and main action | `components/PageHeader.tsx` |

- **Text saves with a button. A choice (a switch, a select, a segment) saves at once**, unless it is hard to undo or widens who can see something; that asks first with `confirmAction`.
- **One filled button on a screen: its main action** (`Button` with no variant). The rest are `outline` or `ghost`; `destructive` removes or deletes. Words that act inside a line or a table cell are `link`, `link-muted` or `link-danger` at `size="inline"`. A link that looks like a button takes `buttonVariants(...)`.
- **A confirm's button says the act** ("Delete", "Take back"), not "OK", and its body says what is lost and what stays.
- `confirmAction` and the others are drawn by `ConfirmHost`, mounted once in the app. The embed has none, so there they fall back to the browser's box.

**A text field, a `<textarea>` and a `<select>` are the native elements, styled once by `frontend/packages/canopy-ui/src/tokens/controls.css`** (imported by `index.css`, so also the embed and a dynamic view's frame): the box, height, text size, focus, and a select's arrow and open list where the browser lets a page style it. They are 44px tall with 16px text on a phone (smaller text makes iOS zoom) and 32px with 13px from `sm`. A screen adds only a width or a face; a borderless field takes `border-0 min-h-0`. A field's fill is `bg-background`; `--input` is its border (`src/formControls.advisory.test.ts`). `color-scheme` follows the theme, so a checkbox, a scrollbar and a date picker are drawn in it too. `Field` ties a label, a hint and an error to its control.

## Tables

Dense app tables are written with `<Th>`, `<Td>` and `<Tr>` from `frontend/src/components/DataTable.tsx`, not hand-copied `<th className="py-1 font-medium">` / `<td className="py-1.5 pr-3 …">` / `<tr className="border-b …">`. The props (density, tone, alignment, `hideBelow`, rule) and the density table (`PAD_CLASS`) are documented in that file.

- A `<table>` sits directly in a `<div className="overflow-x-auto">`, so a wide one scrolls inside itself on a phone (`frontend/src/wideTables.test.ts`).
- A row-dependent class (a status colour, `opacity-60`, a selected background) goes in `className` and is appended after the convention's classes. Semantic tokens only.
- `frontend/src/dataTableConvention.advisory.test.ts` fails on a raw `<th>`/`<td>`/`<tr>` whose `className` carries anything those props own, on any hand-written `<th>`, and on a raw `<td>`/`<tr>` with a computed `className` beyond the counts in `NOT_YET_MIGRATED` / `COMPUTED_CLASS`, which can only shrink. A genuinely different cell (its own padding, a one-off width) keeps its extra classes in `className` on a `Td`. A pattern that repeats across files gets a prop, not a copy. The `canopy-ui` `Table` primitives are a separate, card-bordered style and are not used here.

## Session filters

- **One filter for session lists:** `frontend/src/components/sessions/SessionFilterBar.tsx` (search + one Filters menu: agents & repos, runners, approval mode, started by me) over the `IdeFilters` model and `matches` in `frontend/src/pages/ide/ideTree.ts`. /ide and the supervisor Feed both render it; a surface adds its own items through `extra` (the Feed's "Show auto sessions"), never a second filter UI.
- **One name per session:** every list and menu names a session with `sessionTitle` / `SessionTitle` (`frontend/src/components/chat/privateConversation.tsx`); `frontend/src/components/chat/sessionTitleConvention.test.ts` fails on a screen that builds its own.
- Each surface keeps its own saved filters (`useStoredFilters`, or /ide's `useIdePrefs`); a facet added later must default to "show" so a saved filter never hides new rows.

## Modals

An overlay on a scrim is the shared `Dialog` / `DialogContent` / `DialogTitle` from `canopy-ui/ui` (`frontend/packages/canopy-ui/src/ui/dialog.tsx`): it owns the focus trap, Escape, the scrim click, the built-in close button and `role="dialog"` with the title as its label. Size and surface go in `className` on `DialogContent` (`block w-[calc(100%-2rem)] max-w-lg bg-card p-4`; it is a grid with `p-6` by default). Base UI does not set `aria-modal`, and `pages/work/TriagePage.tsx` and `components/work/KeyboardHelp.tsx` look for `[aria-modal="true"]` to know another dialog owns the keyboard, so pass `aria-modal="true"` to `DialogContent`. A dialog that is mounted only while shown uses `<Dialog open onOpenChange={(o) => { if (!o) onClose() }}>`. A test that presses Escape fires it on the dialog (`fireEvent.keyDown(dialog, …)`), not on `window`.

A hand-built `fixed inset-0` overlay stays only where the shared one cannot do the job, each with a `shared-dialog-exception: <why>` comment (`grep -rn shared-dialog-exception frontend/src` lists them). `frontend/src/modalConvention.advisory.test.ts` fails on any other hand-built overlay and on a stale entry. An inline `role="dialog"` panel (the Emergency Kit, the recovery code, the vault unlock form, the memory popovers) is not an overlay and is not covered.

## Light and dark themes

- One token set, two themes, in `frontend/packages/canopy-ui/src/tokens/tokens.css`: `:root` is Warm Earth **light**, `.dark` is Warm Earth **dark** (the default). Text and every solid fill clear 4.5:1 in both themes (`frontend/src/contrast.test.ts`).
- `frontend/index.html` applies `.dark` before first paint unless `localStorage.theme` is `light`, so there is no flash (keep it in step with `ThemeProvider.tsx`).
- `frontend/src/theme/ThemeProvider.tsx` (`useTheme`, `<ThemeToggle/>`) toggles and persists the class on `<html>`.

## PWA navigation: allowlist SPA routes, never denylist server routes

- The service worker handles a navigation **only** when its path matches a known SPA route prefix; every other navigation goes to the network and reaches Django. "Handles" means **network-first, with the precached `index.html` only as the offline fallback**.
- This fails safe: a new server route is excluded by construction; a forgotten SPA route only loses offline fallback (online it still resolves through `spa_view` in `config/views.py`). An iframe load is a navigation, so a server route the SW swallowed would render the SPA inside itself.
- The lists are `NAVIGATE_FALLBACK_ALLOWLIST` / `NAVIGATE_FALLBACK_DENYLIST` in `frontend/src/pwa/navigation-fallback.ts` (unit-tested in `navigation-fallback.test.ts`), imported by `frontend/vite.config.ts`.
- Server content under the allowlisted `/w/` prefix (`/w/<ws>/walkthrough/<id>/content`) is carved back out on the denylist (in workbox, denylist wins). The carve-out must end in `(?:\?.*)?$` because workbox matches `pathname + search` and embeds carry `?t=<share_token>`.
- The flat `/walkthrough/`, `/review/`, `/share/`, `/storyboard/`, `/narrative/`, `/ddd-release/` prefixes are not on the allowlist, so they reach Django's 404.

## The app shell is never served stale

`index.html` is the only file naming a build's content-hashed assets, so a stale copy renders a stale app. Four layers keep it fresh:

1. **Service worker.** In `frontend/vite.config.ts`, `navigateFallback` must be set to `undefined` **explicitly** (vite-plugin-pwa re-adds `'index.html'` when the key is absent) and `directoryIndex: null` (otherwise workbox maps a bare `/` onto the precached `index.html` ahead of any runtime route). A build-time guard in `vite.config.ts` reads the emitted `sw.js` and **fails the build** if a NavigationRoute is registered, `directoryIndex:null` is missing, or there is no NetworkFirst route — these are silent defaults a dependency bump can restore.
2. **HTTP caching.** `config/static_cache.py`: a content-hashed name gets `public, max-age=31536000, immutable`; everything else (including `spa_view`'s deep links) gets `no-cache`. The rule is total, so an unconsidered file costs a 304 rather than serving stale. An existing `immutable` from WhiteNoise on hashed `/static/` files is left alone.
   **Compression.** Built files get a gzipped copy when the image is built (`Dockerfile`, `whitenoise.compress`) and WhiteNoise serves it; a large JSON answer to a GET is gzipped per request (`apps/common/compression.py`, which says what is left out and why).
3. **Tabs open across a deploy.** They ask for `lazy()` chunks that no longer exist; `lazyRoute` (`frontend/src/pwa/staleChunk.ts`) reloads once on a chunk-load failure, only when `navigator.onLine`, at most once per 10s — a reload loop is worse than the bug.
4. **A rolling deploy.** Old and new tasks serve side by side, so a page from one asks the other for a hashed name it never had. Each image carries every asset a live build used in the last 7 days (`frontend/scripts/carryAssets.mjs`, the Dockerfile's `frontend-dist` stage, fetched from the live site and listed in `/asset-history.json`; fails open to "carry nothing"). The other direction — a new page reaching a still-old task — is caught in the page: an inline guard in `frontend/index.html` reloads up to 3 times when an `/assets/` script fails before the app mounts, then says the app is updating instead of staying black.

Adopting a waiting SW (`frontend/src/pwa/registerPwa.ts`) is not urgent: a waiting SW only means a stale offline precache. A tab that stays visible is different: it keeps running the bundle it loaded until it reloads, and the SW only switches over once the page is hidden. So a waiting SW also raises `UpdateBanner` (`frontend/src/pwa/UpdateBanner.tsx`), which never reloads by itself. It is raised only when the build the server now serves is not the page's own (`frontend/src/pwa/thisBuild.ts`: the server's `sw.js` precaches the page's hashed entry script exactly when they are the same build) — a page loaded after a deploy is already current while the SW a long-open window installed still waits, and that SW is adopted quietly when the page is hidden. The poll in `registerPwa.ts` asks the same question itself, because `workbox-window` stops reporting updates after the first one it judges external.
