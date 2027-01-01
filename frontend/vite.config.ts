/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'
import fs from 'node:fs'
import { VitePWA } from 'vite-plugin-pwa'
import { navigationMatcher } from './src/pwa/navigation-fallback'
import { hangWatchdog } from './scripts/hangWatchdog'

/**
 * Fail the BUILD if the emitted service worker would serve the app shell from
 * cache again.
 *
 * This is guarded rather than merely commented because it has now regressed
 * twice, both times from a default nobody set: vite-plugin-pwa reinstates
 * `navigateFallback: 'index.html'` when the key is absent, and workbox's
 * `directoryIndex` quietly maps a bare `/` onto the precached `index.html`
 * regardless. Either one alone puts the app a full deploy behind and sends
 * people back to hard-refreshing, and neither shows up in a test or a type
 * error — only in a browser, a deploy later. A dependency bump can bring either
 * back.
 *
 * So the emitted file is read and checked. Cheap, and it fails where the
 * mistake is made.
 */
function assertShellIsNotCacheFirst() {
  return {
    name: 'canopy:assert-shell-not-cache-first',
    apply: 'build' as const,
    closeBundle: {
      order: 'post' as const,
      handler() {
        const swPath = path.resolve(
          __dirname,
          'dist',
          'sw.js',
        )
        if (!fs.existsSync(swPath)) return // SW generation disabled (e.g. a test build)
        const sw = fs.readFileSync(swPath, 'utf8')
        const problems: string[] = []
        if (sw.includes('NavigationRoute')) {
          problems.push(
            "sw.js registers a NavigationRoute — navigateFallback is back on, so every " +
              'navigation would be answered from the build-time precache.',
          )
        }
        if (!sw.includes('directoryIndex:null')) {
          problems.push(
            "sw.js does not set directoryIndex:null — a bare '/' would resolve to the " +
              'precached index.html ahead of the network-first route.',
          )
        }
        if (!sw.includes('NetworkFirst')) {
          problems.push('sw.js has no NetworkFirst route — nothing fetches a fresh shell.')
        }
        if (problems.length) {
          throw new Error(
            'The service worker would serve a stale app shell:\n  - ' +
              problems.join('\n  - ') +
              '\nSee the runtimeCaching block in vite.config.ts.',
          )
        }
      },
    },
  }
}

// Same override as playwright.config/backend.sh — see E2E_API_PORT there.
const API_ORIGIN = `http://localhost:${process.env.E2E_API_PORT ?? '8000'}`

// The vmForks test pool loads ESM-only packages through require(); Node 20 fails every
// DOM test with "Cannot use import statement outside a module". Say so once instead.
if (process.env.VITEST && Number(process.versions.node.split('.')[0]) < 22) {
  throw new Error(`The frontend tests need Node 22 or later (this is ${process.version}).`)
}

