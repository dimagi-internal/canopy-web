/*
 * canopy's client for a workspace app's BUNDLE page (apps/workspace_apps/bundles.py), injected
 * into every HTML file of the bundle ahead of the page's own scripts. A classic script, so
 * `window.canopy` exists before any of the page's code runs.
 *
 * The same calls a JSX page has (frontend/src/dynamicViews/frame/main.tsx), over the same
 * postMessage protocol (frontend/src/dynamicViews/protocol.ts): the document is an opaque
 * origin with no network but its own files, so everything goes to the canopy page that framed
 * it, which answers by the app's rules, as the viewer. Messages are accepted only from
 * window.parent at an origin the server named (`window.CANOPY_DV.origins`).
 *
 * What a bundle page adds: `canopy.ready` (a promise of the context, since the page's own
 * scripts run before canopy has spoken), `canopy.app` once it has, `canopy.open(page, params,
 * {newTab})` to open another page of the app (by slug, or by a bundle path such as
 * "kanban/kanban.html?id=5"), and links: a click on a link to another file of the bundle opens
 * that page, an https link opens in a new tab, any other leaves through `canopy.navigate`.
 *
 * What the canopy page does for it outside the frame (each checked there, frontend/src/dynamicViews/
 * frameOut.ts): `canopy.open(httpsUrl)` a new tab, `canopy.page.setParams(params)` the page's own URL
 * without a reload, `canopy.clipboard.write(text)`, `canopy.download(name, mime, data)`. Every
 * pointerdown and keydown is reported (`gesture`), so a drag's drop can still open a write lease.
 */
