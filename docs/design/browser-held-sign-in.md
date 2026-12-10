# Sign-ins held by the browser, used by canopy-web one call at a time (design)

Status: accepted, December 2026 (decisions in § Decisions). Being built.
Builds on: [`vault-connections.md`](../architecture/vault-connections.md) § Calls from screens,
[`browser-extension.md`](../architecture/browser-extension.md),
[`local-and-server-modes.md`](../architecture/local-and-server-modes.md).

## Why

A person using a workspace app (the Sales app first) is asked to sign in far too often, and
when they aren't asked, it's because canopy-web is holding a long-lived login for them:

- **Google** runs only on a one-hour grant with no refresh token (`calls.TEMPORARY_ONLY`,
  `temporary.MAX_LIFETIME`). So the person clicks **Allow Google** every hour they use the app.
- **Salesforce** runs on a grant for 1, 7 or 30 days, and `temporary.py` keeps the **refresh
  token**, encrypted with canopy-web's own key. Or it runs on a stored connection with
  "canopy-web can use this" on. Either way, canopy-web can act as that person in Salesforce
  until the grant ends, whether or not they're at a screen. That's what removes the prompts,
  and it's the risk: a hacked canopy-web gets every person's Salesforce for up to 30 days.

The person's browser already holds both logins for a long time: the Google session in Chrome,
and the Salesforce session cookie. We accept that risk every day. chrome-sales relied on it:
Google through `chrome.identity.getAuthToken`, and Salesforce through a PKCE sign-in whose
refresh token it kept in the extension.

**Proposal:** the Dimagi Canopy extension holds the person's Google and Salesforce sign-ins,
and canopy-web holds neither. On each call, the extension hands canopy-web a current
**access** token. canopy-web uses it for that one call, under the same rules as today, and
then forgets it. The Allow prompts end on any computer where the extension is installed.
Phones and other browsers keep today's Allow.

## What the person sees

1. Once per computer, in the extension (Options, or the first time an app page needs it):
   **Sign in to Google** and **Sign in to Salesforce**. Each is the provider's own consent
   screen, opened in a window by the extension.
2. After that, apps in the side panel or in a canopy tab just work. No Allow bar, no hourly
   prompt. It keeps working until the person signs out in the extension, removes the
   extension, or the provider ends the sign-in (password change, admin revoke).
3. Settings → Connections on canopy-web shows "Signed in through the Dimagi Canopy extension
   on this computer" and holds no grant. canopy-web has nothing to end, because it holds
   nothing.
4. On a phone, or a browser without the extension, it's unchanged: Allow Google for an hour,
   Allow Salesforce for a while.

## How it works

### Signing in (the extension)

- **Google:** `chrome.identity.getAuthToken`, through an OAuth client of type *Chrome
  extension* bound to the store listing's extension id, with the scopes the workspace's
  screens use (`GoogleProvider.scope_choices`). Chrome keeps the sign-in and hands out a
  fresh access token (about an hour) on request, silently. The extension stores nothing.
  Requirement: Chrome is signed in to the person's Dimagi account (the profile's account is
  the one `getAuthToken` uses). If it isn't, use the fallback: `chrome.identity.launchWebAuthFlow`
  with `prompt=none`, which rides the browser's Google session and also stores nothing.
- **Salesforce:** `launchWebAuthFlow`, authorization code with PKCE, scope `api refresh_token`,
  redirect `https://<extension-id>.chromiumapp.org/`. This is chrome-sales's flow. The refresh
  token is kept in `chrome.storage.local` and used only by the extension's service worker, to
  mint access tokens. It never leaves the extension. See § Decisions for the version that
  stores nothing.

### Each call

```
app page (sandboxed frame)            -- canopy.connection.call(...) as today, sees no token
  -> canopy page (panel or tab)       -- asks the extension: token for {provider}
      -> extension service worker     -- current access token (+ Salesforce instance URL)
  <- canopy page                      -- POST /api/connections/calls/<provider>, token in the body
      -> canopy-web call_service      -- same checks, uses the token for this call, keeps nothing
```

