# The browser extension's side panel

The Dimagi Canopy Chrome extension (its own repository) shows canopy **workspace-app pages** in
its side panel, chosen by the URL of the tab you are on; site **adapters** bundled in the
extension (Gmail first) let those pages read the page you are on. canopy-web's half is
here: which pages run where (the manifest), which of yours match a tab (one route), the
panel page the extension frames, and the gate every call to the tab passes. The extension
holds no credential: everything an app does to an outside system goes through canopy-web's
connections ([`vault-connections.md`](vault-connections.md) § Calls from screens).

## Where to start reading

| Piece | Where |
|---|---|
| A page's `browser` declaration, the adapter registry, Chrome's match-pattern rule | `apps/workspace_apps/browser.py` (docstring), validated from `apps/workspace_apps/manifest.py::validate` |
| Your apps for a tab: `GET /api/browser/apps` | `apps/workspace_apps/api_browser.py::list_browser_apps` |
| Your apps for the panel's list, whatever the tab: `GET /api/browser/home` | `apps/workspace_apps/api_browser.py::list_browser_home` |
| The allowed extensions, the framable panel shell | `settings.BROWSER_EXTENSION_IDS`, `apps/embedding/extension.py` |
| The panel: signed out, the tab's page, drawing the page | `frontend/src/ext/ExtPanelPage.tsx`, `ExtSignedInPage.tsx` |
| The panel's list of apps (nothing matched, or asked for) | `frontend/src/ext/AppPicker.tsx` |
| Wire protocol v1 and the gate | `frontend/src/ext/extensionBridge.ts` (`ExtensionLink`, `BrowserGate`), `matchPattern.ts` |
| `canopy.browser` in the sandbox | `frontend/src/dynamicViews/frame/main.tsx::browserApi`, answered in `DynamicViewFrame.tsx` |
| `canopy.google` and the Local/Server mode | [`local-and-server-modes.md`](local-and-server-modes.md) |

## The manifest's `browser` key

A list of entries of two kinds. A **tab entry** offers a page beside a matching tab, with what it
may ask of that tab's adapter. A **home entry** names a page the panel opens when the person picks
the app from its list of apps, rather than because the tab matched:

```json
"browser": [
  {"page": "gmail-panel", "matches": ["https://mail.google.com/*"], "adapter": "gmail",
   "capabilities": ["read_open_email", "compose_recipients"],
   "events": ["email_opened", "email_sent", "compose_recipients_changed"]},
  {"page": "today", "home": true},
  {"page": "settings", "home": true}
]
```

A home entry carries only `page` (a `member` page of the app) and `home: true`; the shape and its
refusals are `browser.py`'s docstring. The first home entry is what the app's row in the list opens; the others are offered beside it.
A page may be both: opened by its tab entry it has that entry's access, opened from the list it
has none. An app may declare only home entries. Home entries never take part in matching a URL,
and a template update that changes only them needs no admin (a member page grants nothing new
when it is also offered in the panel).

## The panel's list of apps

When no app has a page for the tab in front (a new tab, `chrome://`, any other site) the panel
shows the person's apps that it can show (`GET /api/browser/home`, read the same way as
`/api/browser/apps`: every organisation once, an app member's own apps, the page's role). Each row opens
the app's first home page; an app with no home page says which sites its pages open beside and
opens on canopy in a new tab. Links to canopy's apps and settings (new tab) are always there, so
the panel is never a dead end. A bar above every app page gets to the list and back. A change of
tab that brings a **different set** of matching pages takes the panel back to the tab's page; the
same set (moving between Gmail emails) or none (another site) leaves the person where they went.

## Rules

- **A page reaches only what it declared.** A `browser` entry names a `member` page of the
  same app, an adapter, and capabilities and events from the registry
  (`browser.py::ADAPTERS`); its `matches` are https match patterns whose host is within the
  adapter's hosts. Unknown names fail validation. A template update that changes the
  declaration needs an admin (`template_diff.py`), and one that adds an act says so on its own.
- **Reads and acts.** An adapter's `acts` (`browser.py::ADAPTERS`, a subset of its capabilities)
  change the page; the rest read it. No adapter
  capability ever sends. The registry is the only source of the classification — never the
  extension's `hello`. `list_browser_apps` carries each row's `acts`; a page sees them as
  `canopy.browser.acts`.
- **A page opened from the list never reaches the tab.** The panel draws it with no browser host
  at all (`ExtPanelPage.tsx`, no declarations passed to `PanelApp`), so it has no
  `canopy.browser`, whatever its tab entries say and whatever tab is in front, and a page it goes
  to from there has none either. Only a declaration the server listed for the tab's own URL
  (`GET /api/browser/apps`) ever builds a `BrowserGate`.