(function () {
  'use strict'
  var CHANNEL = 'canopy-dynamic-view'
  var ORIGINS = (window.CANOPY_DV && window.CANOPY_DV.origins) || []
  var ancestor = location.ancestorOrigins && location.ancestorOrigins[0]
  var parentOrigin = ancestor && ORIGINS.indexOf(ancestor) >= 0 ? ancestor : null
  // This file's directory in the bundle: /…/app-bundles/<id>/ (the bundle's root).
  var ROOT = (function () {
    var m = location.pathname.match(/^(.*\/app-bundles\/[0-9a-f]{64}\/)/)
    return m ? m[1] : '/'
  })()

  function toHost(msg) {
    msg.channel = CHANNEL
    var targets = parentOrigin ? [parentOrigin] : ORIGINS
    for (var i = 0; i < targets.length; i++) window.parent.postMessage(msg, targets[i])
  }

  var nextId = 1
  var pending = {}
  var statusListeners = {}
  var pageActions = {}
  var browserHandlers = {}
  // canopy.mode / canopy.google (docs/architecture/local-and-server-modes.md): the person's mode and the catalogue.
  var modeNow = { current: 'server', available: ['server'] }
  var catalogue = {}
  var modeHandlers = []
  var context = null
  // The site framing this app page (/embed/app), as the canopy page said; null everywhere else.
  var hostNow = null
  var NO_HOST = 'This page is not shown inside another site, so there is no host to send it to. ' +
    'Check canopy.host.available and show your own way to do this here.'
  var resolveReady
  var ready = new Promise(function (resolve) { resolveReady = resolve })

  function ask(build) {
    var id = nextId++
    return new Promise(function (resolve, reject) {
      pending[id] = { resolve: resolve, reject: reject }
      toHost(build(id))
    })
  }

  /** A read's rows carry `more`, `next` and `count` (protocol.ts `Rows`): readable, not listed among the rows. */
  function quiet(data) {
    if (Array.isArray(data) && Object.prototype.hasOwnProperty.call(data, 'more')) {
      ['more', 'next', 'count'].forEach(function (k) {
        if (Object.prototype.hasOwnProperty.call(data, k)) Object.defineProperty(data, k, { enumerable: false })
      })
    }
    return data
  }

  function rejection(msg) {
    var e = new Error(msg.error)
    if (msg.code) { e.error = msg.code; e.code = msg.code }
    if (msg.connect_url) e.connect_url = msg.connect_url
    return e
  }

  var ABSOLUTE = /^[a-z][a-z0-9+.-]*:/i
  function openUrl(u) { return ask(function (id) { return { type: 'open-url', id: id, url: String(u) } }) }

  function strings(params) {
    var out = {}
    Object.keys(params || {}).forEach(function (k) {
      if (params[k] != null) out[k] = String(params[k])
    })
    return out
  }

  /** A slug, or a bundle path ("kanban/kanban.html?id=5", "/kanban/kanban.html"), to {page, params}. */
  function resolvePage(target, params) {
    var pages = (context && context.pages) || []
    var given = String(target || '')
    for (var i = 0; i < pages.length; i++) if (pages[i].slug === given) return { page: given, params: strings(params) }
    var u
    try { u = new URL(given, location.origin + ROOT) } catch (e) { return null }
    if (u.pathname.indexOf(ROOT) !== 0) return null
    var path = decodeURIComponent(u.pathname.slice(ROOT.length))
    for (var j = 0; j < pages.length; j++) {
      if (pages[j].entry === path) {
        var p = {}
        u.searchParams.forEach(function (v, k) { p[k] = v })
        return { page: pages[j].slug, params: Object.assign(p, strings(params)) }
      }
    }
    return null
  }

  var canopy = {
    /** Resolves {app, scope, browser} once the canopy page has drawn this page. */
    ready: ready,
    /** The app's calls (see appApi), once ready; null before. */
    app: null,
    /** The tab beside the browser extension's panel; null outside the panel. */
    browser: null,
    /** The site that frames this app page (docs/architecture/embedding-app-pages.md): `available` is true
     *  only there; `emit(name, payload)` sends one of the app's declared host events, from a click. */
    host: {
      get available() { return hostNow !== null },
      get events() { return hostNow ? hostNow.events.slice() : [] },
      emit: function (name, payload) {
        if (!hostNow) return Promise.reject(new Error(NO_HOST))
        return ask(function (id) {
          return { type: 'host-emit', id: id, name: String(name == null ? '' : name), payload: payload === undefined ? null : payload }
        })
      },
    },
    scope: null,
    read: function (model, opts) {
      opts = opts || {}
      return ask(function (id) { return { type: 'read', id: id, request: { model: model, params: opts.params, path: opts.path } } })
    },
    navigate: function (path) {
      if (typeof path === 'string' && path) toHost({ type: 'navigate', path: path })
    },
    /** Open another page of this app as a full canopy page (`{newTab: true}`: a tab, from a click), or an
     *  https address in a new tab (from a click; resolves once opened, rejects with the reason). */
    open: function (target, params, options) {
      var to = resolvePage(target, params)
      if (!to && ABSOLUTE.test(String(target || ''))) return openUrl(target)
      if (!to) throw new Error('this app has no page "' + target + '"')
      toHost({ type: 'go', page: to.page, params: to.params, newTab: !!(options && options.newTab) })
      return Promise.resolve(null)
    },
    /** `canopy.open(url)` for an https address, by a name that says so. */
    openExternal: function (u) { return openUrl(u) },
    /** Draw this page again from the start, as a reload would. A page must not reload or navigate its own
     *  frame (canopy stops answering a frame whose document was replaced), so it asks canopy to. */
    reload: function () { toHost({ type: 'reload' }) },
    /** Copy text to the viewer's clipboard, from a click. */
    clipboard: {
      write: function (text) { return ask(function (id) { return { type: 'clipboard', id: id, text: String(text == null ? '' : text) } }) },
    },
    /** Save a file (text, an ArrayBuffer, a Uint8Array or a Blob), from a click. Resolves {name}. */
    download: function (name, mime, data) {
      return ask(function (id) { return { type: 'download', id: id, name: name, mime: mime, data: data } })
    },
    /** A PDF's text and where it sits, read in this frame: nothing is sent anywhere. The same reader, answer and
     *  error codes as a JSX page (frontend/src/dynamicViews/frame/pdf.ts), fetched on the first call. */
    pdf: {
      text: function (data, options) { return pdfReader().then(function (read) { return read(data, options || {}) }) },
    },
    runAgentTask: function (request) {
      request = request || {}
      var onStatus = request.onStatus
      var rest = Object.assign({}, request)
      delete rest.onStatus
      var asked = 0
      return ask(function (id) {
        asked = id
        if (typeof onStatus === 'function') statusListeners[id] = onStatus
        return { type: 'agent-task', id: id, request: rest }
      }).finally(function () { delete statusListeners[asked] })
    },
    agentTask: function (taskId) {
      return ask(function (id) { return { type: 'agent-task-read', id: id, taskId: taskId } })
    },
    /** canopy's AI model, for a member page of an app that declares `ai` (docs/architecture/app-ai.md):
     *  complete({model: 'fast'|'smart', system, messages, max_tokens, json_schema, tools, web_search, feature})
     *  → {text, content, stop_reason, model, usage, json?}. */
    ai: {
      complete: function (req) { return ask(function (id) { return { type: 'app', id: id, request: { op: 'ai', request: req || {} } } }) },
    },
    /** The page's mode, chosen by the person: 'local' (the tab beside the extension's panel) or 'server'
     *  (through canopy-web). Never switched by a failure. `available` is ['server'] outside the panel. */
    mode: {
      get current() { return modeNow.current },
      get available() { return modeNow.available.slice() },
      /** Switch this app's mode, from a click (the panel's own switch does the same). */
      set: function (mode) { return ask(function (id) { return { type: 'mode-set', id: id, mode: mode } }) },
      on: function (handler) {
        if (typeof handler !== 'function') throw new Error('canopy.mode.on(handler): handler must be a function')
        modeHandlers.push(handler)
        return function () { var i = modeHandlers.indexOf(handler); if (i >= 0) modeHandlers.splice(i, 1) }
      },
    },
    /** Google operations by name, run in the page's mode; each answer carries the `mode` it ran in. An
     *  operation the mode lacks rejects `not_in_mode`, a local one with nothing on screen `not_on_screen`. */
    google: {
      get ops() { return JSON.parse(JSON.stringify(catalogue)) },
      can: function (op) { return !!(catalogue[op] && catalogue[op].modes.indexOf(modeNow.current) >= 0) },
      run: googleRun,
      gmail: {
        thread: function (args) { return googleRun('gmail.thread', args) },
        draft: function (args) { return googleRun('gmail.draft', args) },
        openEmail: function () { return googleRun('gmail.open_email') },
        fillCompose: function (args) { return googleRun('gmail.fill_compose', args) },
        composeRecipients: function () { return googleRun('gmail.compose_recipients') },
      },
    },
    connection: {
      request: function (req) { return ask(function (id) { return { type: 'connection-call', id: id, request: req } }) },
      begin: function () { return ask(function (id) { return { type: 'connection-begin', id: id } }) },
      /** canopy's own "connect your account" box, drawn into `into` (an element or a selector, whose content it
       *  replaces) for the error a call to a connected account rejected with: its reason and, when connecting would
       *  fix it, the button. `prompt(null, into)` takes it away. Returns whether there is a button to press. */
      prompt: connectPrompt,
      /** Feature checks (frontend/src/dynamicViews/connectionCalls.ts::CONNECTION_CAPABILITIES). */
      capabilities: ['allow_duplicates', 'gesture_leases'],
    },
    page: {
      setState: function (state) { toHost({ type: 'page-state', state: state }) },
      /** Replace this page's URL parameters in canopy's address bar, with no reload; `canopy.app.params` follows.
       *  (The frame's own `location.search` keeps the params it was opened with.) */
      setParams: function (params) {
        return ask(function (id) { return { type: 'page-params', id: id, params: strings(params) } }).then(function (written) {
          if (canopy.app) canopy.app.params = written
          return written
        })
      },
      registerAction: function (name, run, options) {
        if (typeof run !== 'function') throw new Error('registerAction(name, run, options): run must be a function')
        pageActions[name] = run
        toHost({ type: 'page-action-register', spec: Object.assign({ name: name }, options || {}) })
      },
      unregisterAction: function (name) {
        delete pageActions[name]
        toHost({ type: 'page-action-unregister', name: name })
      },
      ask: function (text) {
        if (typeof text === 'string' && text.trim()) toHost({ type: 'page-ask', text: text })
      },
    },
  }

  function connectPrompt(error, into, options) {
    var box = typeof into === 'string' ? document.querySelector(into) : into
    if (!box || !box.appendChild) throw new Error('canopy.connection.prompt(error, into): into must be an element on the page')
    box.textContent = ''
    if (!error) return false
    function add(parent, tag, text, css) {
      var el = document.createElement(tag)
      el.textContent = text
      el.style.cssText = css
      parent.appendChild(el)
      return el
    }
    var message = error.message || String(error)
    var url = error.connect_url
    if (!url) {
      add(box, 'div', message, 'color:var(--destructive,#b3261e);font-size:14px').setAttribute('role', 'alert')
      return false
    }
    // The theme's variables where the page has them; colours that follow the page's own otherwise.
    var card = add(box, 'section', '', 'box-sizing:border-box;padding:16px;border:1px solid var(--border,rgba(128,128,128,.4));' +
      'border-radius:var(--radius,10px);background:var(--card,transparent);color:var(--card-foreground,inherit);font-size:14px;line-height:1.5')
    add(card, 'h2', (options && options.title) || 'Connect your account', 'margin:0 0 4px;font-size:14px;font-weight:600')
    add(card, 'p', message, 'margin:0 0 12px;color:var(--muted-foreground,inherit)')
    var button = add(card, 'button', 'Connect', 'padding:6px 12px;border:0;border-radius:calc(var(--radius,10px) - 4px);cursor:pointer;' +
      'background:var(--primary,#b45309);color:var(--primary-foreground,#fff);font:inherit;font-weight:500')
    button.type = 'button'
    button.addEventListener('click', function () { canopy.navigate(url) })
    return true
  }

  function appApi(ctx) {
    function call(request) { return ask(function (id) { return { type: 'app', id: id, request: request } }) }
    var model = ctx.dataModel || {}
    return {
      key: ctx.key, name: ctx.name, page: ctx.page, params: ctx.params || {}, roles: ctx.roles || [],
      dataModel: model, settings: ctx.settings || {}, draft: !!ctx.draft, practice: !!ctx.practice,
      query: function (collection, opts) { return call(Object.assign({ op: 'query', collection: collection }, opts || {})) },
      act: function (action, opts) { return call(Object.assign({ op: 'act', action: action }, opts || {})) },
      bulk: function (action, opts) { return call(Object.assign({ op: 'bulk', action: action }, opts || {})) },
      createMany: function (action, inputs, params) {
        return call({ op: 'create_many', action: action, inputs: inputs, params: params })
      },
      link: function (link, record) { return call({ op: 'link', link: link, record: record }) },
      history: function (record) { return call({ op: 'history', record: record }) },
      upload: function (collection, field, file) {
        return file.arrayBuffer().then(function (bytes) {
          return call({ op: 'upload', collection: collection, field: field, name: file.name, type: file.type, bytes: bytes })
        })
      },
      openFile: function (id) { call({ op: 'open_file', id: id }) },
      go: function (page, params, options) { canopy.open(page, params, options) },
      field: function (collection, name) { return ((model[collection] || {}).fields || {})[name] },
      tasks: {
        declared: model._tasks || null,
        query: function (filters) { return call({ op: 'tasks_query', filters: filters || {} }) },
        act: function (name, opts) { return call(Object.assign({ op: 'tasks_act', name: name }, opts || {})) },
      },
    }
  }

  // canopy's PDF reader is a module of canopy's build; the server names its address (`bundles.py::PDF_ENTRY`)
  // and the frame's policy admits its files. It leaves its function on the window, as an entry exports nothing.
  var reader = null
  function pdfReader() {
    if (reader) return reader
    var from = window.CANOPY_DV && window.CANOPY_DV.pdf
    reader = (from ? import(new URL(from, location.origin).href) : Promise.reject(new Error('no reader'))).then(function () {
      return window.CANOPY_PDF_TEXT
    }).catch(function () {
      reader = null // the next call tries again
      var e = new Error("canopy's PDF reader could not be loaded. Try again.")
      e.code = 'unavailable'
      throw e
    })
    return reader
  }

  function googleRun(op, args) {
    return ask(function (id) { return { type: 'google', id: id, op: op, args: args || {} } })
  }

  function browserApi(info) {
    function call(request) {
      return ask(function (id) { return { type: 'browser', id: id, request: request } })
    }
    return {
      adapter: info.adapter,
      capabilities: (info.capabilities || []).slice(),
      acts: (info.acts || []).slice(),
      events: (info.events || []).slice(),
      context: function () { return call({ op: 'context' }) },
      request: function (capability, args) { return call({ op: 'request', capability: capability, args: args || {} }) },
      on: function (event, handler) {
        if (typeof handler !== 'function') throw new Error('canopy.browser.on(event, handler): handler must be a function')
        if (event !== 'context' && (info.events || []).indexOf(event) < 0) throw new Error('this page does not declare the browser event "' + event + '"')
        var set = browserHandlers[event] || (browserHandlers[event] = [])
        set.push(handler)
        return function () { var i = set.indexOf(handler); if (i >= 0) set.splice(i, 1) }
      },
      open: function (u) { return call({ op: 'open', url: u }) },
    }
  }

  function reportError(e, where) {
    var msg = { type: 'error', message: e && e.message ? e.message : String(e) }
    if (where) msg.source = where
    var stack = e && typeof e.stack === 'string' ? e.stack : ''
    if (stack) msg.stack = stack.slice(0, 2000)
    toHost(msg)
    // The same error as canopy counts it: its type and line, never the message (`page_health.py`).
    var line = /:(\d+):\d+$/.exec(where || '')
    if (!line) stack.replace(STACK_URL, function (at, u) {
      if (!line && ownScript(u) && !CLIENT.test(u)) line = /:(\d+):\d+$/.exec(at)
      return at
    })
    toHost({ type: 'fault', error: e && typeof e.name === 'string' && e.name ? e.name : 'Error', line: line ? Number(line[1]) : 0 })
  }

  // Only errors from THIS page's own scripts are the page's to report. The window's `error` and
  // `unhandledrejection` events also fire for code that runs here without being the page's: a
  // browser extension's main-world script (CSP does not stop those), which in this sandboxed,
  // opaque-origin frame fails as soon as it touches localStorage ("Failed to read the
  // 'localStorage' property … sandboxed") even when the bundle never reads storage. The page's own scripts are this bundle's files and
  // canopy's client (the CSP allows nothing else), so anything else is logged here, not drawn.
  // Script FILES only: the CSP admits no inline page script or handler attribute, and Chrome
  // attributes injected code that has no URL (an extension's executeScript) to the document,
  // so an error "from" an .html file is never the page's own.
  var CLIENT = /\/app-bundles\/client\.js$/
  var HERE = (function () { try { return new URL(location.href) } catch (e) { return null } })()
  function ownScript(url) {
    if (!url || !HERE) return false
    var u
    try { u = new URL(url, HERE.href) } catch (e) { return false }
    if (u.protocol !== HERE.protocol || u.host !== HERE.host || !/\.m?js$/i.test(u.pathname)) return false
    return u.pathname.indexOf(ROOT) === 0 || CLIENT.test(u.pathname)
  }
  var STACK_URL = /\b([a-z][a-z0-9+.-]*:\/\/[^\s)'"]+?)(?::\d+){1,2}(?=[\s)]|$)/gim
  // A rejection carries no filename: judge it by the URLs in its stack. A reason with no stack
  // URL at all (a string, a plain object) cannot be placed, so it is reported as the page's.
  function ownRejection(reason) {
    var stack = reason && typeof reason.stack === 'string' ? reason.stack : ''
    var urls = []
    stack.replace(STACK_URL, function (_, u) { urls.push(u); return _ })
    if (!urls.length) return true
    for (var i = 0; i < urls.length; i++) if (ownScript(urls[i])) return true
    return false
  }
  function ignored(what, detail) {
    try { console.warn('[canopy] not reporting an error from outside this page (' + what + '):', detail) } catch (e) { /* no console */ }
  }

  function runPageAction(id, name, args) {
    var run = pageActions[name]
    Promise.resolve().then(function () {
      if (!run) throw new Error('this page offers no action "' + name + '"')
      return run(args || {})
    }).then(function (data) {
      toHost({ type: 'page-action-result', id: id, ok: true, data: JSON.parse(JSON.stringify(data == null ? null : data)) })
    }, function (e) {
      toHost({ type: 'page-action-result', id: id, ok: false, error: e && e.message ? e.message : String(e) })
    })
  }

  window.addEventListener('message', function (ev) {
    if (ev.source !== window.parent || ORIGINS.indexOf(ev.origin) < 0) return
    if (parentOrigin && ev.origin !== parentOrigin) return
    parentOrigin = ev.origin
    var msg = ev.data
    if (!msg || typeof msg !== 'object' || msg.channel !== CHANNEL || typeof msg.type !== 'string') return
    if (msg.type === 'render') {
      document.documentElement.classList.toggle('dark', msg.theme === 'dark')
      browserHandlers = {}
      context = Object.assign({}, msg.app || {}, { pages: (msg.bundle && msg.bundle.pages) || [] })
      canopy.app = msg.app ? appApi(msg.app) : null
      canopy.browser = msg.browser ? browserApi(msg.browser) : null
      hostNow = msg.host ? { events: (msg.host.events || []).slice() } : null
      modeNow = msg.mode || { current: 'server', available: ['server'] }
      catalogue = msg.google || {}
      canopy.scope = msg.scope || null
      resolveReady({ app: canopy.app, scope: canopy.scope, browser: canopy.browser })
      try { window.dispatchEvent(new CustomEvent('canopy:ready', { detail: { app: canopy.app } })) } catch (e) { reportError(e) }
    } else if (msg.type === 'agent-task-status') {
      try { if (statusListeners[msg.id]) statusListeners[msg.id](msg.task) } catch (e) { reportError(e) }
    } else if (msg.type === 'mode') {
      modeNow = msg.mode
      modeHandlers.slice().forEach(function (h) {
        try { h({ current: modeNow.current, available: modeNow.available.slice() }) } catch (e) { reportError(e) }
      })
    } else if (msg.type === 'browser-event') {
      (browserHandlers[msg.event] || []).slice().forEach(function (h) {
        try { h(msg.data) } catch (e) { reportError(e) }
      })
    } else if (msg.type === 'page-action') {
      runPageAction(msg.id, msg.name, msg.args)
    } else if (msg.type === 'read-result') {
      var waiter = pending[msg.id]
      if (!waiter) return
      delete pending[msg.id]
      if (msg.ok) waiter.resolve(quiet(msg.data))
      else waiter.reject(rejection(msg))
    }
  })

  // Links: another file of the bundle is another page of the app; anything else leaves through
  // the canopy page, which confirms an outside address. The frame never navigates itself.
  document.addEventListener('click', function (ev) {
    var a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null
    if (!a || ev.defaultPrevented) return
    var href = a.getAttribute('href') || ''
    if (/^(blob:|data:|#|javascript:)/i.test(href) || a.hasAttribute('download')) return
    ev.preventDefault()
    var to = resolvePage(href)
    if (to) toHost({ type: 'go', page: to.page, params: to.params, newTab: a.target === '_blank' })
    else if (/^https:/i.test(a.href) && !(new URL(a.href).origin === location.origin && new URL(a.href).pathname.indexOf(ROOT) === 0)) openUrl(a.href).catch(reportError)
    else if (/^(https?:|mailto:)/i.test(a.href) && new URL(a.href, location.href).pathname.indexOf(ROOT) !== 0) canopy.navigate(a.href)
    else reportError(new Error('this app has no page at "' + href + '"'))
  })

  // window.open has no popups to open here: route it like a link.
  window.open = function (target) {
    var to = target ? resolvePage(String(target)) : null
    if (to) toHost({ type: 'go', page: to.page, params: to.params, newTab: true })
    else if (target && /^https:/i.test(String(target))) openUrl(target).catch(reportError)
    else if (target) canopy.navigate(String(target))
    return null
  }

  // A pointerdown or keydown: the canopy page believes it only if it sees a live click on this frame,
  // and then lets a drop (or a write after an awaited dialog) open a lease. At most one every 250 ms.
  var lastGesture = 0
  function gesture() {
    var t = Date.now()
    if (t - lastGesture < 250) return
    lastGesture = t
    toHost({ type: 'gesture' })
  }
  document.addEventListener('pointerdown', gesture, { capture: true, passive: true })
  document.addEventListener('keydown', gesture, { capture: true, passive: true })

  window.addEventListener('error', function (ev) {
    var where = ev.filename ? ev.filename + ':' + (ev.lineno || 0) + ':' + (ev.colno || 0) : ''
    if (!ownScript(ev.filename)) return ignored(where || 'no source file', ev.error || ev.message)
    reportError(ev.error || ev.message, where)
  })
  window.addEventListener('unhandledrejection', function (ev) {
    if (!ownRejection(ev.reason)) return ignored('rejection', ev.reason)
    reportError(ev.reason)
  })

  var last = -1
  function report() {
    var height = Math.ceil(document.documentElement.scrollHeight)
    if (height === last) return
    last = height
    toHost({ type: 'resize', height: height })
  }

  Object.defineProperty(window, 'canopy', { value: canopy, writable: false, configurable: false })
  if (window.self === window.top) return
  toHost({ type: 'ready' })
  function watch() {
    new ResizeObserver(report).observe(document.documentElement)
    new MutationObserver(report).observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true })
    report()
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch)
  else watch()
})()