export default defineConfig({
  // Path prefix when deployed as a labs tenant (labs.connect.dimagi.com/canopy).
  // Drives import.meta.env.BASE_URL, which the router basename + API client
  // baseUrl derive from. Defaults to "/" for dev and the root deployment.
  base: process.env.VITE_BASE_PATH || '/',
  // Django's CSRF cookie name. Path-scoped per tenant on the shared labs host
  // (csrftoken_canopy) to avoid collision with sibling tenants; defaults to
  // Django's "csrftoken" for dev / the root deployment. Inlined at build time so
  // the frontend reads the right cookie. Applies in vitest too (respects define).
  define: {
    __CSRF_COOKIE_NAME__: JSON.stringify(
      process.env.VITE_CSRF_COOKIE_NAME || 'csrftoken',
    ),
  },
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      // NOT 'autoUpdate'. That preset forces skipWaiting + clientsClaim and
      // overrides the workbox options below, which is the race documented there:
      // a new SW activating underneath a page that was already served the old
      // shell, then deleting the precache out from under it. 'prompt' leaves the
      // new SW waiting; src/pwa/register.ts applies it at a safe moment.
      registerType: 'prompt',
      // The deployment is path-prefixed (/canopy/ on labs). scope and start_url
      // MUST follow it — a manifest scoped to "/" installs an app that opens the
      // wrong site. `base` is this file's own base option, computed above.
      base: process.env.VITE_BASE_PATH || '/',
      scope: process.env.VITE_BASE_PATH || '/',
      manifest: {
        name: 'Canopy Supervisor',
        short_name: 'Canopy',
        description: 'What your agent fleet needs from you.',
        // Land on the supervisor, not the workbench: this app exists to answer
        // "what's waiting on me".
        start_url: `${process.env.VITE_BASE_PATH || '/'}supervisor`,
        display: 'standalone',
        background_color: '#1c1917',
        theme_color: '#1c1917',
        icons: [
          { src: 'icons/icon-192.png', sizes: '192x192', type: 'image/png' },
          { src: 'icons/icon-512.png', sizes: '512x512', type: 'image/png' },
          { src: 'icons/icon-maskable-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
        ],
      },
      workbox: {
        // Precache the shell so the app still opens during a labs outage (this
        // is what makes the menubar's WKWebView resilient in Phase 5). It is the
        // OFFLINE copy only — see the navigation route below for why serving it
        // to an online visitor was the bug.
        globPatterns: ['**/*.{js,css,html,svg,png,woff2}'],
        // pdf.js (2 MB) is loaded only by a view that reads a PDF (src/dynamicViews/frame/pdf.ts).
        globIgnores: ['**/node_modules/**/*', '**/pdf*.js'],
        // A new SW must NOT take over a page that has already been served the
        // old shell. registerType 'autoUpdate' turns both of these on, and the
        // three defaults together are a race:
        //
        //   1. navigation is served the OLD precached index.html
        //      (navigateFallback -> createHandlerBoundToURL('index.html'))
        //   2. the new SW installs and, under skipWaiting, activates MID-LOAD
        //   3. cleanupOutdatedCaches() deletes the old precache
        //   4. clientsClaim() takes over the page
        //   5. that page now asks for the OLD asset hashes — gone from the cache
        //      and 404 on the server, because every deploy rehashes them
        //   6. the modules fail and the app paints a WHITE PAGE; a reload fixes
        //      it, because by then the new SW serves the new index.html
        //
        // Which is exactly the report: white on first load, fine after a manual
        // refresh, and it went from rare to constant on a day with six deploys.
        //
        // With both false the new SW waits, and src/pwa/registerPwa.ts adopts it
        // when the page is hidden. Still needed, but no longer urgent: step 1 is
        // gone now that navigations are network-first, so a waiting SW only means
        // a stale OFFLINE precache, not a stale page.
        skipWaiting: false,
        clientsClaim: false,
        // vite-plugin-pwa's generated SW only caches — it has no push listener.
        // Without this, a push payload arrives and nothing happens (no error,
        // no notification). importScripts (not injectManifest) keeps the
        // plugin's own precaching intact while adding push handling.
        importScripts: ['sw-push.js'],
        // Must be set EXPLICITLY, not just omitted: vite-plugin-pwa's own
        // defaults are `Object.assign({}, {navigateFallback: 'index.html'},
        // yourWorkboxOptions)`, so leaving the key out silently reinstates the
        // cache-first NavigationRoute — and it would be registered BEFORE the
        // runtimeCaching route below, which in workbox means it wins outright.
        // Verified by reading the emitted sw.js, not by reasoning about it.
        navigateFallback: undefined,
        // …and removing the NavigationRoute is not enough on its own, because
        // the PRECACHE route answers a bare `/` too: workbox defaults
        // `directoryIndex: 'index.html'`, so a request whose path ends in `/`
        // is also looked up as `<path>index.html` — which IS precached. That is
        // registered ahead of any runtimeCaching route, so `/` (the entry point
        // this bug is reported against) kept being served the stale shell while
        // `/supervisor` was already fixed. Measured in a browser: no `app-shell`
        // cache was ever created because the route never ran.
        //
        // null turns the aliasing off. `index.html` stays precached and is still
        // reachable by explicit lookup — which is exactly what the offline
        // fallback below does.
        directoryIndex: null,
        // `navigateFallback: 'index.html'` builds a
        // NavigationRoute around createHandlerBoundToURL('index.html'), which
        // answers every navigation from the PRECACHE — a copy of index.html
        // frozen at build time, naming that build's hashed assets.
        //
        // That is why the app kept needing a hard refresh. index.html is the one
        // file that must be current, because it is the only thing that says which
        // asset hashes to load; serving it from cache means a fresh visit renders
        // the PREVIOUS deploy, and only a hard refresh (which bypasses the SW
        // entirely) reaches the new one. Changing WHEN a new SW is adopted
        // does not change WHERE the HTML comes from, so the staleness survives it — and
        // it is also the first step of the white-page race: the
        // page can only ask for asset hashes that have been deleted if it was
        // handed a stale shell to begin with.
        //
        // So navigations are NETWORK-FIRST instead, with the precached shell
        // demoted to the offline fallback (PrecacheFallbackPlugin). Online you
        // always get the current build on the first paint, with no reload; the
        // app still opens offline, and an installed PWA / the menubar WKWebView
        // still survive a labs outage. networkTimeoutSeconds bounds a hanging
        // network so a bad connection degrades to the cached shell rather than a
        // spinner.
        //
        // Which navigations the SW handles at all is unchanged (the
        // fail-safe rule): allowlisted SPA prefixes minus denylisted server
        // routes, so a NEW server route still can't be silently swallowed. The
        // rule and both lists live in — and are unit-tested in —
        // src/pwa/navigation-fallback.ts; workbox-build inlines the matcher's
        // source into the generated SW.
        //
        // This is the ONLY runtimeCaching route, and it matches navigations
        // only. Nothing here may match /api/ — a cached "0 waiting" is worse
        // than a spinner, and nothing else guards against it.
        runtimeCaching: [
          {
            urlPattern: navigationMatcher(),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'app-shell',
              networkTimeoutSeconds: 4,
              // ONE entry, deliberately. NetworkFirst's own cache is only
              // reached when the network fails or times out, and every copy in
              // it is the same SPA shell — so extra entries add no coverage,
              // only the chance of holding an OLD shell. A shell cached at build
              // N names assets that build N+5's precache no longer has, and
              // because a cache hit short-circuits the precache fallback below,
              // that stale copy would win offline and then fail to load its
              // scripts. Keeping exactly the most recent one cannot drift from
              // the precache, and any other URL falls through to the fallback,
              // which by construction matches it.
              expiration: { maxEntries: 1 },
              precacheFallback: { fallbackURL: 'index.html' },
            },
          },
        ],
      },
      devOptions: { enabled: false },
    }),
    assertShellIsNotCacheFirst(),
    hangWatchdog(),
  ],
  build: {
    // Two entries, not one. The widget's IFRAME app is built alongside the SPA
    // rather than as a separate bundle so its chunks land in the same
    // `dist/assets/` directory — which means WhiteNoise already serves them
    // (WHITENOISE_ROOT = FRONTEND_DIST_DIR) and the existing immutable-cache
    // rule in config/static_cache.py already applies to their hashed names. A
    // separate outDir would have needed a new route, a new cache rule, and a
    // path-traversal-safe file view.
    //
    // Sharing the build also shares React and canopy-ui between the app and
    // the frame, instead of shipping a second copy of both.
    //
    // `manifest: true` because the shell is rendered by DJANGO and has to
    // resolve these hashed filenames server-side — see
    // apps/tokens/views_embed.py.
    manifest: true,
    rollupOptions: {
      input: {
        index: path.resolve(__dirname, 'index.html'),
        embed: path.resolve(__dirname, 'src/embed/main.tsx'),
        // The sandboxed frame a dynamic view's code runs in. Its shell is
        // rendered by Django from this manifest entry (apps/dynamic_views/frame.py).
        dynamicView: path.resolve(__dirname, 'src/dynamicViews/frame/main.tsx'),
        // `canopy.pdf` for a workspace app's bundle page (apps/workspace_apps/bundles.py::PDF_ENTRY).
        bundlePdf: path.resolve(__dirname, 'src/dynamicViews/frame/bundlePdf.ts'),
        // canopy's look for a bundle page that asks for it (bundles.py::THEME_ENTRY).
        bundleTheme: path.resolve(__dirname, 'src/dynamicViews/frame/bundleTheme.css'),
      },
    },
  },
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
  // Unit tests (vitest) live under src/. e2e/ is Playwright (`npm run test:e2e`)
  // and must be excluded here, else vitest tries to collect its specs and fails.
  // Frontend tests: docs/architecture/testing.md § Frontend tests.
  test: {
    include: ['{src,packages,scripts}/**/*.{test,spec}.{ts,tsx}'],
    // `*.advisory.test.*` checks wording and style: `npm run test:advisory` runs those alone.
    exclude: ['e2e/**', '**/node_modules/**', '**/dist/**', ...(process.env.VITEST_ADVISORY ? [] : ['**/*.advisory.test.*'])],
    // Testing Library's 1 s findBy/waitFor default is too tight on a loaded CI
    // runner (vitest.setup.ts); the test timeout sits above it.
    setupFiles: ['./vitest.setup.ts'],
    testTimeout: 15000,
    // Each test file still gets a fresh DOM and module graph (a VM context), but the
    // worker process and its loaded node_modules (jsdom above all) are reused, which was
    // most of every file's cost under 'forks'. Needs Node 22 (ESM deps loaded via require).
    pool: 'vmForks',
  },
  server: {
    port: 3000,
    // The repo's bundled workspace apps (pages are JSX the server serves) are read
    // by src/workspaceApps/bundledPages.test.tsx through Vite; '.' keeps the default.
    fs: { allow: ['.', path.resolve(__dirname, '../apps/workspace_apps/bundled')] },
    proxy: {
      '/api': API_ORIGIN,
      // WebSocket control channels (realtime supervisor/turn tails, chat). Without
      // this, NO ws feature works under `vite dev` — the socket would hit :3000,
      // which has no /ws handler. ws:true upgrades the proxied connection.
      '/ws': { target: API_ORIGIN.replace('http', 'ws'), ws: true },
      '/health': API_ORIGIN,
      '/accounts': API_ORIGIN,
      // The browser legs of connecting an account (and GitHub/Slack's): full-page
      // navigations and form POSTs the server answers, never SPA routes.
      '/auth': API_ORIGIN,
      '/admin': API_ORIGIN,
      '/static': API_ORIGIN,
      // A workspace app's bundle pages: the sandboxed frame loads these files (apps/workspace_apps/bundles.py).
      // Keep the browser's Host: the server names it in the files' frame-ancestors and in the origins
      // canopy's client may talk to, and the string shorthand would rewrite it to the API's.
      '/app-bundles': { target: API_ORIGIN, changeOrigin: false },
      // The sandbox frame a JSX page runs in, and the built files it and `canopy.pdf` load: Django serves
      // them from `dist/`, so run `npx vite build` first (the browser suite does, e2e/backend.sh).
      '/dynamic-views': { target: API_ORIGIN, changeOrigin: false },
      '/assets': { target: API_ORIGIN, changeOrigin: false },
    },
  },
})
