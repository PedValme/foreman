// A stand-in for the few @hermes/plugin-sdk pieces Foreman's panel uses, so the real plugin/desktop/plugin.js runs in a
// plain browser. It is NOT the SDK: Button is a plain <button>, the composer is the fake chat box on the left, toasts
// are the preview's own. What it records (commands sent, drafts, clipboard, links) shows in the chat box.
(function () {
  'use strict'
  var M = window.__PREVIEW_MODULES__
  if (!M) throw new Error('Run build.py first: out/react.js is missing.')
  var React = M.react

  function atom(value) {
    var v = value
    var subs = new Set()
    return {
      get: function () { return v },
      set: function (next) { if (next === v) return; v = next; subs.forEach(function (f) { f(v) }) },
      listen: function (f) { subs.add(f); return function () { subs.delete(f) } },
      subscribe: function (f) { subs.add(f); f(v); return function () { subs.delete(f) } }
    }
  }

  function useValue(store) {
    return React.useSyncExternalStore(function (cb) { return store.listen(cb) }, store.get, store.get)
  }

  function Button(props) {
    var p = Object.assign({}, props)
    var cls = 'pv-btn pv-btn-' + (p.variant || 'default') + ' pv-btn-' + (p.size || 'default') + (p.className ? ' ' + p.className : '')
    delete p.variant; delete p.size; delete p.className
    return React.createElement('button', Object.assign({ type: 'button', className: cls }, p))
  }

  // What the preview page watches.
  var preview = {
    chat: atom([]),          // [{ kind, text }]
    draft: atom(''),
    toasts: atom([]),
    paneVisible: atom(true),
    wideVisible: atom(false),
    busy: atom(false),
    noticed: [],             // system notices the plugin asked for
    undismissed: [],         // pane ids the plugin asked the host to forget a Close for
    // A snapshot here holds the commands of every chat; as in Foreman, the route leaves them out (`rest`, below) and
    // each chat is answered with its own.
    served: Promise.resolve([]),
    commands: function (sessionId) {
      return new Promise(function (resolve) { setTimeout(resolve, 5) }).then(function () { return preview.served }).then(function (all) {
        return { what: 'commands', problem: null, age: 0, commands: all.filter(function (r) { return !r || !r.sessions || r.sessions.indexOf(sessionId) >= 0 }) }
      })
    }
  }

  function say(kind, text) { preview.chat.set(preview.chat.get().concat([{ kind: kind, text: text, at: Date.now() }]).slice(-8)) }

  var host = {
    state: { busy: preview.busy, focusedSessionId: atom('chat-1'), activeSessionId: atom('chat-1') },
    // Foreman's own read-only method; a page or a test says what it answers.
    request: function (method, params) {
      if (method === 'session.info') return Promise.resolve(preview.info ? preview.info(params) : { cwd: '/home/dev/app' })
      if (method === 'plugin.foreman.act') {
        say('did', JSON.stringify(params))
        return Promise.resolve(preview.act ? preview.act(params) : { id: 'abcdefabcdef' })
      }
      if (method === 'plugin.foreman.read' && params.what === 'commands') return preview.commands(params.session_id)
      if (method === 'plugin.foreman.read') return preview.read ? Promise.resolve(preview.read(params)) : Promise.reject(new Error('no such method'))
      return preview.where ? Promise.resolve(preview.where(method, params)) : Promise.reject(new Error('no such method'))
    },
    composer: {
      submit: function (sessionId, text) { say('sent', text); preview.draft.set(''); return true },
      getDraft: function () { return Promise.resolve(preview.draft.get()) },
      setDraft: function (sessionId, text) { preview.draft.set(text); say('draft', text.trim()); return Promise.resolve(true) },
      insertText: function () { return Promise.resolve(false) },
      focus: function () {}
    },
    notify: function (t) {
      var id = Math.random().toString(36).slice(2)
      preview.toasts.set(preview.toasts.get().concat([{ id: id, title: t.title || '', message: t.message || '' }]))
      setTimeout(function () { preview.toasts.set(preview.toasts.get().filter(function (x) { return x.id !== id })) }, 3500)
      return id
    },
    paneVisibility: function (id) { return id === 'plugin-workspace:foreman' ? preview.wideVisible : preview.paneVisible },
    // Desktop 0.23's reveal: fronts the pane and opens its side. Here it marks the pane visible and says so.
    revealPane: function (id) { say('action', 'revealPane ' + id); preview.paneVisible.set(true) },
    // Desktop 0.23's "forget a remembered Close" (no fronting). Recorded only, for the tests.
    undismissPane: function (id) { preview.undismissed.push(id) },
    openWorkspace: function (id, options) { say('action', 'openWorkspace ' + id); preview.wide = options; if (preview.onWorkspace) preview.onWorkspace(options); return function () { if (options.onClose) options.onClose() } },
    navigate: function (path) { say('action', 'navigate ' + path); if (preview.onNavigate) preview.onNavigate(path) }
  }

  // The chat a composer.top contribution sits above; the real one answers for its own chat.
  var ComposerSession = React.createContext({ sessionId: 'chat-1', storedSessionId: 'chat-1' })

  // Hermes's model menu, reduced to a list of the models `preview.models` gives ([provider, model] each).
  var MenuOpen = React.createContext({ open: false, set: function () {} })
  var CloseMenu = React.createContext(function () {})
  function DropdownMenu(props) { return React.createElement(MenuOpen.Provider, { value: { open: props.open, set: props.onOpenChange } }, React.createElement('span', { className: 'pv-menu' }, props.children)) }
  function DropdownMenuTrigger(props) {
    var menu = React.useContext(MenuOpen)
    return React.cloneElement(props.children, { 'aria-expanded': Boolean(menu.open), onClick: function () { menu.set(!menu.open) } })
  }
  function DropdownMenuContent(props) { return React.useContext(MenuOpen).open ? React.createElement('div', { className: 'pv-menu-list', role: 'menu' }, props.children) : null }
  function ModelCatalogMenu(props) {
    var close = React.useContext(CloseMenu)
    preview.modelMenu = props
    return (preview.models || [['openrouter', 'qwen3-coder'], ['anthropic', 'claude-sonnet-5-6'], ['openai', 'gpt-6']]).map(function (m) {
      var now = props.controller.current
      return React.createElement('button', { key: m.join('/'), type: 'button', role: 'menuitemradio', 'aria-checked': now.provider === m[0] && now.model === m[1],
        onClick: function () { props.controller.select(m[1], m[0]); close() } }, m.join(' / '))
    })
  }

  M['@hermes/plugin-sdk'] = {
    DropdownMenu: DropdownMenu, DropdownMenuTrigger: DropdownMenuTrigger, DropdownMenuContent: DropdownMenuContent,
    ModelCatalogMenu: ModelCatalogMenu, ModelMenuCloseContext: CloseMenu,
    atom: atom,
    useValue: useValue,
    Button: Button,
    host: host,
    COMPOSER_AREAS: { top: 'composer.top' },
    useComposerSession: function () { return React.useContext(ComposerSession) },
    SESSION_ROW_AREAS: { leading: 'sessionRow.leading', trailing: 'sessionRow.trailing' },
    pluginSettingsHref: function (id) { return '/settings?tab=plugins&plugin=' + id },
    PANES_AREA: 'panes',
    PALETTE_AREA: 'palette',
    STATUSBAR_AREAS: { left: 'statusBar.left', right: 'statusBar.right' }
  }

  // A PluginContext with the members the panel uses; every timer and listener is tracked and disposed.
  function createContext(backend) {
    var disposers = []
    var listeners = {}
    var contributions = []
    var storage = {}
    function track(fn) { disposers.push(fn); return fn }
    var ctx = {
      source: 'plugin:foreman',
      register: function (c) { contributions.push(c); return function () {} },
      registerMany: function (cs) { cs.forEach(function (c) { contributions.push(c) }); return function () {} },
      registerSettingsPage: function (page) { contributions.push(Object.assign({ area: 'settings.plugins' }, page)); return function () {} },
      rest: function (path) {
        var said = Promise.resolve(backend(path))
        preview.served = said.then(function (s) { return (s && s.commands) || [] }, function () { return [] })
        return said.then(function (s) {
          if (!s || !s.commands) return s
          var rest = Object.assign({}, s)
          delete rest.commands
          return rest
        })
      },
      onEvent: function (type, fn) {
        (listeners[type] = listeners[type] || []).push(fn)
        return track(function () { listeners[type] = (listeners[type] || []).filter(function (x) { return x !== fn }) })
      },
      onDispose: function (fn) { track(fn) },
      setTimeout: function (fn, ms) { var t = setTimeout(fn, ms); return track(function () { clearTimeout(t) }) },
      setInterval: function (fn, ms) { var t = setInterval(fn, ms); return track(function () { clearInterval(t) }) },
      addEventListener: function (target, type, fn, opts) {
        target.addEventListener(type, fn, opts)
        return track(function () { target.removeEventListener(type, fn, opts) })
      },
      runAction: function (id) { say('action', id); return { ok: true } },
      os: {
        notify: function (n) { preview.noticed.push(n) },
        writeClipboard: function (text) { say('clipboard', text); return Promise.resolve(true) },
        openExternal: function (url) { say('link', url); return Promise.resolve(true) }
      },
      storage: {
        get: function (k, d) { return k in storage ? storage[k] : d },
        set: function (k, v) { storage[k] = v },
        remove: function (k) { delete storage[k] }
      }
    }
    return {
      ctx: ctx,
      contributions: contributions,
      emit: function (type, payload, sessionId) { (listeners[type] || []).slice().forEach(function (fn) { fn({ type: type, payload: payload || {}, session_id: sessionId }) }) },
      dispose: function () { disposers.splice(0).forEach(function (fn) { try { fn() } catch (e) { /* ignore */ } }) }
    }
  }

  window.__PREVIEW_SDK__ = { preview: preview, createContext: createContext, ComposerSession: ComposerSession, useValue: useValue, atom: atom }
})()
