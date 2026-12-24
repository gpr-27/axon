// Axon debug hook (MAIN world, document_start, all frames). Captures console errors/warnings, uncaught
// errors, unhandled rejections and fetch/XHR outcomes, and forwards each as a JSON string through a
// DOM CustomEvent ('__axon_debug') that the isolated-world content script listens for. No bodies,
// headers, cookies or tokens are ever read. Also keeps a small replay buffer so a content script
// injected later can ask for earlier entries ('__axon_debug_req').
(() => {
  const K = Symbol.for('axon.debug.hook');
  try { if (window[K]) return; Object.defineProperty(window, K, { value: true }); } catch (e) { return; }
  const buf = [];
  const T = (s, n) => { s = String(s == null ? '' : s); return s.length > (n || 400) ? s.slice(0, (n || 400) - 1) + '…' : s; };
  const send = (e, replay) => {
    try {
      const j = JSON.stringify(e);
      if (!replay) { buf.push(j); if (buf.length > 200) buf.shift(); }
      document.dispatchEvent(new CustomEvent('__axon_debug', { detail: j }));
    } catch (x) { /* never break the page */ }
  };
  try { document.addEventListener('__axon_debug_req', () => { buf.slice().forEach((j) => { try { document.dispatchEvent(new CustomEvent('__axon_debug', { detail: j })); } catch (x) { /* ignore */ } }); }); } catch (e) { /* ignore */ }
  const fmt = (a) => {
    try {
      return T(Array.prototype.map.call(a, (v) => {
        if (v instanceof Error) return v.stack ? String(v.stack).split('\n').slice(0, 2).join(' ') : v.message;
        if (typeof v === 'string') return v;
        try { return JSON.stringify(v); } catch (x) { return String(v); }
      }).join(' '));
    } catch (e) { return ''; }
  };
  const where = (stack) => {
    try { const m = /\(?((?:https?|file|chrome-extension):\/\/[^\s)]+?):(\d+):\d+\)?\s*$/m.exec(String(stack || '').split('\n').slice(2, 4).join('\n')); return m ? { source: T(m[1].replace(/[?#].*$/, ''), 120), line: +m[2] } : {}; } catch (e) { return {}; }
  };
  ['error', 'warn'].forEach((lvl) => {
    try {
      const orig = console[lvl];
      console[lvl] = function () {
        try { const w = where(new Error().stack); send(Object.assign({ k: 'c', level: lvl, t: Date.now(), msg: fmt(arguments) }, w)); } catch (e) { /* ignore */ }
        return orig.apply(this, arguments);
      };
    } catch (e) { /* ignore */ }
  });
  try {
    window.addEventListener('error', (ev) => {
      try {
        const t = ev.target;
        if (t && t !== window && t.tagName) {
          send({ k: 'c', level: 'resource', t: Date.now(), msg: T('failed to load <' + t.tagName.toLowerCase() + '> ' + maskUrl(t.currentSrc || t.src || t.href || '')) });
        } else {
          send({ k: 'c', level: 'exception', t: Date.now(), msg: T(ev.message || (ev.error && ev.error.message)), source: T(String(ev.filename || '').replace(/[?#].*$/, ''), 120), line: ev.lineno || 0 });
        }
      } catch (e) { /* ignore */ }
    }, true);
    window.addEventListener('unhandledrejection', (ev) => {
      try { const r = ev.reason; send({ k: 'c', level: 'rejection', t: Date.now(), msg: T(r && r.message ? r.message : r) }); } catch (e) { /* ignore */ }
    });
  } catch (e) { /* ignore */ }
  function maskUrl(u) {
    try {
      const x = new URL(String(u), location.href);
      const q = [];
      x.searchParams.forEach((v, k) => q.push(k + '=' + (v.length > 20 ? '***' : v)));
      return T(x.origin + x.pathname + (q.length ? '?' + q.join('&') : ''), 300);
    } catch (e) { return T(String(u).replace(/[?#].*$/, ''), 300); }
  }
  const net = (method, url, status, ms, err) => send({ k: 'n', t: Date.now(), method: String(method || 'GET').toUpperCase(), url: maskUrl(url), status: status || 0, ms: Math.round(ms), ok: !err && status >= 200 && status < 400, err: err ? T(err, 200) : undefined });
  try {
    const f = window.fetch;
    if (typeof f === 'function') {
      window.fetch = function (input, init) {
        const t0 = performance.now();
        let method = 'GET', url = '';
        try { method = (init && init.method) || (input && input.method) || 'GET'; url = typeof input === 'string' ? input : (input && (input.url || input.href)) || String(input); } catch (e) { /* ignore */ }
        const p = f.apply(this, arguments);
        try { p.then((r) => net(method, url, r.status, performance.now() - t0), (e) => net(method, url, 0, performance.now() - t0, (e && e.message) || 'network error')); } catch (e) { /* ignore */ }
        return p;
      };
    }
    const XP = window.XMLHttpRequest && XMLHttpRequest.prototype;
    if (XP) {
      const o = XP.open, s = XP.send;
      XP.open = function (m, u) { try { this.__ax = { m, u }; } catch (e) { /* ignore */ } return o.apply(this, arguments); };
      XP.send = function () {
        try {
          const t0 = performance.now(), d = this.__ax || {};
          this.addEventListener('loadend', () => { try { net(d.m, d.u, this.status, performance.now() - t0, this.status === 0 ? 'network error' : ''); } catch (e) { /* ignore */ } });
        } catch (e) { /* ignore */ }
        return s.apply(this, arguments);
      };
    }
  } catch (e) { /* ignore */ }
})();
// Message boxes of the page. While an action of Axon runs (until `until`, set by the panel for that action only), they
// do not open: a box would stop the page and Axon with it. The page gets the answer of somebody who closed it: nothing,
// No, or no text. Never Yes. At any other time the real ones open, for the person.
(() => {
  const K = Symbol.for('axon.dialogs');
  if (window[K]) return;
  const D = { until: 0, seen: [] };
  try { Object.defineProperty(window, K, { value: D }); } catch (e) { return; }
  for (const [name, answer] of [['alert', undefined], ['confirm', false], ['prompt', null], ['print', undefined]]) {
    const real = window[name];
    if (typeof real !== 'function') continue;
    window[name] = function (text) {
      if (Date.now() >= D.until) return real.apply(window, arguments);
      let words = '';
      try { words = text === undefined ? '' : String(text).slice(0, 300); } catch (e) { /* not a text */ }
      if (D.seen.length < 10) D.seen.push({ name, words });
      return answer;
    };
  }
  // Chrome blocks a window that opens without a click of the person. The page then seems to do nothing: say what it wanted.
  const open = window.open;
  if (typeof open === 'function') window.open = function (url) {
    const w = open.apply(window, arguments);
    if (!w && Date.now() < D.until && D.seen.length < 10) {
      let words = '';
      try { words = new URL(String(url || 'about:blank'), document.baseURI).href.slice(0, 300); } catch (e) { /* not an address */ }
      D.seen.push({ name: 'open', words });
    }
    return w;
  };
})();
