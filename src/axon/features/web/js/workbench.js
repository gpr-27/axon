
// ---------- workbench: side panels, toolbar, menus ----------
const WB_ICON = {
  progress: 'M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01', terminal: 'M4 5h16v14H4zM8 10l3 2-3 2M13 14h4', changes: 'M5 4h14v16H5zM9 10h6M12 7v6M9 16h6',
  browser: 'M12 3a9 9 0 100 18 9 9 0 000-18zM3 12h18M12 3c3.2 3.6 3.2 14.4 0 18M12 3c-3.2 3.6-3.2 14.4 0 18', files: 'M4 6h6l2 2h8v10H4z', more: 'M5 11.4a.6.6 0 100 1.2.6.6 0 000-1.2zM12 11.4a.6.6 0 100 1.2.6.6 0 000-1.2zM19 11.4a.6.6 0 100 1.2.6.6 0 000-1.2z',
  left: 'M4 5h16v14H4zM9 5v14', max: 'M14 4h6v6M10 20H4v-6M20 4l-7 7M4 20l7-7', min: 'M20 10h-6V4M4 14h6v6M14 10l7-7M10 14l-7 7', close: 'M6 6l12 12M18 6L6 18',
  plus: 'M12 5v14M5 12h14', chev: 'M9 6l6 6-6 6', chevd: 'M6 9l6 6 6-6', computer: 'M4 5h16v11H4zM9 20h6M12 16v4', folder: 'M4 6h6l2 2h8v10H4z', branch: 'M7 4v12M7 16a2 2 0 100 4 2 2 0 000-4zM17 4a2 2 0 100 4 2 2 0 000-4zM17 8c0 5-10 3-10 8',
  search: 'M11 4a7 7 0 100 14 7 7 0 000-14zM20 20l-4-4', external: 'M14 4h6v6M20 4l-9 9M18 14v6H4V6h6', reload: 'M20 5v5h-5M4 19v-5h5M5.6 9A8 8 0 0119 10M18.4 15A8 8 0 015 14', mic: 'M12 3a3 3 0 00-3 3v6a3 3 0 006 0V6a3 3 0 00-3-3zM6 11a6 6 0 0012 0M12 17v4', collapse: 'M6 9l6-5 6 5M6 15l6 5 6-5', list: 'M4 6h16M4 12h16M4 18h16',
  tree: 'M4 5h6M7 5v14M7 12h6M7 19h6M13 12h7M13 19h7', pop: 'M4 6h16v12H4zM13 10h5v5h-5z',
};
const wbIco = (n) => svgIcon(WB_ICON[n] || '');
const WB = { narrow: [], wide: [], wN: 380, wW: 600, h: {}, max: null, nodes: {}, el: null, cols: null, built: false, ctx: null, ctxT: 0, ctxSid: '', conn: null, connT: 0, lim: null, limT: 0 };
const WB_DEF = {
  terminal: { title: 'Terminal', kind: 'narrow', icon: 'terminal', mount: (P) => wbTerminal(P) },
  files: { title: 'Files', kind: 'narrow', icon: 'files', mount: (P) => wbFiles(P) },
  changes: { title: 'Changes', kind: 'wide', icon: 'changes', mount: (P) => wbChanges(P) },
  browser: { title: 'Browser', kind: 'wide', icon: 'browser', mount: (P) => wbBrowser(P) },
  tasks: { title: 'Tasks', kind: 'narrow', icon: 'list', mount: (P) => wbTasks(P) },
  plan: { title: 'Plan and todos', kind: 'narrow', icon: 'list', mount: (P) => wbPlan(P) },
  memory: { title: 'Memory', kind: 'narrow', icon: 'list', mount: (P) => wbMemory(P) },
  hooks: { title: 'Hooks', kind: 'narrow', icon: 'list', mount: (P) => wbHooks(P) },
};
function wbKey() { return 'axon-wb:v1:' + ((state.ws || {}).workspace || ''); }
function wbSave() { try { lsSet(wbKey(), JSON.stringify({ narrow: WB.narrow, wide: WB.wide, wN: WB.wN, wW: WB.wW, h: WB.h })); } catch (e) { /* storage blocked */ } }
function wbLoad() {
  let p = {}; try { p = JSON.parse(lsGet(wbKey()) || '{}'); } catch (e) { p = {}; }
  const ok = (a) => (Array.isArray(a) ? a.filter(id => WB_DEF[id]) : []);
  if (typeof p.wN === 'number') WB.wN = Math.max(240, Math.min(720, p.wN)); if (typeof p.wW === 'number') WB.wW = Math.max(320, Math.min(1100, p.wW));
  if (p.h && typeof p.h === 'object') for (const k of Object.keys(p.h)) if (WB_DEF[k] && typeof p.h[k] === 'number') WB.h[k] = Math.max(0.2, Math.min(6, p.h[k]));
  if (innerWidth > 900) { WB.narrow = ok(p.narrow); WB.wide = ok(p.wide); }   // first run: the chat stands alone with Progress; Files is one click or Ctrl+\\ away
}
function wbOpenIds() { return [...WB.narrow, ...WB.wide]; }
function wbWidth() { const L = rightLayout(); return L.wn + L.ww; }
function wbRefreshFiles() { const n = WB.nodes.files; if (n && n.P && n.P.refresh) n.P.refresh(); }
function wbIsOpen(id) { return WB.narrow.includes(id) || WB.wide.includes(id); }
function wbOpen(id) {
  const d = WB_DEF[id]; if (!d) return; if (wbIsOpen(id)) { wbRender(); return; }
  if (innerWidth <= 900) wbCloseAll();                 // one at a time: a small screen has no room for two
  const col = d.kind === 'wide' ? WB.wide : WB.narrow; col.push(id); wbRender(); wbSave(); if (innerWidth <= 900) document.body.classList.add('drawer-wb');
  wbKeepChatRoom(id);
}
// The chat is the point of the page. Opening a panel folds Progress, then the oldest other panel,
// until the chat has room again; each stays one click away on its button.
const WB_CHAT_MIN = 560;
function wbKeepChatRoom(keep) {
  if (innerWidth <= 900 || WB.max) return;
  const center = document.getElementById('center'); if (!center || !center.offsetParent) return;
  for (let i = 0; i < 8 && center.getBoundingClientRect().width < WB_CHAT_MIN; i++) {
    if (UI.rightOpen) { togglePanel('right', false); continue; }
    const other = wbOpenIds().find(x => x !== keep); if (!other) return;
    wbClose(other);
  }
}
function wbClose(id) {
  const at = location.hash.startsWith('#/chat/') && new RegExp('/' + id + '(/\\d+)?$').exec(location.hash);
  if (at) history.replaceState(null, '', location.hash.slice(0, at.index));   // the address names what is on screen
  WB.narrow = WB.narrow.filter(x => x !== id); WB.wide = WB.wide.filter(x => x !== id); if (WB.max === id) WB.max = null;
  if (typeof AX === 'object' && AX.panel === id) { AX.panel = ''; axSideMark(); }      // the tabs go back to Chat
  const n = WB.nodes[id]; if (n && n.P && n.P.onClose) { try { n.P.onClose(); } catch (e) { /* gone */ } }
  wbRender(); wbSave(); if (!wbOpenIds().length) document.body.classList.remove('drawer-wb');
}
function wbToggle(id) { if (wbIsOpen(id)) wbClose(id); else wbOpen(id); }
function wbCloseAll() { for (const id of wbOpenIds()) wbClose(id); }
function wbMax(id) { WB.max = WB.max === id ? null : id; wbRender(); }
function wbNode(id) {
  if (WB.nodes[id]) return WB.nodes[id];
  const d = WB_DEF[id];
  const P = { id, def: d, body: h('div', { class: 'wp-body' }), titleEl: h('div', { class: 'wp-title' }, d.title), tools: h('div', { class: 'wp-tools' }), onClose: null };
  P.setHead = (title, tools) => { P.titleEl.replaceChildren(...(title == null ? [d.title] : [].concat(title))); P.tools.replaceChildren(...(tools || [])); };
  const maxBtn = h('button', { class: 'wpb', type: 'button', title: 'Expand this panel', 'aria-label': 'Expand ' + d.title, onclick: () => wbMax(id) }, wbIco('max'));
  const closeBtn = h('button', { class: 'wpb', type: 'button', title: 'Close', 'aria-label': 'Close ' + d.title, onclick: () => wbClose(id) }, wbIco('close'));
  P.maxBtn = maxBtn;
  const head = h('div', { class: 'wp-head' }, P.titleEl, h('span', { style: 'flex:1' }), P.tools, maxBtn, closeBtn);
  P.el = h('section', { class: 'wp wp-' + id, 'data-panel': id, 'aria-label': d.title }, head, P.body);
  WB.nodes[id] = { P, el: P.el, mounted: false };
  return WB.nodes[id];
}
function wbRender() {
  const root = WB.el; if (!root) return;
  const ids = wbOpenIds();
  root.classList.toggle('has', ids.length > 0); root.classList.toggle('has-narrow', WB.narrow.length > 0); root.classList.toggle('has-wide', WB.wide.length > 0);
  const body = document.getElementById('ide-body'); if (body) body.classList.toggle('wbmax', !!(WB.max && ids.includes(WB.max)));
  for (const [kind, colEl, list] of [['narrow', WB.cols.narrow, WB.narrow], ['wide', WB.cols.wide, WB.wide]]) {
    const kids = [];
    list.forEach((id, i) => {
      const n = wbNode(id); const P = n.P;
      n.el.style.flex = (WB.h[id] || 1) + ' 1 0'; n.el.classList.toggle('max', WB.max === id); n.el.hidden = !!(WB.max && WB.max !== id);
      P.maxBtn.replaceChildren(wbIco(WB.max === id ? 'min' : 'max')); P.maxBtn.title = WB.max === id ? 'Restore the size' : 'Expand this panel'; P.maxBtn.setAttribute('aria-label', (WB.max === id ? 'Restore ' : 'Expand ') + P.def.title);
      if (i > 0) kids.push(wbDivider(list[i - 1], id));
      kids.push(n.el);
      if (!n.mounted) { n.mounted = true; try { const r = d_mount(id, P); if (r && r.then) r.catch(e => P.body.append(errorBox(e.message))); } catch (e) { P.body.append(errorBox(e.message)); } }
      else if (P.onShow) { try { P.onShow(); } catch (e) { /* ignore */ } }
    });
    colEl.replaceChildren(...kids); colEl.hidden = !list.length || !!(WB.max && !list.includes(WB.max));
  }
  WB.cols.rz.hidden = !(WB.narrow.length && WB.wide.length) || !!WB.max;
  applySizes(); wbSync();
}
function d_mount(id, P) { return WB_DEF[id].mount(P); }
function wbDivider(a, b) {
  const d = h('div', { class: 'rz-h', role: 'separator', 'aria-orientation': 'horizontal', title: 'Drag to resize the panels' });
  d.addEventListener('pointerdown', (e) => {
    e.preventDefault(); d.setPointerCapture(e.pointerId); document.body.classList.add('resizing');
    const A = WB.nodes[a].el, B = WB.nodes[b].el; const ha = A.getBoundingClientRect().height, hb = B.getBoundingClientRect().height, y0 = e.clientY;
    const move = (ev) => { const dy = Math.max(-ha + 90, Math.min(hb - 90, ev.clientY - y0)); const tot = (WB.h[a] || 1) + (WB.h[b] || 1), sum = ha + hb; WB.h[a] = tot * (ha + dy) / sum; WB.h[b] = tot * (hb - dy) / sum; A.style.flex = WB.h[a] + ' 1 0'; B.style.flex = WB.h[b] + ' 1 0'; };
    const up = () => { d.removeEventListener('pointermove', move); d.removeEventListener('pointerup', up); document.body.classList.remove('resizing'); wbSave(); };
    d.addEventListener('pointermove', move); d.addEventListener('pointerup', up);
  });
  d.addEventListener('dblclick', () => { WB.h[a] = 1; WB.h[b] = 1; wbRender(); wbSave(); });
  return d;
}
function wbBuild() {
  if (WB.built) return WB.el; WB.built = true; wbLoad();
  const narrow = h('div', { class: 'wcol wcol-narrow' }), wide = h('div', { class: 'wcol wcol-wide' });
  const rz = h('div', { class: 'rz rz-w', role: 'separator', 'aria-orientation': 'vertical', title: 'Drag to resize' });
  WB.cols = { narrow, wide, rz };
  WB.el = h('div', { class: 'wpanel', id: 'wpanel' }, narrow, rz, wide);
  rz.addEventListener('pointerdown', (e) => {
    e.preventDefault(); rz.setPointerCapture(e.pointerId); document.body.classList.add('resizing'); const x0 = e.clientX, base = WB.wN;
    const move = (ev) => { WB.wN = Math.max(240, Math.min(720, base + (ev.clientX - x0))); applySizes(); };
    const up = () => { rz.removeEventListener('pointermove', move); rz.removeEventListener('pointerup', up); document.body.classList.remove('resizing'); wbSave(); };
    rz.addEventListener('pointermove', move); rz.addEventListener('pointerup', up);
  });
  return WB.el;
}
function wbSync() {
  document.querySelectorAll('[data-wb]').forEach(b => b.setAttribute('aria-pressed', String(wbIsOpen(b.dataset.wb))));
  document.querySelectorAll('[data-toggle="right"]').forEach(b => b.setAttribute('aria-pressed', String(!!UI.rightOpen)));
}
// ----- menus -----
function wbMenu(anchor, items, opts) {
  document.querySelectorAll('.wbmenu').forEach(m => m.remove());
  const o = opts || {};
  const menu = h('div', { class: 'wbmenu' + (o.cls ? ' ' + o.cls : ''), role: 'menu' });
  const close = () => { menu.remove(); document.removeEventListener('mousedown', away, true); document.removeEventListener('keydown', key, true); };
  const away = (e) => { if (!menu.contains(e.target) && !anchor.contains(e.target)) close(); };
  const key = (e) => { if (e.key === 'Escape') { e.preventDefault(); close(); anchor.focus && anchor.focus(); } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); const bs = [...menu.querySelectorAll('button:not([disabled])')]; const i = bs.indexOf(document.activeElement); if (bs.length) bs[(i + (e.key === 'ArrowDown' ? 1 : -1) + bs.length) % bs.length].focus(); } };
  for (const it of items) {
    if (!it || (it.need && !phoneMay(it.need))) continue;
    if (it === '-') { menu.append(h('hr')); continue; }
    if (it.head) { menu.append(h('div', { class: 'mh' }, it.head)); continue; }
    if (it.node) { menu.append(it.node); continue; }
    menu.append(h('button', { type: 'button', role: 'menuitem', class: (it.cls || '') + (it.on ? ' on' : ''), disabled: !!it.disabled, title: it.title || '', onclick: () => { if (!it.keep) close(); if (it.run) it.run(); } },
      h('span', { class: 'mt' }, it.label), it.hint ? h('span', { class: 'mhint' }, it.hint) : null));
  }
  document.body.append(menu);
  const r = anchor.getBoundingClientRect();
  const left = o.alignRight ? Math.max(8, r.right - menu.offsetWidth) : Math.min(r.left, innerWidth - menu.offsetWidth - 8);
  let top = r.bottom + 4; if (o.up || top + menu.offsetHeight > innerHeight - 8) top = Math.max(8, r.top - menu.offsetHeight - 4);
  menu.style.left = Math.max(8, left) + 'px'; menu.style.top = top + 'px';
  setTimeout(() => { document.addEventListener('mousedown', away, true); document.addEventListener('keydown', key, true); }, 0);
  const f = menu.querySelector('button:not([disabled])'); if (f && o.focus !== false) f.focus();
  return { close, el: menu };
}
function wbConfirm(title, text, okLabel, danger) {
  return new Promise((resolve) => {
    const scrim = h('div', { class: 'scrim', role: 'dialog', 'aria-modal': 'true', 'aria-label': title });
    const done = (v) => { scrim.remove(); resolve(v); };
    scrim.addEventListener('click', (e) => { if (e.target === scrim) done(false); });
    scrim.addEventListener('keydown', (e) => { if (e.key === 'Escape') done(false); });
    scrim.append(h('div', { class: 'modal wbconfirm' }, h('h3', null, title), ...[].concat(text).map(t => (typeof t === 'string' ? h('p', { class: 'muted' }, t) : t)),
      h('div', { class: 'acts' }, h('button', { class: 'btn ' + (danger ? 'danger' : 'primary'), onclick: () => done(true) }, okLabel || 'Confirm'), h('button', { class: 'btn', onclick: () => done(false) }, 'Cancel'))));
    document.body.append(scrim); const inp = scrim.querySelector('input[type=text]'); const b = scrim.querySelector('.btn:last-child');
    if (inp) { inp.focus(); inp.select(); inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); done(true); } }); } else if (b) b.focus();
  });
}
// ----- toolbar (top right) -----
function wbToolbar() {
  const more = h('button', { class: 'tbi', type: 'button', title: 'More', 'aria-label': 'More', 'aria-haspopup': 'menu', onclick: (e) => wbMoreMenu(e.currentTarget) }, wbIco('more'));
  return h('div', { class: 'tools tbicons' }, axViews(), more);
}
// /chrome does all that a program may do and opens Chrome's page and the folder; the steps left for the person stay here.
async function chromeModal() {
  const body = h('div', { 'aria-live': 'polite' }, h('p', { class: 'muted' }, 'Axon can work in your Chrome tabs: read a page, click, fill in forms. Chrome\'s extensions page and a window with one folder will open.'));
  mgModal('Axon in Chrome', body, [{ label: 'Close', fn: (close) => close() }, { label: 'Set it up', cls: 'primary', fn: async (close, acts) => {
    acts.lastChild.disabled = true; body.append(h('p', { role: 'status' }, 'Getting Axon ready...'));
    try { const r = await api('/api/commands/run', { session: '', line: '/chrome' }); body.replaceChildren(h('p', { style: 'white-space:pre-line' }, h('div', { html: r.html || '' }).textContent.trim() || r.message)); acts.lastChild.remove(); }
    catch (e) { body.lastChild.textContent = e.message; acts.lastChild.disabled = false; }
  } }]);
}
async function wbMoreMenu(anchor) {
  const C = UI.chat; const st = (C && C.st) || {};
  const items = [{ label: 'Progress', run: () => togglePanel('right') }, { label: 'Browser (preview a local dev server)', need: 'control', run: () => wbToggle('browser') }, { label: 'Terminal', need: 'control', run: () => wbToggle('terminal') }, '-', { label: 'Search commands and pages', hint: IS_MAC_WB() ? '⌘K' : 'Ctrl+K', run: () => openPalette() },
    IS_LOOPBACK_WB() ? { label: 'Open on your phone (QR code)', run: () => phoneModal() } : null,
    IS_LOOPBACK_WB() ? { label: 'Set up Axon in Chrome', run: () => chromeModal() } : null,
    { label: 'Theme: switch light or dark', run: () => toggleTheme() }, { label: 'Keyboard shortcuts', hint: '?', run: () => helpModal() }, { label: 'Welcome and setup guide', run: () => welcomeOpen(true) }];
  const panels = [];
  const live = (st.background || []).filter(b => b.status === 'running').length;
  panels.push({ label: 'Tasks', hint: live ? live + ' running' : 'scheduled and background', run: () => wbOpen('tasks') });
  if ((st.todos || []).length) panels.push({ label: 'Plan and todos', hint: String(st.todos.length), run: () => wbOpen('plan') });
  const mem = WB.ctx && WB.ctx.lists && WB.ctx.lists.memory_files || [];
  if (mem.length) panels.push({ label: 'Memory', hint: String(mem.length), run: () => wbOpen('memory') });
  let nh = 0, np = 0; try { const hd = await api('/api/workbench/hooks?session=' + encodeURIComponent((C && C.sid) || '')); nh = (hd.hooks || []).length; np = (hd.problems || []).length; } catch (e) { /* none */ }
  if (nh || np) panels.push({ label: 'Hooks', hint: np ? (nh ? nh + ' · ' : '') + 'needs attention' : String(nh), run: () => wbOpen('hooks') });
  wbMenu(anchor, [...items, panels.length ? '-' : null, panels.length ? { head: 'Panels' } : null, ...panels], { alignRight: true });
}
function IS_LOOPBACK_WB() { return !onPhone(); }
function IS_MAC_WB() { return /Mac|iPhone|iPad/i.test(navigator.platform || ''); }
// ----- the chat title and its menu -----
function wbTitleSync() {
  const b = document.getElementById('chat-title'); if (!b) return;
  const t = UI.active; const C = UI.chat;
  const isChat = !!(t && t.route === 'chat' && C);
  if (isChat && C.tab === t && C.meta && C.meta.title && t.title !== C.meta.title.slice(0, 26)) { t.title = C.meta.title.slice(0, 26); drawTabs(); }   // the tab carries the chat's name
  b.hidden = !isChat; b.disabled = !isChat; b.title = 'Chat options: rename, fork, export, find, bookmarks, delete'; b.setAttribute('aria-label', 'Chat options');
  const name = isChat ? ((C.meta && C.meta.title) || C.liveName || 'New chat') : '';
  b.replaceChildren(h('span', { class: 'ct-t' }, name), wbIco('chevd'));
}
function wbTitleMenu(anchor) {
  const C = UI.chat; if (!C) return; const sid = C.sid;
  const trace = [['compact', 'Compact'], ['normal', 'Normal'], ['detailed', 'Detailed'], ['debug', 'Debug (raw events)']];
  wbMenu(anchor, [
    { label: 'New chat', run: () => newChat(C) },
    '-', { label: 'Rename…', disabled: !sid, run: () => wbRename(C) },
    { label: 'Fork into a new chat', disabled: !sid, run: async () => { try { toast('Forking this chat…'); const st = await api('/api/chat/fork', { session: sid }); location.hash = '#/chat/' + encodeURIComponent(st.session); } catch (e) { toast(e.message); } } },
    { label: 'Export or share…', disabled: !(C.meta && C.meta.share !== false && sid), title: 'Markdown, web page, PDF or JSON, with secrets removed. A file on this computer; nothing is uploaded.', run: () => shareModal({ kind: 'session', id: sid }) },
    { label: 'Find in chat', hint: IS_MAC_WB() ? '⌘F' : 'Ctrl+F', run: () => cxFind(C) },
    { label: 'Bookmarks…', disabled: !sid, run: () => cxBookmarksMenu(C, anchor) },
    { label: 'Compare models…', need: 'control', disabled: !sid, title: 'Ask two to four models the same question side by side. Read-only: nothing in your project changes.', run: () => cfCompareOpen(C) },
    '-', { head: 'Trace detail' }, ...trace.map(([v, l]) => ({ label: l, on: state.trace === v, keep: true, run: () => { state.trace = v; lsSet('axon-trace2', v); document.querySelectorAll('.feed').forEach(f => { f.className = 'feed t-' + v; }); drawStatus(); document.querySelectorAll('.wbmenu .on').forEach(x => x.classList.remove('on')); } })),
    '-', { label: 'Notification settings…', need: 'control', title: 'Choose when Axon tells you a turn finished or needs you', run: () => { location.hash = '#/settings/notifications'; } },
    '-', { label: 'Delete this chat', need: 'control', cls: 'danger', disabled: !sid, run: () => wbDelete(C) }]);
}
async function wbRename(C) {
  const cur = (C.meta && C.meta.title) || '';
  const input = h('input', { type: 'text', class: 'search', value: cur, maxlength: 64, 'aria-label': 'Chat name' });
  const ok = await wbConfirm('Rename this chat', [input], 'Rename', false);
  if (!ok || !input.value.trim()) return;
  try { const r = await api('/api/workbench/session_rename', { session: C.sid, title: input.value }); C.meta = Object.assign(C.meta || {}, { title: r.title }); if (C.tab) setTabTitle(C.tab, r.title.slice(0, 26)); wbTitleSync(); axReload(); } catch (e) { toast(e.message); }
}
function wbDelete(C) {
  return mgDelete([C.sid], { after: (d, back) => { if (back || d.deleted.length) { location.hash = back ? '#/chat/' + encodeURIComponent(C.sid) : '#/chat'; route(); } axReload(); } });
}
// ----- folder, branch, worktrees -----
async function wbSwitchFolder(path) {
  try { const r = await api('/api/ws/set', { path }); state.ws = await api('/api/ws'); toast('Now working in ' + r.name); for (const t of [...UI.tabs]) closeTab(t); if (typeof TREE !== 'undefined') { TREE.cache = {}; TREE.open = new Set(); } drawChip(); drawLeftTabs(); if (typeof shellFolderChanged === 'function') shellFolderChanged(); WB.ctx = null; WB.nodes = {}; location.hash = '#/chat'; route(); }
  catch (e) { toast(e.message); }
}
async function wbBranchMenu(anchor) {
  let b, w; try { [b, w] = await Promise.all([api('/api/workbench/branches'), api('/api/workbench/worktrees')]); } catch (e) { toast(e.message); return; }
  if (!b.repo) { toast('This folder is not a git repository.'); return; }
  const dirty = (state.ws && state.ws.git && state.ws.git.changed) || Object.keys(GIT_CACHE.files || {}).length;   // the same count as the header and the Changes panel
  const items = [{ head: 'Branches' }, ...b.branches.slice(0, 40).map(x => ({ label: x.name, hint: x.current ? 'current' : x.when, on: x.current, disabled: x.current,
    run: async () => { if (dirty && !(await wbConfirm('Switch to ' + x.name + '?', dirty + ' uncommitted change' + (dirty > 1 ? 's' : '') + ' stay in your working tree. git refuses the switch if they would be overwritten.', 'Switch'))) return;
      try { await api('/api/workbench/checkout', { branch: x.name }); toast('Now on ' + x.name); state.ws = await api('/api/ws'); drawChip(); GIT_CACHE.t = 0; renderRight(); wbRefreshChanges(true); } catch (e) { toast(e.message); } } }))];
  const others = (w.worktrees || []);
  if (others.length > 1) {
    items.push('-', { head: 'Worktrees' });
    for (const t of others) items.push({ label: (t.branch || 'worktree') + (t.main ? ' (main)' : ''), hint: t.current ? 'open' : (t.changes ? t.changes + ' changes' : 'clean'), title: t.path, disabled: t.current || t.missing, keep: false,
      run: () => { wbMenu(anchor, [{ head: t.path.replace(/^\/Users\/[^/]+/, '~') }, { label: 'Switch to this worktree', run: () => wbSwitchFolder(t.path) },
        t.main ? null : { label: t.changes ? 'Remove (has ' + t.changes + ' uncommitted change' + (t.changes > 1 ? 's' : '') + ': not allowed)' : 'Remove…', cls: 'danger', disabled: !!t.changes, run: async () => { if (await wbConfirm('Remove this worktree?', t.path + ' will be deleted from disk. Its branch is kept.', 'Remove', true)) { try { await api('/api/workbench/worktree_remove', { path: t.path }); toast('Worktree removed'); } catch (e) { toast(e.message); } } } }]); } });
  }
  items.push('-', { label: 'New worktree…', run: async () => { const input = h('input', { type: 'text', class: 'search', placeholder: 'name, for example fix-login', maxlength: 60, 'aria-label': 'Worktree name' });
    if (!(await wbConfirm('New worktree', ['A separate checkout on its own branch (axon/NAME), so a second task cannot disturb this one.', input], 'Create'))) return;
    try { const r = await api('/api/workbench/worktree_create', { name: input.value }); toast('Created ' + r.branch); if (await wbConfirm('Open it now?', r.path, 'Switch')) wbSwitchFolder(r.path); } catch (e) { toast(e.message); } } });
  wbMenu(anchor, items);
}
