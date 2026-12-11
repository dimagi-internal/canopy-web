# Embedding a workspace app's page on another site

A host site a workspace registered (the same registration the chat widget uses,
[embedding-a-canopy-agent.md](embedding-a-canopy-agent.md) §1) may draw ONE member page of one of
that workspace's apps inside its own page, as the visitor, and hear the **host events** the page
sends it. It is the chat widget's model applied to an app page: canopy's own frame, framed only by the
site's registered origins, a token delivered by `postMessage`, and the page drawn in canopy's sandbox
with canopy's checks. Nothing here lets a site read an app: a host that needs data from an app is sent
it by the page, from a click, in an event it declared.

**See also:** [workspace-apps.md](workspace-apps.md) (the manifest, pages, the sandbox),
[embedding-internals.md](embedding-internals.md) (the widget build and the frame protocol).

## What the host does

1. Register the site in the app's own workspace (Settings → Host sites, `/w/<workspace>/settings/host-sites`)
   with its frame origins, and give it a token endpoint exactly as for the chat widget
   ([embedding-a-canopy-agent.md](embedding-a-canopy-agent.md) §3). The visitor must exchange to a
   canopy USER: a contact (a visitor without a canopy account) is refused with a sentence that says so.
2. Load `https://canopy.dimagi.com/embed/app.js` (the same file as `/embed/widget.js`: one `canopy`
   global with `init`, `signOff` and `mountApp`) and call:

   ```js
   const handle = canopy.mountApp({
     el, baseUrl: "https://canopy.dimagi.com",
     app: "ace-web",                       // the site's registered name
     tokenUrl: "/ace/api/canopy/token?page=app",   // POST, CSRF like the chat widget
     workspace: "connect", appKey: "povgrad-library", page: "program",
     params: { program: "<record id>" },   // the page reads them as props.params / app.params
     height: "auto",                       // or any CSS height: fixed, the page scrolls inside
     onEvent: ({ name, payload, page, appKey, workspace }) => { /* re-check server-side */ },
   });
   handle.setParams({ program: "<another>" }); handle.destroy();
   ```

   `frontend/packages/canopy-widget/src/mountApp.ts::mountApp`.

## The shell: `/embed/app?app=&ws=&key=&page=`

`apps/embedding/views_embed.py::embed_app` serves the chat shell with `view: "app"`. The same rules
as `/embed/chat`: exempt from `X-Frame-Options` only together with `frame-ancestors` built from the
site's registered origins, and a 404 with no origins, an unknown or revoked site, or a site not
registered in `ws` (`ws` selects which tenant's registration `app` names, `resolve_site`). The query
is checked for shape only; whether the app, the page and the visitor's access exist is answered once
the frame holds a token, never to an anonymous probe. No token, param or data rides in the URL.

**`frame-ancestors` is checked against every ancestor**, and the page itself is drawn one frame deeper
(the dynamic-view sandbox, or a bundle page's HTML). The canopy page names the site on that frame's
address (`?canopy_embed=<site>&canopy_embed_ws=<workspace>`), and
`apps/embedding/views_embed.py::embed_ancestors` adds that site's registered origins to the sandbox's
`frame-ancestors` (`apps/dynamic_views/frame.py::frame_page`, `apps/workspace_apps/bundles.py::csp`).
Naming a site adds only origins its owners registered; the sandbox carries no data and still talks only
to canopy's own origins.

## The token: a site's token, exchanged for one app's

The loader mints the site's delegated token at `tokenUrl` (`canopy-widget/src/mint.ts::mintToken`,
shared with the chat panel) and posts it in. That token reaches only the site's chat
(`apps/embedding/delegation.py::reaches`), so the frame exchanges it at `POST /api/embed/app-token`
(`apps/workspace_apps/api_embed.py::embed_app_token`) for a `DelegatedToken` with `app_scope =
"<workspace>/<key>"`:

- only a SITE's delegated token is exchanged: not a session, a PAT, a contact's token, canopy's own
  panel's (`own_panel`) or an app-scoped one (no exchange chains);
- the site must be registered in the app's workspace, with frame origins;
- the person must be able to open the page on canopy: the app is enabled, they are a member of the
  workspace or an app member its scope names (`_installation`), and the page is a member page whose
  role they hold;
- the new token lives at most as long as the site's, carries its assurance and runner requirements,
  dies with the site's registration (`DelegatedToken.lookup`), and is audited as a `MINT`.

An app-scoped token reaches **that app's own use routes and nothing else**
(`apps/embedding/delegation.py::reaches_app`, enforced in `apps/tokens/middleware.py` before any view;
no websocket, `apps/realtime/channels_auth.py`): read the app, query, run an action (one or in bulk), a
record's history, upload or open a file, and the declared project's tasks; live only (`?draft` and
`?as_public` are refused). Not the chat, not another app, not drafts, setup, grants, private links or
`canopy.ai`. Every view still applies the person's own rights. The frame puts the token on canopy's own
`/api/` calls by wrapping `fetch` in its document (`frontend/src/embed/appToken.ts`) and re-mints through
the host on a 401.

In the frame the page is `AppFrame` with `embed` set (`frontend/src/embed/EmbedAppPage.tsx`): the same
sandbox, kit and protocol as on canopy, with canopy reads, connections and canopy's panel off.

## Host events (`host_events`, `canopy.host`)

An app declares what its pages may tell a site, top-level in its manifest
(`apps/workspace_apps/manifest.py::_validate_host_events`): at most `MAX_HOST_EVENTS`, each `{name,
label, description, payload_schema?}`, names matching `HOST_EVENT_NAME`. TEMPLATE-ONLY (no overlay op
reaches it), and a version that adds one is an admin's to publish
(`apps/workspace_apps/template_diff.py::changes`): what it carries leaves canopy for the site.

A page (JSX `canopy.host`, bundle `window.canopy.host`) reads `canopy.host.available` (true only when a
site frames it) and calls `canopy.host.emit(name, payload)`. The canopy page checks every call
(`frontend/src/dynamicViews/hostEvents.ts::checkHostEmit`): a site frames the page, the name is declared,
the call comes from a live click on the page (as a write does), and the payload is plain JSON of at most
`MAX_HOST_PAYLOAD_BYTES` (1 MiB). Each refusal rejects with a sentence; on canopy itself it is
`NO_HOST`, and the page shows its own fallback.

The shell forwards `{type: "canopy:app-event", name, payload, page, appKey, workspace}` to its parent
with `targetOrigin` = the origin the host spoke from, which is one the server listed for the site
(`frontend/src/embed/hostLink.ts`); the loader accepts it only from its own iframe at canopy's origin and
calls `onEvent`. **An event carries no authority**: the host re-checks everything server-side.

## Sizing and params

`height: "auto"`: the frame reports its height (`resize`) and the loader follows it. Any other height is
fixed and the page fills it and scrolls itself. `params` arrive with the handshake (`init.params`) and
again on `setParams` (`params`); the page reads them as `props.params` (`app.params`). A page's own
`canopy.page.setParams` and `app.go` change them inside the frame only.