- **The canopy page enforces it, never the sandboxed code.** `BrowserGate` relays a request
  only for a declared capability, and only while the extension's last `context` says the tab
  in front matches the page's patterns; an event reaches the page only if declared, from its
  adapter, about that tab. **An act, and `canopy.browser.open`, need a click on the page**: the
  canopy page reads it (`connectionCalls.ts::pageClickedFrame`) as the call arrives in
  `DynamicViewFrame.tsx` and `BrowserGate.request` refuses an act without it, `needs_click`,
  before anything reaches the extension — the same path for dynamic-view
  and bundle pages. `open` also needs an https URL; so does `canopy.open(url)` in the panel,
  which goes through the same gate. A `layout: "full"` page fills the panel below the bar, unpadded
  (`ExtPanelPage.tsx`); `canopy.page.setParams` there changes only `app.params`, as the panel has no
  address bar.
- **Origins on both hops.** The panel posts only to an allowed `chrome-extension://<id>` that is
  its parent (`location.ancestorOrigins`, else the first well-formed message's origin) and
  accepts a message only with `event.source === window.parent` from that origin. Every request
  has a fresh id and fails `timeout` after `REQUEST_TIMEOUT_MS`. The sandbox frame keeps
  accepting messages only from canopy's own origins.
- **Framing is paired, never open.** `/ext/panel/` is exempt from `X-Frame-Options` only with
  `frame-ancestors` listing exactly the allowed extension origins; with none configured it is a
  404. Every other page keeps `DENY`. The dynamic-view frame adds the same origins to its own
  `frame-ancestors` (checked against every ancestor), beside canopy's own and, for an app page on a host site, that
  site's registered ones (`apps/embedding/views_embed.py::embed_ancestors`); still `sandbox
  allow-scripts`, never `allow-same-origin`, `connect-src 'none'`. A bundle page's files carry the
  same `frame-ancestors` (`apps/workspace_apps/bundles.py::csp`), so it draws in the panel too, with
  `canopy.browser` from canopy's injected client. The service worker leaves
  `/ext/` to the network so these headers are never replaced by a cached shell.
- **The list shows only what the panel could draw.** `list_browser_apps` reads each organisation
  once (`wsvc.each_organisation`), plus a guest's own apps (`wsvc.guest_scopes`), and keeps an
  entry only when the caller holds the page's role (`access.roles_for`); a switched-off app is
  never offered. Each row carries the page's `matches` so the panel can check the tab again.

## Signing in, and the cookie assumption

The panel must render signed out (`apps/common/middleware.py::_PUBLIC_PAGES`): a framed Google
sign-in is refused. It shows **Sign in to Canopy**, which asks the extension (`canopy-ext:open`)
to open the login in a tab with `next` set to `/ext/signed-in/`; the panel checks the session
again on focus, on a change of tab and from its button.

The session cookie stays `SameSite=Lax` (`config/settings/production.py`). That works only
because Chrome treats an extension page that holds host permission for canopy as same-site
for the frames it embeds, so canopy's cookies go with the panel's requests. Nothing here
changes cookie settings to make it work. **To verify on a new Chrome:** load the unpacked dev
build, open the panel on a Gmail tab signed out, sign in from the button, click back into the
panel: it must show your apps without a reload. If it stays signed out, the cookie is not
being sent to the framed page, and the fix is a decision about cookies, not a code change here.

The cookies go with requests, but Chrome hides them from `document.cookie` in the framed page, so
script there can't read the CSRF cookie. `/api/csrf/` therefore also says the token in its body;
the SPA keeps it (`frontend/src/api/csrf.ts`) and sends it when the cookie reads empty
(`frontend/src/api/base.ts::getCsrfToken`).
The panel asks again each time it checks the session, since a sign-in changes the token. Without
it every write from the panel, including each Salesforce call an app page makes, is refused 403.

An agent may use the panel as itself (signed in to Google as the agent, e.g. a live end-to-end
run): it signs in as the agent's login with its normal permissions, nothing to switch on
([access.md](access.md) § Browser sign-in for an agent).

## Sign-ins the extension holds

Besides the panel, the extension can hold the person's own sign-ins to outside systems for their apps, when
they choose the extension as the way to sign in. They choose it, and sign in, in the panel itself: the
list of apps ends with **Sign-ins** (`AppPicker`'s `signins`, `components/settings/SigninPathChoice.tsx`), the two
ways and, with the extension chosen, Sign in / Sign out per provider. Settings → Connections shows the same thing
read-only and says to change it in the side panel. canopy then asks it for an access
token per call and keeps none ([vault-connections.md](vault-connections.md) § Signed in through the extension,
which has the wire). The panel talks to it over its `ExtensionLink`; a canopy tab uses
`chrome.runtime.sendMessage` to the ids canopy-web names. Both go through one client,
`frontend/src/ext/extensionClient.ts::ExtensionClient`. Which providers there are is the extension's
`signin_status` and canopy-web's provider registry (`browser_signin`); neither side lists them anywhere else.
What canopy-web relies on the extension for: it answers a token request only from the canopy server's own
page (the panel's bridge, or a message from the server's origin in a canopy tab), never from a sandboxed
app frame or any other site; it hands out short-lived access tokens only, and a refresh token never leaves it.
The panel shows, above an app's page, which sign-ins that app uses and each one's state
(`ExtPanelPage.tsx::PanelSignins`).