- **The app's code never sees a token.** The request goes from the canopy page that wraps the
  sandbox (`connectionCalls.ts`), exactly where the click and the lease are decided today.
  The sandbox stays `allow-scripts` with no same-origin and `connect-src 'none'`.
- **Only canopy's own page can ask.** In the panel, over the existing bridge (`ExtensionLink`;
  the extension already answers only `serverOrigin` from its own iframe). In a canopy tab,
  through `externally_connectable` limited to the canopy server's origin. Any other site
  gets nothing.
- **canopy-web uses the token for this call and nothing else** (new `call_service.py`
  path beside `_call_on_temporary`): no row, no cache, never in a log, Event or response
  (`_without` already scrubs a token from an answer). Everything else is unchanged and runs
  first: the session, the declaration, `GOOGLE_RULES` / `SALESFORCE_RULES`,
  `GUARDED_OBJECTS`, the click and operation lease for writes, `MAX_IN_FLIGHT_PER_PERSON`,
  and the audit (the Event says `via: browser`).
- **It's the signed-in person's own account, checked on every call.** Google: the token's
  email (tokeninfo, cached for the token's life by hash only) must be the canopy user's
  verified address. Salesforce: the identity URL's user (`/services/oauth2/userinfo`) must
  match the person's address, and the instance URL must be the workspace's Salesforce org
  (the `ConnectionApp`'s instance, or `*.my.salesforce.com` of that org). Otherwise a page
  could send a token to a host it chose. A mismatch is refused `wrong_account`. Nothing is sent.
- **Order:** a browser token when one is offered, then the person's grant for the screen
  (today's path), then the refusal with `connect_url`. When the extension is present, the
  Allow bar offers **Sign in through the extension** rather than a server grant.
- **Ended sign-in:** on a 401 with a browser token, the canopy page asks the extension once
  for a fresh token (`getAuthToken` after `removeCachedAuthToken`; a Salesforce refresh) and
  retries. If that fails, it shows "Sign in to Google/Salesforce again in the extension".

### What it never does

- **It never reaches an agent, a schedule or a runner.** A browser token exists only while
  the person has a canopy page open, and only for that page's call. Nothing the person isn't
  watching can act as them. This is the property the server grants lack.
- **It never sends mail.** No rule changes: `GOOGLE_RULES` still has no send.
- **It's not "Local mode."** The page still calls through canopy-web, so the Calendar, Sheets,
  Docs and Gmail search calls that have no local form work the same.

## Security: before and after

| | Today | Proposed (extension installed) |
|---|---|---|
| Salesforce refresh token | canopy-web, encrypted with its own key, up to 30 days | The person's browser (extension storage), until they sign out |
| Google | canopy-web holds an hour's access token, no refresh | Chrome holds the sign-in; canopy-web holds nothing |
| What a hacked canopy-web gets | Every granted person's Salesforce until their grants end; live Google hours | Only tokens passing through **while people are using pages**, each about an hour, none renewable |
| What a stolen laptop gets | The browser's sessions (unchanged) | The same, plus the extension's Salesforce refresh token |
| Agents and schedules acting as the person | Possible while a grant or `server_use` connection lives | Impossible through this path |

New risks, and what bounds them:

1. **Script running on the canopy origin can ask the extension for tokens.** That's an XSS on
   canopy-web. Today, such script can already make every call the person can, through the
   session. Now it could also take the access token away. Bounds: only the top canopy page,
   never the sandboxed frames; access tokens only, never the refresh token; canopy's CSP
   (unchanged). The extension can also refuse unless the canopy page names a call it is
   about to make. That's a speed bump, not a boundary.
2. **The extension now holds a credential.** It breaks the README's "No credentials" rule
   and must replace it with: "Holds your own Google and Salesforce sign-ins. Gives a
   short-lived access token only to the canopy server's own page, for one call. Never gives
   the refresh token to anyone." This is the same trust the person gave chrome-sales.
3. **A broader Google token passes through canopy-web.** It carries every scope the
   extension asked for. `GOOGLE_RULES` still decides what's called, as it does with today's
   hour.

## What changes where

- **Extension** (new Chrome Web Store version, needs approval and Google's review): the
  `identity` permission and an `oauth2` block; host permissions for Salesforce's login and
  token endpoints; a `canopy-ext:token` bridge message and `externally_connectable` for the
  canopy origin; Options shows "Google: signed in as …" and "Salesforce: signed in as …"
  with Sign out (revokes at the provider); the README rule above.
- **Google Cloud:** a *Chrome extension* OAuth client for the store id, internal consent
  screen (Dimagi users only, so no verification).
- **Salesforce:** the Connected App the extension uses allows the
  `chromiumapp.org` callback (chrome-sales's Connected App already does, for its own id).
- **canopy-web:** `connectionCalls.ts` asks the extension, then attaches the token;
  `call_service.py` adds the browser path and the account check; the route's schema takes
  `browser_token` and `instance_url` (excluded from logs); the Allow bar's extension option;
  Settings → Connections shows the browser sign-in; this doc moves into
  `vault-connections.md`.
- **Apps:** nothing. The Sales app calls `canopy.connection` exactly as now.

## Decisions (made)

1. **Salesforce's refresh token is kept in the extension** (chrome-sales's way). The person signs in
   once and again only after signing out or a revoke.
2. **Both pathways stay fully working, and the person chooses in Settings.** "Through the extension"
   and "Through canopy-web" are equal, complete paths. Neither is legacy, and neither is a
   fallback for the other. canopy-web's grants (Allow Google for an hour, Allow Salesforce for a
   while) are unchanged.
3. **The Gmail Local/Server mode moves into Settings too.** The panel's switch goes away, and the
   panel bar says which mode is on, with a link to change it.
4. **The Dimagi Canopy extension does this.** chrome-sales is untouched.

## Settings: one section, "Your apps on this computer"

Settings → Connections gets one section that holds every per-person choice about how apps reach
outside systems. Both are kept on canopy-web per person (a new row in `apps/connections`, e.g. `ConnectionChoices`; canopy-web has no general preferences store), so the panel and a canopy tab read
the same value. localStorage on the canopy origin isn't shared between the panel frame and a
tab, which is why the mode moves out of `ModeStore`'s `localStorage`.

- **How your apps reach Google and Salesforce:** *Through the Dimagi Canopy extension* (sign in
  once per computer) or *Through canopy-web* (Allow when asked). Preference `signin_path`:
  `extension` | `canopy_web`. The default is `canopy_web`, which is today's behaviour. When
  `extension` is chosen, the section shows each provider's state from the extension
  ("Google: signed in as …", Sign in / Sign out). On a computer without the extension it says
  so, and links to the install. Calls from that computer run on canopy-web's path, and the
  page says why (see § The one branch).
- **Gmail beside the side panel, per app:** *From the Gmail tab on screen (Local)* or *Through
  your Google account (Server)*. Preference `gmail_mode` (`{"<workspace>/<app>": "local" |
  "server"}`), default `server`. A page's `canopy.mode.set` (from a click) writes the same
  preference. Everything else in [`local-and-server-modes.md`](../architecture/local-and-server-modes.md)
  is unchanged.

## Code structure: branch in one place, share everything else

The two pathways differ only in **where the token for this call comes from**. Everything before
and after that is one code path. That's the rule for review: if a check, limit, audit line or
error message exists in only one pathway, it's in the wrong place.

**canopy-web, server (`apps/connections`).**

- `access_sources.py` (new): one small interface, `AccessSource`, with:
  - `token()` → `server_tokens.Access`
  - `renew()` → `Access` or raise `Ended`
  - `subject` (for the audit)
  - `ended_error()`

  Two implementations, and the server branches only here:
  - `GrantSource`: wraps today's `TemporaryAccess` (`temporary.current`, `temporary.renewed`). This is
    the existing logic moved, not changed.
  - `BrowserSource`: the token from the request, checked once (account, instance URL).
    `renew()` raises `Ended`, because only the browser can renew.
- `call_service.call` picks the source in one function, `_access_source(request, user, provider,
  surface, payload)`: a browser token in the payload → `BrowserSource`; otherwise today's choice
  (grant, stored connection). Then `_call_on_temporary` becomes `_call_on_source(source, …)`. That
  single path does the scope check, the lease, in-flight, `_ask`, the 401 → `renew()` → retry, and
  the audit, whichever source.
- A browser token is accepted only when the person's `signin_path` is `extension`. A page can't
  pick a path the person didn't choose.

**canopy-web, frontend.**

- `frontend/src/connections/credentialSource.ts` (new) is the frontend's only branch point:
  `credentialFor(provider, {fresh})` → `{kind: 'browser', token, instanceUrl}` or `{kind:
  'canopy_web'}`, decided from the `signin_path` preference and whether the extension answers.
  `ConnectionCalls` calls it before each request. If it got a browser token and the call answered
  `session_ended`, it calls it once more with `fresh: true` and retries. Nothing else in the call
  code knows about pathways.
- `frontend/src/ext/extensionClient.ts` (new): one client for talking to the extension, with two
  transports behind it: the panel's `ExtensionLink` (postMessage) and, in a canopy tab,
  `chrome.runtime.sendMessage(extensionId, …)`. It exposes `signinStatus()`, `token(provider,
  {fresh})`, `signIn(provider)` and `signOut(provider)`. The credential source and the Settings
  section both use it.
- The Allow bar and the refusal: one function writes the "what to do" for a refusal, by
  pathway: *Allow Google* (canopy_web), or *Sign in to Google in the extension* (extension). It
  reuses `_ask_for_a_grant`'s codes so apps that read `not_connected` / `session_ended` keep
  working.
- The mode: `ModeStore` keeps its interface, and its storage becomes the `gmail_mode` preference.
  `ExtPanelPage.tsx::ModeSwitch` is replaced by a read-only label with a link to Settings.

**Extension.**

- `src/signin/types.ts`: `SignIn { status(): {signedIn, account?}, signIn(), signOut(),
  accessToken({fresh}): {token, instanceUrl?} }`.
- `src/signin/google.ts` (`chrome.identity.getAuthToken`, `removeCachedAuthToken` on `fresh`) and
  `src/signin/salesforce.ts` (PKCE via `launchWebAuthFlow`, the refresh token in
  `chrome.storage.local`, renewal serialized so a rotated refresh token is never spent twice).
  These are the only provider-specific files.
- `src/signin/handler.ts`: one handler for the four messages, with the same origin check for both
  transports (the panel bridge, and `onMessageExternal` from the canopy server origin only).
  `signIn` is accepted only from a user gesture on the canopy page (the message carries the
  click, which the canopy page read, as acts do today).

### The wire messages (bridge protocol v1, new types)

| Request | Answer |
|---|---|
| `{type: "signin_status"}` | `{google: {signedIn, account?}, salesforce: {signedIn, account?, instanceUrl?}}` |
| `{type: "token", provider, fresh?}` | `{token, instanceUrl?, account}` or error `signed_out` |
| `{type: "sign_in", provider}` (needs a click) | `{signedIn: true, account}` or error `cancelled` |
| `{type: "sign_out", provider}` | `{signedIn: false}` (revoked at the provider) |

A refresh token never appears in any answer.

## Rollout

1. canopy-web: the preferences and Settings section, the `AccessSource` refactor (no behaviour change, the existing suites pass unchanged), then the browser path, with tests: token never stored or logged,
   wrong account refused, instance URL pinned, rules and lease unchanged.
2. Extension: the sign-ins and the bridge message, tested with the dev id
   (`lkbpnpoflndilnhefmhjpmdibdcopcfo`) against a canopy-web with the setting on.
3. Chrome Web Store version (explicit approval, then Google's review).
4. Turn the setting on; then the decision 2 changes.
