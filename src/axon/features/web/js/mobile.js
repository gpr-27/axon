
// ---- phone shell: keep the screen exactly the visible area while the keyboard is open ----
(() => {
  const root = document.documentElement, vv = window.visualViewport;
  const loop = /^(localhost|127\.\d+\.\d+\.\d+|\[?::1\]?)$/.test(location.hostname);
  if (!loop) root.classList.add('is-phone');   // the Terminal and Browser tools run on the computer, not on a paired phone
  let raf = 0;
  const fit = () => {
    raf = 0;
    const h = vv ? vv.height : innerHeight;
    const kb = vv ? Math.max(0, innerHeight - vv.height - vv.offsetTop) : 0;
    const open = kb > 120 && matchMedia('(max-width:900px),(pointer:coarse)').matches;
    root.style.setProperty('--vvh', Math.round(h) + 'px');
    root.classList.toggle('kb-open', open);
    if (open && (window.scrollY || (vv && vv.offsetTop))) window.scrollTo(0, 0);   // the page itself never scrolls; the sheet follows the visible area
  };
  const sched = () => { if (!raf) raf = requestAnimationFrame(fit); };
  if (vv) { vv.addEventListener('resize', sched); vv.addEventListener('scroll', sched); }
  addEventListener('orientationchange', () => setTimeout(sched, 250));
  addEventListener('resize', sched);
  document.addEventListener('focusin', (e) => { if (e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) setTimeout(() => { sched(); try { e.target.scrollIntoView({ block: 'nearest' }); } catch (_) {} }, 300); });
  sched();
  // the progress slide-over gets one visible close button (it was only closable by tapping the dimmed strip)
  const addClose = () => {
    const rp = document.getElementById('rpanel');
    if (!rp || rp.querySelector('.mclose')) return !!rp;
    const b = document.createElement('button'); b.type = 'button'; b.className = 'mclose'; b.setAttribute('aria-label', 'Close panel'); b.textContent = '\u2715';
    b.addEventListener('click', () => { if (typeof togglePanel === 'function') togglePanel('right'); else document.body.classList.remove('drawer-right'); });
    rp.append(b); return true;
  };
  if (!addClose()) { const mo = new MutationObserver(() => { if (addClose()) mo.disconnect(); }); mo.observe(document.body, { childList: true, subtree: true }); }
})();

// ---- phone: Back closes what is open on top (a menu, a dialog, the progress panel) instead of leaving the chat under it ----
(() => {
  if (!matchMedia('(max-width:900px),(pointer:coarse)').matches) return;
  const LAYERS = ':scope>:is(.scrim,.wbmenu,.tab-pop,.ctxmenu,.mg-pop)';
  const drawer = () => document.body.classList.contains('drawer-right');
  const top = () => [...document.body.querySelectorAll(LAYERS)].pop();
  const ours = () => !!(history.state && history.state.axLayer);
  let open = false;
  const look = () => {
    const now = drawer() || !!top(); if (now === open) return; open = now;
    if (now) { if (!ours()) history.pushState({ axLayer: 1 }, '', location.href); }
    else if (ours()) history.back();                      // closed by a tap: its step leaves the history too. A menu item that went to another page is on top of it, and stays.
  };
  new MutationObserver(look).observe(document.body, { childList: true, attributes: true, attributeFilter: ['class'] });
  addEventListener('popstate', () => {
    if (ours()) { if (!open) history.back(); return; }    // the step of a layer that is long closed
    if (!open) return;
    open = false;
    const el = top();
    if (!el) togglePanel('right', false);
    else {
      el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      setTimeout(() => { if (el.isConnected) el.remove(); look(); }, 60);         // what was under it, if anything, gets a step of its own
    }
  });
})();

// ---- phone: say when the computer cannot be reached, go on by itself when it is back, and keep what was typed ----
(() => {
  if (!onPhone()) return;
  // The browser's own bars take the colour of the top bar, in light and dark.
  const tint = h('meta', { name: 'theme-color' }), paint = () => {
    for (let el = document.querySelector('.ide>.top') || document.body; el; el = el.parentElement) { const c = getComputedStyle(el).backgroundColor; if (!/,\s*0\)$/.test(c)) { tint.content = c; return; } }
  };
  document.head.append(tint); setTimeout(paint, 1000); matchMedia('(prefers-color-scheme:dark)').addEventListener('change', () => setTimeout(paint, 100));
  new MutationObserver(paint).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  const EVERY = 5000, LONG = 20000;
  const text = h('span'), help = h('button', { class: 'mini', type: 'button', 'aria-expanded': 'false', onclick: () => { more.hidden = !more.hidden; help.setAttribute('aria-expanded', String(!more.hidden)); } }, 'Help');
  const more = h('p', { hidden: true }, 'This page keeps trying. Wake the computer and open Axon there. If the computer or this phone changed networks, or Axon was started again, type /phone in Axon and scan the new code. What you typed stays here.');
  const bar = h('div', { class: 'ax-down', role: 'status', hidden: true }, h('div', null, h('span', { class: 'spin' }), text, help), more);
  document.body.append(bar);
  let since = 0, asking = false, hiddenAt = 0;
  const chats = () => (UI.tabs || []).map(t => t.C).filter(C => C && !C.closed);
  // A stream can be dead without the browser knowing: it goes on after the last event it had, so nothing is lost or drawn twice.
  const resume = () => { for (const C of chats()) if (C.es) { C.offline = false; C.offlineSince = 0; connectEvents(C, C.st || { busy: false, seq: C.lastSeq || 0 }); refreshState(C, true); } };
  const draw = () => {
    bar.hidden = !since; document.documentElement.classList.toggle('ax-lost', !!since); if (!since) { more.hidden = true; return; }
    const long = Date.now() - since > LONG; help.hidden = !long;
    text.textContent = navigator.onLine === false ? 'This phone is offline' : long ? 'Computer is asleep or Axon is closed' : 'Reconnecting\u2026';
  };
  const ask = async () => {
    if (asking || document.hidden) return; asking = true;
    const stop = new AbortController(), t = setTimeout(() => stop.abort(), 6000), was = hiddenAt;
    try {
      const r = await fetch('/api/info', { credentials: 'same-origin', signal: stop.signal });
      if (r.status === 401) { authLost(); return; }
      if (since) { since = 0; resume(); }
    } catch (e) { if (hiddenAt === was && !document.hidden) since = since || Date.now(); }       // a request that the phone's sleep cut short says nothing
    finally { clearTimeout(t); asking = false; draw(); }
  };
  setInterval(() => { draw(); ask(); }, EVERY);
  addEventListener('online', ask); addEventListener('offline', () => { since = since || Date.now(); draw(); });

  const key = (C) => 'axon-draft:' + (C.sid || 'new');
  const keep = () => { for (const C of chats()) if (C.ta) { const v = C.ta.value; if (v.trim()) lsSet(key(C), v.slice(0, 100000)); else lsSet(key(C), ''); } };
  const restore = () => { for (const C of chats()) if (C.ta && !C.drafted) { C.drafted = true; const v = lsGet(key(C)); if (v && !C.ta.value) { C.ta.value = v; C.ta.dispatchEvent(new Event('input')); } } };
  setInterval(restore, 700);
  addEventListener('pagehide', keep);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { hiddenAt = Date.now(); keep(); return; }
    if (hiddenAt && Date.now() - hiddenAt > 10000) resume();
    ask();
  });
  addEventListener('pageshow', (e) => { if (e.persisted) { resume(); ask(); } });
})();
