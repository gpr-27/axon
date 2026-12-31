// Axon in Chrome: the side panel. One instance per tab: chat, live trace and the questions of the service worker.
'use strict';
const $ = (id) => document.getElementById(id);
const DEFAULT_URL = 'http://127.0.0.1:8799';
// One Axon per tab: Chrome opens this page as sidepanel.html?tab=<id> for that tab only. Everything below (the page
// it reads, the clicks it makes, the chat it shows) belongs to that tab, whichever tab you are looking at. The tabs that
// the chat opens join it: there the same panel is opened a second time, and the pages show one conversation (`peer`).
const boundTabId = (() => { const n = Number(new URLSearchParams(location.search).get('tab')); return Number.isInteger(n) && n > 0 ? n : null; })();
const panelId = boundTabId ? 'tab' + boundTabId : 'p' + Math.random().toString(36).slice(2, 8);
const pageId = Math.random().toString(36).slice(2) + Date.now().toString(36);   // this page of the panel: a reload is a new one
let cfg = { url: DEFAULT_URL, token: '' };
let chatAbort = null;
let newNext = false;
let connected = false;
let paused = false;
let approvalMode = 'auto';
let showShots = true;
let observeMode = 'light';   // what Axon sends to the model about the page without being asked: off | light | full

// ---------- storage / settings ----------
function setConn(on, label) {
  const was = connected;
  connected = on;
  $('dot').classList.toggle('on', on);
  $('dot').setAttribute('aria-label', on ? 'connected' : 'disconnected');
  $('connLabel').textContent = label || (on ? 'connected' : 'disconnected');
  if (on) stopped = false;
  $('reconnect').hidden = !stopped;
  if (on && !was) { loadModels().catch(() => {}); restoreLast().catch(() => {}); checkVersions().catch(() => {}); }
}
let stopped = false;          // `axon browser stop` was run: stay stopped until the person asks
let askedReconnect = true;    // opening the panel (the toolbar icon) is asking
function base() { return (cfg.url || DEFAULT_URL).replace(/\/+$/, ''); }
let trusted = false;          // the program on Axon's port has proved that it is the Axon this panel is paired with
function api(path, opts = {}) {
  if (!trusted) return Promise.reject(new Error('Axon is not connected'));
  return fetch(base() + path, {
    ...opts,
    headers: { 'Authorization': 'Bearer ' + cfg.token, 'Content-Type': 'application/json', ...(opts.headers || {}) },
  });
}
function maskToken(t) { return t ? '•'.repeat(Math.min(t.length, 12)) : ''; }

function setApproval(mode, persist) {
  approvalMode = mode === 'manual' ? 'manual' : 'auto';
  $('approval').value = approvalMode;
  const b = $('approvalBtn');
  b.setAttribute('aria-pressed', String(approvalMode === 'auto'));
  b.title = approvalMode === 'auto' ? 'Auto-approve: Axon only asks for risky actions (click to switch to manual)' : 'Manual approve: Axon asks before every action (click to switch to auto)';
  if (persist) store.set({ approvalMode }).catch(() => {});
}
async function loadCfg() {
  const v = await store.get(['serverUrl', 'token', 'approvalMode', 'chatModel', 'chatEffort', 'chatProvider', 'chatModels', 'showShots', 'observeMode', 'newSites', 'foldSteps', 'notifyDone']);
  foldSteps = v.foldSteps === true;
  $('notifyDone').checked = v.notifyDone !== false;
  $('newSites').value = v.newSites === 'full' ? 'full' : 'ask';
  showShots = v.showShots !== false;
  observeMode = ['off', 'light', 'full'].includes(v.observeMode) ? v.observeMode : 'light';
  if (typeof syncShotsBox === 'function') syncShotsBox();
  cfg.url = v.serverUrl || DEFAULT_URL;
  cfg.token = v.token || '';
  modelSel.model = v.chatModel || '';
  modelSel.provider = v.chatProvider || '';
  modelSel.perProvider = (v.chatModels && typeof v.chatModels === 'object') ? v.chatModels : {};
  modelSel.effort = v.chatEffort || '';
  $('url').value = cfg.url;
  $('token').value = '';
  setApproval(v.approvalMode, false);
  $('token').placeholder = cfg.token ? maskToken(cfg.token) + ' (saved; type to replace)' : 'paste token';
}
async function testConn() {
  const msg = $('settingsMsg');
  msg.textContent = 'testing...';
  try {
    const p = await axonPing(base(), cfg.token);
    trusted = !!p.ours;
    if (!p.up) throw new Error('Axon is not running');
    if (!p.ours) throw new Error('this token does not belong to the Axon that is running');
    const r = await api('/browser/health');
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const j = await r.json();
    msg.textContent = j && j.ok ? 'ok, server ' + (j.version || '?') : 'unexpected response';
    return !!(j && j.ok);
  } catch (e) {
    msg.textContent = 'failed: ' + (e && e.message ? e.message : e);
    return false;
  }
}
function toggleSettings(force) {
  const s = $('settings');
  s.hidden = force == null ? !s.hidden : !force;
  $('menuBtn').setAttribute('aria-expanded', 'false');
}
$('save').addEventListener('click', async () => {
  const url = $('url').value.trim() || DEFAULT_URL;
  const tok = $('token').value.trim();
  const o = { serverUrl: url, approvalMode: $('approval').value === 'manual' ? 'manual' : 'auto' };
  if (tok) o.token = tok;
  await store.set(o);
  await loadCfg();
  codeSkipped = false;
  askedReconnect = true;
  $('settingsMsg').textContent = 'saved';
  toggleSettings(false);
  startPolling();
});
$('reconnect').addEventListener('click', () => { askedReconnect = true; stopped = false; hinted = false; startPolling(); });
$('settingsClose').addEventListener('click', () => toggleSettings(false));
$('approval').addEventListener('change', () => setApproval($('approval').value, true));
$('approvalBtn').addEventListener('click', () => setApproval(approvalMode === 'auto' ? 'manual' : 'auto', true));
$('test').addEventListener('click', async () => {
  const tok = $('token').value.trim();
  if (tok) cfg.token = tok;
  cfg.url = $('url').value.trim() || DEFAULT_URL;
  const ok = await testConn();
  setConn(ok);
});

// ---------- popups / menus ----------
const POPS = ['menu', 'plusMenu', 'modelPop'];
function closePops(except) { for (const id of POPS) if (id !== except) $(id).hidden = true; $('menuBtn').setAttribute('aria-expanded', 'false'); }
function togglePop(id, btnId) { const h = !$(id).hidden; closePops(id); $(id).hidden = h; if (btnId === 'menuBtn') $('menuBtn').setAttribute('aria-expanded', String(!h)); }
$('menuBtn').addEventListener('click', (e) => { e.stopPropagation(); togglePop('menu', 'menuBtn'); });
$('plusBtn').addEventListener('click', (e) => { e.stopPropagation(); togglePop('plusMenu'); });
$('modelBtn').addEventListener('click', (e) => { e.stopPropagation(); togglePop('modelPop'); });
document.addEventListener('click', (e) => { if (!e.target.closest || !e.target.closest('.pop')) closePops(); });
$('mSettings').addEventListener('click', () => { closePops(); toggleSettings(true); $('url').focus(); });
$('mSites').addEventListener('click', () => { closePops(); if (!$('level').disabled) $('level').focus(); else addStep('Open a web page first to set Axon permission for it.'); });
$('mStopAll').addEventListener('click', () => { closePops(); stopEverywhere(); });
$('mActivity').addEventListener('click', () => { closePops(); $('activity').open = true; $('activity').scrollIntoView({ block: 'nearest' }); });
$('mExport').addEventListener('click', () => { closePops(); exportLog().catch(() => {}); });

// ---------- rendering ----------
// What a provider says when it fails, in words that tell what to do. The original stays below it.
const ERRORS = [
  [/\b401\b|invalid.{0,12}(api.?)?key|incorrect api key|unauthori[sz]ed|authentication/i, 'The provider did not accept the API key. Check it with /keys in Axon, or choose another model below.'],
  [/\b402\b|insufficient.{0,20}(credit|balance|quota|funds)|out of credit|billing/i, 'The account of this provider has no credit left. Add some, or choose another model below.'],
  [/\b429\b|rate.?limit|too many requests|quota/i, 'The provider gets too many requests right now. Wait a moment, then try again, or choose another model below.'],
  [/context.{0,20}(length|window)|too long|too many tokens/i, 'This chat has become too long for the model. Start a new chat.'],
  [/\b(500|502|503|504|529)\b|overloaded|unavailable|internal server error/i, 'The provider has a problem right now. Try again in a moment, or choose another model below.'],
  [/connection|connect|network|timed? ?out|resolve|getaddrinfo|unreachable|offline/i, 'Axon could not reach the provider. Check your internet connection, then try again.'],
];
function plainError(raw) {
  const said = str(raw).replace(/\s*Your message was not answered[\s\S]*$/, '').trim();
  const known = ERRORS.find(([re]) => re.test(said));
  return known ? { text: known[1], said } : { text: said || 'Axon could not finish this.', said: '' };
}
const msgs = $('messages');
// Follows what is new, unless the person has scrolled up to read. `always`: their own message, or a question for them.
let follows = true, atTop = 0;
function scrollDown(always) {
  if (always) follows = true;
  if (follows) { msgs.scrollTo({ top: msgs.scrollHeight, behavior: 'instant' }); atTop = msgs.scrollTop; }
  $('toEnd').hidden = follows;
}
msgs.addEventListener('scroll', () => {
  const end = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 40;
  if (end) follows = true; else if (msgs.scrollTop < atTop - 4) follows = false;
  atTop = msgs.scrollTop;
  $('toEnd').hidden = follows || end;
}, { passive: true });
$('toEnd').addEventListener('click', () => scrollDown(true));
function updateEmpty() { $('empty').hidden = msgs.childElementCount > 0 || !$('historyView').hidden; }
new MutationObserver(updateEmpty).observe(msgs, { childList: true });
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function renderMd(target, text) {
  if (window.AxonMd && typeof window.AxonMd.render === 'function') {
    target.classList.add('md');
    try { window.AxonMd.render(target, String(text)); return; } catch (e) { /* fall back to the plain renderer */ }
  }
  target.textContent = '';
  const parts = String(text).split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/);
  for (const p of parts) {
    if (p.length > 2 && p.startsWith('`') && p.endsWith('`')) target.appendChild(el('code', null, p.slice(1, -1)));
    else if (p.length > 4 && p.startsWith('**') && p.endsWith('**')) target.appendChild(el('strong', null, p.slice(2, -2)));
    else target.appendChild(document.createTextNode(p));
  }
}
function addStep(text, full) {
  const s = el('div', 'step', text.length > 300 ? text.slice(0, 300) + '...' : text);
  if (full && full !== text) s.title = full.slice(0, 2000);
  msgs.appendChild(s);
  scrollDown();
  return s;
}
function addWarnChip(snippets) {
  const box = el('div', 'step');
  box.appendChild(el('span', 'chip warn', 'possible prompt injection on page'));
  box.appendChild(document.createTextNode(' ' + snippets.slice(0, 5).join(' | ').slice(0, 300) + ' (treated as data)'));
  msgs.appendChild(box);
  scrollDown();
}
// ---------- chat history (local) ----------
let chats = [];
let curChat = null;
const MAX_CHATS = 50, MAX_MSGS = 200;
function recMsg(kind, text) {
  if (!curChat) return null;
  const m = { k: kind, text: String(text).slice(0, 4000) };
  curChat.msgs.push(m);
  if (curChat.msgs.length > MAX_MSGS) curChat.msgs = curChat.msgs.slice(-MAX_MSGS);
  return m;
}
async function saveChats() {
  if (curChat && curChat.msgs.length) {
    const i = chats.findIndex((c) => c.id === curChat.id);
    curChat.ts = Date.now();
    if (i >= 0) chats.splice(i, 1);
    chats.unshift(curChat);
  }
  chats = chats.slice(0, MAX_CHATS);
  await store.set({ chats });
}
function renderMsg(m) {
  if (m.k === 'user') msgs.appendChild(el('div', 'msg user', m.text));
  else if (m.k === 'assistant') { const b = el('div', 'msg assistant'); renderMd(b, m.text); msgs.appendChild(b); }
  else if (m.k === 'err') msgs.appendChild(el('div', 'step err', m.text));
  else addStep(m.text);
}
// ---------- full-fidelity chat store ----------
// Every chat is kept in this browser (IndexedDB) as the same events the live view was built from, plus the
// pictures, so reopening shows the real thing: every step, tool card, screenshot and the answer. It does not
// depend on the terminal side being up to date or connected. (The terminal also keeps its own copy on disk.)
const idb = {
  db: null,
  open() {
    return new Promise((res, rej) => {
      if (this.db) return res(this.db);
      const r = indexedDB.open('axon-panel', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('chats');
      r.onsuccess = () => { this.db = r.result; res(this.db); };
      r.onerror = () => rej(r.error);
    });
  },
  async tx(mode, fn) {
    const db = await this.open();
    return new Promise((res, rej) => {
      const t = db.transaction('chats', mode);
      const out = fn(t.objectStore('chats'));
      t.oncomplete = () => res(out && out.result !== undefined ? out.result : undefined);
      t.onerror = () => rej(t.error);
    });
  },
  put(k, v) { return this.tx('readwrite', (s) => s.put(v, k)); },
  get(k) { return this.tx('readonly', (s) => s.get(k)); },
  del(k) { return this.tx('readwrite', (s) => s.delete(k)); },
};
let chatRecord = null;            // {id, title, events: [...]} for the chat on screen
let recTimer = null;
const REC_SKIP = new Set(['llm_request', 'large_input', 'memory_loaded']);
function recBegin(id, title, events) { chatRecord = { id, title: title || 'Chat', events: Array.isArray(events) ? events : [] }; }
function recSave() {
  if (!chatRecord || replaying || !keeps()) return;
  clearTimeout(recTimer);
  recTimer = setTimeout(() => {
    const r = chatRecord;
    if (r && r.events.length) idb.put(r.id, { id: r.id, title: r.title, ts: Date.now(), events: r.events }).catch(() => {});
  }, 400);
}
function recEvent(ev) {
  if (!chatRecord || replaying || !ev || !ev.type || REC_SKIP.has(ev.type)) return;
  const last = chatRecord.events[chatRecord.events.length - 1];
  if (ev.type === 'text_delta' && last && last.type === 'text_delta') last.text = String(last.text || '') + String(ev.text || '');
  else {
    const copy = { ...ev, ts: ev.ts || Date.now() };
    if (typeof copy.content === 'string' && copy.content.length > 20000) copy.content = copy.content.slice(0, 20000) + '\n… [clipped]';
    chatRecord.events.push(copy);
  }
  recSave();
}
function makeUserEl(text, images) {
  const d = el('div', 'msg user');
  if (Array.isArray(images) && images.length) {
    const row = el('div', 'user-imgs');
    for (const src of images) { const im = el('img', 'user-img'); im.src = src; im.alt = 'attached image'; row.appendChild(im); }
    d.appendChild(row);
  }
  if (text) d.appendChild(el('div', 'user-text', text));
  return d;
}

async function showHistory() {
  const list = $('histList');
  list.textContent = '';
  // chats saved on disk by the bridge (full steps and images) join the local list
  try {
    const r = await api('/browser/chats');
    if (r.ok) {
      const sv = (await r.json()).chats || [];
      for (const c of sv) {
        const have = chats.find((x) => x.id === c.id);
        if (have) have.ts = Math.max(have.ts || 0, c.ts); else chats.push({ id: c.id, title: c.title, ts: c.ts, msgs: [] });
      }
      chats.sort((a, b) => (b.ts || 0) - (a.ts || 0));
    }
  } catch (e) { /* offline: local list only */ }
  try {
    const keys = await idb.tx('readonly', (st) => st.getAllKeys());
    for (const k of keys || []) {
      if (chats.find((x) => x.id === k)) continue;
      const rec = await idb.get(k);
      if (rec) chats.push({ id: rec.id, title: rec.title || 'Chat', ts: rec.ts || 0, msgs: [] });
    }
    chats.sort((a, b) => (b.ts || 0) - (a.ts || 0));
  } catch (e) { /* ignore */ }
  if (!chats.length) list.appendChild(el('div', 'muted small', 'No saved chats yet.'));
  for (const c of chats) {
    const row = el('div', 'histitem');
    const t = el('span', 't', c.title || '(untitled)');
    t.title = new Date(c.ts).toLocaleString();
    t.tabIndex = 0;
    const open = () => openChat(c.id);
    t.addEventListener('click', open);
    t.addEventListener('keydown', (e) => { if (e.key === 'Enter') open(); });
    if (curChat && curChat.id === c.id) row.setAttribute('aria-current', 'true');
    const day = new Date(c.ts), today = day.toDateString() === new Date().toDateString();
    const when = el('span', 'muted small when', today ? day.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : day.toLocaleDateString([], { day: 'numeric', month: 'short', ...(day.getFullYear() === new Date().getFullYear() ? {} : { year: 'numeric' }) }));
    const del = el('button', 'ghost sm', 'Delete');
    del.addEventListener('blur', () => { del.textContent = 'Delete'; });
    del.addEventListener('click', async () => {
      if (del.textContent === 'Delete') { del.textContent = 'Really delete?'; return; }        // it is gone from the disk too
      chats = chats.filter((x) => x.id !== c.id);
      if (curChat && curChat.id === c.id) curChat = null;
      await store.set({ chats });
      idb.del(c.id).catch(() => {});
      api('/browser/chats/' + encodeURIComponent(c.id) + '/delete', { method: 'POST', body: '{}' }).catch(() => {});
      showHistory();
    });
    row.append(t, when, del);
    list.appendChild(row);
  }
  $('historyView').hidden = false;
  findChats();
  updateEmpty();
}
function findChats() {
  const want = $('histFind').value.trim().toLowerCase(), rows = [...$('histList').querySelectorAll('.histitem')];
  for (const r of rows) r.hidden = !!want && !r.querySelector('.t').textContent.toLowerCase().includes(want);
  $('histFind').hidden = rows.length < 6 && !want;
  $('histNone').hidden = !rows.length || rows.some((r) => !r.hidden);
  $('histNone').textContent = 'No chat has these words in its name.';
}
$('histFind').addEventListener('input', findChats);
// Replays a chat saved by the bridge exactly as it ran: the same step trace, tool cards, screenshots and the
// answer, with each finished turn folded under its "Worked for ..." row.
async function fetchServerChat(id) {
  try {
    const r = await api('/browser/chats/' + encodeURIComponent(id));
    if (!r.ok) return null;
    const chat = await r.json();
    return Array.isArray(chat.events) && chat.events.length ? chat : null;
  } catch (e) { return null; }
}
// Draws a chat from its events exactly as it looked live: the same step trace, tool cards, screenshots and answer,
// each finished turn folded under its "Worked for ..." row.
async function replayEvents(events, id, live) {
  if (!Array.isArray(events) || !events.length) return false;
  msgs.textContent = '';
  replaying = true;
  let userEl = null, trace = null, result = null;
  const endTurn = () => {
    if (trace) { try { trace.finish(); } catch (e) { /* ignore */ } }
    if (userEl) { try { foldTurn(userEl, result); } catch (e) { /* ignore */ } }
    userEl = null; trace = null; result = null;
  };
  try {
    for (const ev of events) {
      const t = ev && ev.type;
      if (t === 'user') {
        endTurn();
        userEl = makeUserEl(String(ev.text || ''), ev.images);
        msgs.appendChild(userEl);
        trace = newTrace();
      } else if (t === 'axon_image') {
        let src = ev.dataUrl || '';
        if (!src && ev.file) {
          try {
            const r = await api('/browser/chats/' + encodeURIComponent(id) + '/file/' + encodeURIComponent(ev.file));
            if (r.ok) src = URL.createObjectURL(await r.blob());
          } catch (e) { /* image gone */ }
        }
        if (src) addShotCard({ src, w: '', h: '', host: '', label: ev.kind === 'action' ? 'What Axon did' : 'Screenshot', caption: ev.caption || 'Screenshot', annotated: ev.kind === 'action', persist: false });
      } else if (trace && t) {
        if (t === 'result') result = ev;
        try { trace.onEvent(t, ev); } catch (e) { /* ignore */ }
      }
    }
    for (const h of openCards) if (h.card) msgs.appendChild(h.card);        // a question that waits stays on screen
    if (live) return { userEl, trace };
    endTurn();
  } finally { replaying = false; }
  return true;
}
async function openChat(id) {
  let c = chats.find((x) => x.id === id);
  if (chatAbort) stopAll(false);          // also ends the turn in Axon, not only this view of it
  $('historyView').hidden = true;
  const server = await fetchServerChat(id);
  const live = server && server.live;       // still running: only Axon's copy is complete
  let events = null;
  if (!live) { try { const rec = await idb.get(id); if (rec && Array.isArray(rec.events) && rec.events.length) events = rec.events; } catch (e) { /* no local copy */ } }
  if (!events && server) events = server.events;
  const drawn = events ? await replayEvents(events, id, live) : false;
  const ok = !!drawn;
  if (!c) { c = { id, title: 'Chat', ts: Date.now(), msgs: [] }; chats.unshift(c); }
  curChat = c;
  rememberTabChat(id);
  if (ok) {
    recBegin(id, c.title, events);   // keep appending to the same record when the chat is continued
    newNext = false;                 // the bridge resumes this chat's own conversation: Axon remembers it
  } else {
    chatRecord = null;
    msgs.textContent = '';
    for (const m of c.msgs) renderMsg(m);
    addStep('This chat was saved by an older version, so only its text is available (steps and screenshots were not stored). New chats keep everything.');
    newNext = true;
  }
  updateEmpty();
  scrollDown(true);
  if (ok && live) resumeTurn(id, drawn, server).catch(() => {});
  else toPeers(chatState());
}
async function resumeTurn(chatId, drawn, server) {
  if (!(await claim(null))) { await askState(); return; }        // another page of this panel follows it already
  const abort = new AbortController();
  chatAbort = abort;
  setBusy(true);
  setWorking('Working');
  const view = turnView(chatId, drawn.trace);
  view.live = server.live;
  for (const ask of server.asks || []) if (ask.type === 'approval_request') approvalCard(ask, chatId);
  toPeers(chatState());
  let note = null;
  try { await followLive(chatId, view, abort.signal); }
  catch (e) { if (e && e.name === 'AbortError') note = { text: 'stopped' }; }
  finally { endOfTurn(drawn.userEl, view, abort, note); }
}
// After the panel is reopened, bring back the last chat (from disk) instead of an empty screen.
let versionWarned = false;
// If the extension loaded in Chrome and the Axon that is running are not the same version, say so plainly (this
// is the usual reason a fix "does not work": the old extension or the old terminal session is still running).
async function checkVersions() {
  if (versionWarned) return;
  try {
    const r = await api('/browser/health');
    if (!r.ok) return;
    const h = await r.json();
    const mine = chrome.runtime.getManifest().version;
    if (!h.panel_version || !h.saved_chats) {
      versionWarned = true;
      addStep('Axon (the terminal side) is running older code than this panel. Restart it: run `axon browser stop`, then `/browser` again, so chats and screenshots are saved.');
    } else if (h.panel_version !== mine) {
      versionWarned = true;
      addStep('This panel is version ' + mine + ' but Axon ships ' + h.panel_version + '. Open ' + browserPage('extensions') + ' and press Reload on "Axon in Chrome", then reopen this panel.');
    }
  } catch (e) { /* ignore */ }
}
// Which chat belongs to this tab, kept as long as the chat has a tab (cleared by sw/connection.js).
function tabChatKey() { return boundTabId ? 'tabChat:' + boundTabId : null; }
function rememberTabChat(id) { const k = tabChatKey(); if (k) chrome.storage.session.set({ [k]: id }).catch(() => {}); }
function forgetTabChat() { const k = tabChatKey(); if (k) chrome.storage.session.remove(k).catch(() => {}); }
async function savedTabChat() { const k = tabChatKey(); if (!k) return null; try { return (await chrome.storage.session.get(k))[k] || null; } catch (e) { return null; } }
let restored = false, restoring = false;
const shows = () => !!chatAbort || !!msgs.querySelector(':scope > :not(.confirm)');
async function restoreLast() {
  if (restored || restoring || shows()) return;
  if (boundTabId) {
    // A tab only ever comes back to its own chat; a fresh tab starts clean. Another page of this panel knows it best.
    restoring = true;
    await Promise.race([greeted, sleep(3000)]);
    if (others && await askState()) return;
    if (restored) return;
    restored = true;
    const id = await savedTabChat();
    if (id && !shows()) await openChat(id);
    return;
  }
  return restoreLastAny();
}
async function restoreLastAny() {
  restored = true;
  try {
    let list = [];
    try { const r = await api('/browser/chats'); if (r.ok) list = (await r.json()).chats || []; } catch (e) { /* offline */ }
    try {
      for (const k of (await idb.tx('readonly', (st) => st.getAllKeys())) || []) {
        const rec = await idb.get(k);
        if (rec && !list.find((x) => x.id === rec.id)) list.push({ id: rec.id, ts: rec.ts || 0 });
        else if (rec) { const x = list.find((y) => y.id === rec.id); x.ts = Math.max(x.ts || 0, rec.ts || 0); }
      }
    } catch (e) { /* ignore */ }
    list.sort((a, b) => (b.ts || 0) - (a.ts || 0));
    if (list.length && msgs.childElementCount === 0 && !chatAbort) await openChat(list[0].id);
  } catch (e) { /* ignore */ }
}
$('historyBtn').addEventListener('click', () => { if ($('historyView').hidden) showHistory(); else { $('historyView').hidden = true; updateEmpty(); } });
$('histClose').addEventListener('click', () => { $('historyView').hidden = true; updateEmpty(); });

// ---------- model / effort ----------
const modelSel = { providers: [], models: [], efforts: [], provider: '', model: '', effort: '', perProvider: {} };
function currentProvider() { return modelSel.providers.find((p) => p.id === modelSel.provider) || null; }
function modelLabel() {
  const pr = currentProvider();
  const e = modelSel.effort ? modelSel.effort.charAt(0).toUpperCase() + modelSel.effort.slice(1) : '';
  return (pr ? pr.name + ' · ' : '') + (modelSel.model || 'model') + (e ? '  ' + e : '');
}
function renderModelPicker() {
  const btn = $('modelBtn');
  if (!modelSel.models.length && !modelSel.providers.length) { btn.hidden = true; return; }
  btn.hidden = false;
  btn.textContent = modelLabel();
  btn.title = modelLabel();
  // Provider: every provider Axon knows (built-in and ones you added), ready ones first. Not-set-up ones are listed
  // but disabled: add their key with /keys in Axon and they become selectable.
  const psel = $('providerSel');
  psel.textContent = '';
  const havePro = modelSel.providers.length > 0;
  psel.closest('label').hidden = !havePro;
  const note = $('provNote');
  note.hidden = havePro || !modelSel.models.length;
  note.textContent = havePro ? '' : 'Your Axon in the terminal is older and does not send its providers yet. Restart it: run `axon browser stop`, then `/browser`, then press Refresh.';
  const ready = modelSel.providers.filter((p) => p.linked), other = modelSel.providers.filter((p) => !p.linked);
  const addGroup = (label, list, disabled) => {
    if (!list.length) return;
    const g = document.createElement('optgroup'); g.label = label;
    for (const p of list) {
      const o = el('option', null, p.name + (p.custom ? ' (yours)' : '') + (disabled ? ' · add a key with /keys' : ''));
      o.value = p.id; o.disabled = !!disabled; g.appendChild(o);
    }
    psel.appendChild(g);
  };
  addGroup('Ready to use', ready, false);
  addGroup('Not set up', other, true);
  psel.value = modelSel.provider;
  // Model: that provider's models only
  const sel = $('modelSel');
  sel.textContent = '';
  const pr = currentProvider();
  const list = pr ? pr.models : modelSel.models.map((m) => m.id);
  const prices = (pr && pr.prices) || {};
  for (const m of list) { const o = el('option', null, prices[m] ? m + ' · ' + prices[m] : m); o.value = m; sel.appendChild(o); }
  if (modelSel.model && !list.includes(modelSel.model)) { const o = el('option', null, modelSel.model); o.value = modelSel.model; sel.insertBefore(o, sel.firstChild); }
  sel.value = modelSel.model;
  const row = $('effortRow');
  row.textContent = '';
  for (const ef of modelSel.efforts) {
    const b = el('button', ef === modelSel.effort ? '' : 'ghost', ef.charAt(0).toUpperCase() + ef.slice(1));
    b.type = 'button';
    b.addEventListener('click', () => { modelSel.effort = ef; store.set({ chatEffort: ef }).catch(() => {}); renderModelPicker(); });
    row.appendChild(b);
  }
}
function saveModelChoice() {
  modelSel.perProvider[modelSel.provider] = modelSel.model;
  store.set({ chatProvider: modelSel.provider, chatModel: modelSel.model, chatModels: modelSel.perProvider }).catch(() => {});
}
$('providerSel').addEventListener('change', () => {
  modelSel.provider = $('providerSel').value;
  const pr = currentProvider();
  modelSel.model = modelSel.perProvider[modelSel.provider] || (pr && (pr.default_model || pr.models[0])) || '';
  saveModelChoice(); renderModelPicker();
});
$('modelSel').addEventListener('change', () => { modelSel.model = $('modelSel').value; saveModelChoice(); renderModelPicker(); });
// Opening the picker re-reads the providers, so one you just added in Axon appears without reloading anything.
$('modelBtn').addEventListener('click', () => { loadModels().catch(() => {}); });
$('provRefresh').addEventListener('click', (e) => {
  e.stopPropagation();
  const b = $('provRefresh'); b.textContent = 'Refreshing…';
  loadModels(true).finally(() => { b.textContent = '↻ Refresh'; });
});
async function loadModels(force) {
  try {
    const r = await api('/browser/models' + (force ? '?refresh=1' : ''));
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const j = await r.json();
    const models = Array.isArray(j.models) ? j.models.filter((m) => m && m.id).map((m) => ({ id: String(m.id), label: String(m.label || m.id) })) : [];
    const providers = Array.isArray(j.providers) ? j.providers.filter((p) => p && p.id).map((p) => ({
      id: String(p.id), name: String(p.name || p.id), linked: !!p.linked, custom: !!p.custom,
      models: Array.isArray(p.models) ? p.models.map(String) : [], prices: p.prices || {}, default_model: String(p.default_model || ''),
    })) : [];
    if (!models.length && !providers.length) throw new Error('no models');
    modelSel.providers = providers;
    modelSel.models = models;
    modelSel.efforts = Array.isArray(j.efforts) && j.efforts.length ? j.efforts.map(String) : ['low', 'medium', 'high'];
    // keep the saved choice if it is still available, otherwise fall back to Axon's own default
    const saved = providers.find((p) => p.id === modelSel.provider && p.linked);
    if (!saved) {
      const dflt = providers.find((p) => p.id === j.default_provider && p.linked);   // Axon's own default, if it is set up
      modelSel.provider = String((dflt || providers.find((p) => p.linked) || providers[0] || {}).id || '');
    }
    const pr = currentProvider();
    const pool = pr ? pr.models : models.map((m) => m.id);
    if (!pool.includes(modelSel.model)) modelSel.model = modelSel.perProvider[modelSel.provider] && pool.includes(modelSel.perProvider[modelSel.provider]) ? modelSel.perProvider[modelSel.provider] : String((pr && pr.id === j.default_provider ? j.default : '') || (pr && pr.default_model) || pool[0] || j.default || '');
    if (!modelSel.efforts.includes(modelSel.effort)) modelSel.effort = modelSel.efforts.includes('medium') ? 'medium' : modelSel.efforts[0];
    renderModelPicker();
  } catch (e) { modelSel.models = []; modelSel.providers = []; renderModelPicker(); }
}

// ---------- attachments ----------
let attachments = []; // {name, note?, image?}  image = data URL sent to the model as a real picture
const MAX_ATTACH_IMAGES = 4;
function renderAttach() {
  const row = $('attachRow');
  row.textContent = '';
  row.hidden = !attachments.length;
  attachments.forEach((a, i) => {
    const c = el('span', 'chip' + (a.image ? ' chip-img' : ''));
    if (a.image) { const t = el('img', 'chip-thumb'); t.src = a.image; t.alt = ''; c.appendChild(t); }
    c.appendChild(el('span', 'chip-name', a.name));
    const x = el('button', null, '×');
    x.type = 'button'; x.setAttribute('aria-label', 'Remove ' + a.name);
    x.addEventListener('click', () => { attachments.splice(i, 1); renderAttach(); });
    c.appendChild(x);
    row.appendChild(c);
  });
}
// One entry point for everything that can be attached: the file picker, drag and drop, and paste.
async function attachFiles(files) {
  for (const f of files) {
    try {
      const isImage = /^image\/(png|jpe?g|webp|gif)$/.test(f.type || '');
      if (isImage) {
        if (attachments.filter((a) => a.image).length >= MAX_ATTACH_IMAGES) { addStep('only ' + MAX_ATTACH_IMAGES + ' images per message'); continue; }
        if (f.size > 8 * 1024 * 1024) { addStep('skipped ' + f.name + ': larger than 8 MB'); continue; }
        attachments.push({ name: f.name || 'image', image: await downscaleFileImage(f) });
        continue;
      }
      const isText = /^text\/|json|xml|javascript|csv|markdown/.test(f.type || '') || /\.(txt|md|csv|json|js|ts|py|html|css|log|yml|yaml|xml)$/i.test(f.name);
      if (isText) { attachments.push({ name: f.name, note: '[Attached file ' + f.name + ']\n' + (await f.text()) + '\n[End of ' + f.name + ']' }); continue; }
      // PDF, Word, Excel, PowerPoint ...: Axon (terminal side) reads the document and gives the model its text
      if (f.size > 12 * 1024 * 1024) { addStep('skipped ' + f.name + ': larger than 12 MB'); continue; }
      const url = await blobToDataUrl(f);
      attachments.push({ name: f.name, doc: { name: f.name, mime: f.type || '', data_b64: url.replace(/^data:[^,]*,/, '') } });
    } catch (e) { addStep('could not read ' + (f && f.name ? f.name : 'file')); }
  }
  renderAttach();
}
// Pictures are shrunk before they go to the model (max 1280px, JPEG) so one attachment never costs a fortune.
async function downscaleFileImage(file, maxW = 1280) {
  const bmp = await createImageBitmap(file);
  const scale = Math.min(1, maxW / bmp.width);
  const w = Math.max(1, Math.round(bmp.width * scale)), h = Math.max(1, Math.round(bmp.height * scale));
  const cv = document.createElement('canvas'); cv.width = w; cv.height = h;
  const g = cv.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, w, h); g.drawImage(bmp, 0, 0, w, h);
  return cv.toDataURL('image/jpeg', 0.8);
}
$('addFile').addEventListener('click', () => { closePops(); $('fileInput').click(); });
$('fileInput').addEventListener('change', async () => {
  const files = Array.from($('fileInput').files || []);
  $('fileInput').value = '';
  await attachFiles(files);
});
$('addShot').addEventListener('click', async () => {
  closePops();
  try {
    const out = await rpc('screenshot', { tabId: ((await activeTab()) || {}).id });
    attachments.push({ name: 'Screenshot of ' + (out.origin || 'page'), image: 'data:' + (out.mime || 'image/jpeg') + ';base64,' + out.data_b64 });
    renderAttach();
  } catch (e) { addStep('screenshot failed: ' + (e && e.message ? e.message : e)); }
});
// Drag and drop anywhere on the panel, and paste (Cmd/Ctrl+V) in the composer.
(function initDrop() {
  let depth = 0;
  const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
  const on = (v) => document.body.classList.toggle('dropping', v);
  document.addEventListener('dragenter', (e) => { if (hasFiles(e)) { depth++; on(true); e.preventDefault(); } });
  document.addEventListener('dragover', (e) => { if (hasFiles(e)) { e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; } });
  document.addEventListener('dragleave', (e) => { if (hasFiles(e)) { depth = Math.max(0, depth - 1); if (!depth) on(false); } });
  document.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault(); depth = 0; on(false);
    attachFiles(Array.from(e.dataTransfer.files || [])).catch(() => {});
  });
  $('prompt').addEventListener('paste', (e) => {
    const files = Array.from((e.clipboardData && e.clipboardData.files) || []);
    if (files.length) { e.preventDefault(); attachFiles(files).catch(() => {}); }
  });
})();

// ---------- chat ----------
// When a turn ends, its steps, tool cards, screenshots and notes stand under one "Worked for ..." row and the answer
// comes last. They stay in view; a click on the row folds them, and Axon remembers that.
let foldSteps = false;
let lastFold = null;
let replaying = false;
function foldTurn(userEl, data) {
  if (!userEl || !userEl.isConnected) return;
  const nodes = [];
  for (let n = userEl.nextSibling; n; n = n.nextSibling) nodes.push(n);
  if (!nodes.length) return;
  const answers = [];
  for (const n of nodes) {
    if (n.nodeType !== 1) continue;
    if (n.classList.contains('ax-answer') || n.classList.contains('msg')) answers.push(n);
    else n.querySelectorAll && n.querySelectorAll('.ax-answer').forEach((a) => answers.push(a));
  }
  const answer = answers[answers.length - 1];
  if (!answer || (data && data.is_error)) return;
  if (!nodes.some((n) => n.nodeType === 1 && (n.matches('.ax-shot, .step, .confirm') || n.querySelector('.ax-tool, .ax-shot, .step, .ax-think')))) { answerTools(answer.parentNode, answer); return; }   // a plain answer: nothing to fold
  const fold = document.createElement('details');
  fold.className = 'ax-steps-fold';
  const secs = data && data.duration_s != null ? Number(data.duration_s) : null;
  const calls = data && data.tool_calls != null ? Number(data.tool_calls) : null;
  const sum = el('summary', null, 'Worked' + (secs != null ? ' for ' + (secs < 60 ? secs.toFixed(1) + 's' : Math.floor(secs / 60) + 'm ' + Math.round(secs % 60) + 's') : '') +
    (calls ? ' · ' + calls + (calls === 1 ? ' tool call' : ' tool calls') : ''));
  fold.open = !foldSteps;
  sum.addEventListener('click', () => { foldSteps = fold.open; store.set({ foldSteps }).catch(() => {}); });
  const body = el('div', 'ax-steps-body');
  fold.append(sum, body);
  userEl.after(fold);
  for (const n of nodes) body.appendChild(n);
  const final = el('div', 'ax-final');
  answer.parentNode && answer.parentNode.removeChild(answer);
  final.appendChild(answer);
  fold.after(final);
  lastFold = { body, final };
  answerTools(final, answer);
  scrollDown();
}
// Under an answer: take it along as it was written (Markdown).
function answerTools(box, answer) {
  if (!box || box.querySelector('.ans-tools')) return;
  const row = el('div', 'ans-tools'), copy = el('button', 'ghost sm', 'Copy');
  copy.type = 'button'; copy.setAttribute('aria-label', 'Copy the answer');
  copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(answer.axText || answer.innerText); copy.textContent = 'Copied'; } catch (e) { copy.textContent = 'Could not copy'; }
    setTimeout(() => { copy.textContent = 'Copy'; }, 1500);
  });
  row.appendChild(copy);
  answer.after(row);
}
function setBusy(b) {
  const sb = $('send');
  sb.disabled = false;
  sb.textContent = b ? 'Stop' : 'Send';
  sb.classList.toggle('is-stop', !!b);
  sb.setAttribute('aria-label', b ? 'Stop Axon' : 'Send');
  if (!b) setWorking(null);
}
// A live "Axon is ..." line so the panel never looks idle while a turn runs.
let workingEl = null, workingT0 = 0, workingTimer = null;
function setWorking(label) {
  if (label == null) {
    clearInterval(workingTimer); workingTimer = null;
    if (workingEl) { workingEl.remove(); workingEl = null; }
    return;
  }
  if (!workingEl) {
    workingEl = el('div', 'working');
    workingEl.setAttribute('role', 'status');
    workingEl.appendChild(el('span', 'dots'));
    workingEl.appendChild(el('span', 'wl'));
    workingEl.appendChild(el('span', 'wt muted small'));
    workingT0 = Date.now();
    workingTimer = setInterval(() => { if (workingEl) workingEl.querySelector('.wt').textContent = Math.floor((Date.now() - workingT0) / 1000) + 's'; }, 500);
  }
  workingEl.querySelector('.wl').textContent = label;
  msgs.appendChild(workingEl); // always the last line
  scrollDown();
}
// ---------- a turn: draw its events as they arrive ----------
// With a daemon, the turn goes on when this panel is closed: each event has a number, and a panel that comes back
// follows from the last one it saw (`live`). Without a daemon the turn ends with the request.
const approvalCards = new Map();      // approval id -> close its card
const approvals = new Map();          // approval id -> what is asked, for a page of this panel that opens later
function approvalCard(d, chatId) {
  if (approvalCards.has(d.id)) return;
  approvals.set(d.id, d);
  askCard({
    label: 'Axon asks for approval', cancelValue: null, timeoutMs: 24 * 3600e3,
    build: (card, finish) => {
      approvalCards.set(d.id, finish);
      card.appendChild(el('div', null, d.tool === 'Task' ? 'Axon wants to start a subagent.' : 'Axon wants to use ' + (d.name || d.tool) + '.'));
      const input = card.appendChild(el('div', 'muted small ask-input'));
      for (const [k, v] of d.rows || [['', String(d.input || '')]]) {
        const row = input.appendChild(el('div'));
        if (k) row.appendChild(el('b', null, k + ' '));
        row.appendChild(document.createTextNode(v));
        if (v.length >= 20000) row.appendChild(el('div', null, 'This is long: only its first 20,000 characters are shown here.'));
      }
      if (d.reason) card.appendChild(el('div', 'muted small', String(d.reason).slice(0, 300)));
      const row = el('div', 'row');
      for (const [choice, text] of [['once', 'Allow'], ['always', 'Allow for this chat'], ['deny', 'Deny']].filter(([c]) => !(d.hard && c === 'always'))) {
        const btn = el('button', choice === 'once' ? null : 'ghost', text);
        btn.addEventListener('click', () => finish(choice));
        row.appendChild(btn);
      }
      card.appendChild(row);
    },
  }).then(async (choice) => {
    approvalCards.delete(d.id);
    approvals.delete(d.id);
    if (!choice) return;              // answered elsewhere, or the turn was stopped
    try {
      const r = await api('/browser/approve', { method: 'POST', body: JSON.stringify({ chat_id: chatId, id: d.id, choice, args_hash: d.args_hash }) });
      if (!r.ok) addStep(String((await r.json()).error || 'That answer did not count.'));
    } catch (e) { addStep('Axon did not get your answer.'); }
  });
}
let turnTrace = null;             // of the turn that was drawn last
const newTrace = () => (turnTrace = window.AxonTrace ? window.AxonTrace.create(msgs, { renderMarkdown: renderMd }) : null);
function turnView(chatId, trace) {
  if (trace) trace.scrollHint = scrollDown;
  let bubble = null, buf = '', gotText = false, rec = null, lastResult = null, live = null, gap = false;
  const handle = (type, data) => {
    if (lead && type !== 'axon_ping') toPeers({ op: 'ev', t: type, d: data });
    if (data && data.seq && live) live.after = data.seq;
    if (type === 'axon_live') { live = { after: data.after, epoch: data.epoch }; return; }
    if (type === 'axon_done') { live = null; return; }
    if (type === 'axon_gap') { gap = true; live = null; return; }
    if (type === 'axon_ping') return;
    if (type === 'approval_request') { approvalCard(data, chatId); return; }
    if (type === 'approval_resolved') { const close = approvalCards.get(data.id); if (close) close(null); return; }
    if (data && typeof data === 'object') recEvent({ ...data, type: data.type || type });
    if (type === 'axon_status') setWorking(data && data.text ? String(data.text) : 'Working');
    else if (type === 'llm_call_start') setWorking('Thinking');
    else if (type === 'tool_use') setWorking('Running ' + (data && data.name || 'tool'));
    else if (type === 'text_delta') setWorking('Writing');
    else if (type === 'tool_result') setWorking('Reading the result');
    if (trace) {
      try { trace.onEvent(type, data); } catch (e) { /* ignore render errors */ }
    }
    if (type === 'text_delta') {
      const t = data && typeof data.text === 'string' ? data.text : '';
      if (!t) return;
      if (!rec) rec = recMsg('assistant', '');
      buf += t; gotText = true;
      if (rec) rec.text = buf.slice(0, 4000);
      if (!trace) {
        if (!bubble) { bubble = el('div', 'msg assistant'); msgs.appendChild(bubble); }
        renderMd(bubble, buf);
      }
      scrollDown();
    } else if (type === 'tool_use') {
      rec = null; buf = ''; bubble = null;
      recMsg('step', ('→ ' + (data && data.name || 'tool')).slice(0, 300));
      if (!trace) addStep('→ ' + (data && data.name || 'tool') + ' ' + str(data && data.input));
    } else if (type === 'result') {
      lastResult = data;
      if (data && data.is_error) {
        const t = 'error: ' + plainError(data.error || data.result || data.text || data.stop_reason).text;
        if (!trace) msgs.appendChild(el('div', 'step err', t));
        recMsg('err', t);
      } else if (!gotText && data && (data.result || data.text)) {
        const fin = str(data.result || data.text);
        if (!trace) { const bb = el('div', 'msg assistant'); renderMd(bb, fin); msgs.appendChild(bb); }
        recMsg('assistant', fin);
      }
      if (trace) trace.finish();
      if (lead) {
        try { for (const cb of window.AxonPanel.turnEnd.slice()) cb(data); } catch (e) { /* ignore */ }
        toWorker({ type: 'turn', on: false });
      }
      scrollDown();
    }
  };
  return { handle, get live() { return live; }, set live(v) { live = v; }, get gap() { return gap; }, get result() { return lastResult; } };
}
async function readEvents(r, view) {
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let pending = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    pending += dec.decode(value, { stream: true });
    let idx;
    while ((idx = pending.search(/\r?\n\r?\n/)) >= 0) {
      const frame = pending.slice(0, idx);
      pending = pending.slice(idx).replace(/^\r?\n\r?\n/, '');
      let type = 'message', dataStr = '';
      for (const line of frame.split(/\r?\n/)) {
        if (line.startsWith('event:')) type = line.slice(6).trim();
        else if (line.startsWith('data:')) dataStr += (dataStr ? '\n' : '') + line.slice(5).replace(/^ /, '');
      }
      if (!dataStr) continue;
      let data;
      try { data = JSON.parse(dataStr); } catch (e) { data = { text: dataStr }; }
      try { view.handle(type, data); } catch (e) { /* ignore render errors */ }
    }
  }
}
// Follow a daemon turn until it is over, coming back after a lost connection.
async function followLive(chatId, view, signal) {
  for (let tries = 0; view.live && tries < 5; tries++) {
    try {
      const { after, epoch } = view.live;
      const r = await api('/browser/stream?chat_id=' + encodeURIComponent(chatId) + '&after=' + after + '&epoch=' + encodeURIComponent(epoch), { signal });
      if (r.status === 409) break;                  // the turn is gone: Axon was restarted
      if (!r.ok || !r.body) throw new Error('HTTP ' + r.status);
      setConn(true);
      await readEvents(r, view);
      if (view.live && view.live.after > after) tries = -1;
    } catch (e) {
      if (signal.aborted) throw e;
      await sleep(1000);
    }
  }
  if (view.live || view.gap) addStep('Part of this answer is not shown. Open the chat again from History to read it.');
  for (const close of Array.from(approvalCards.values())) close(null);
}
// `note`: the last line, when the turn did not end with an answer: {text, err}.
function endOfTurn(userEl, view, abort, note) {
  if (note) { msgs.appendChild(el('div', note.err ? 'step err' : 'step', note.text)); recMsg(note.err ? 'err' : 'step', note.text); }
  if (lead) { toWorker({ type: 'turn', on: false }); toPeers({ op: 'end', note }); }
  toWorker({ type: 'release' });
  if (chatAbort === abort) chatAbort = null;
  acting = false;
  setBusy(false);
  if (lead && lastSent && ((note && note.err) || (view.result && view.result.is_error && view.result.stop_reason !== 'interrupted'))) msgs.appendChild(againRow());
  try { foldTurn(userEl, view.result); } catch (e) { /* ignore */ }
  scrollDown();
  if (lead) saveChats().catch(() => {});
}
// The person's message on the screen and in the record of the chat.
function drawUser(id, title, shown, images) {
  const userEl = makeUserEl(shown, images);
  if (!chatRecord || chatRecord.id !== id) recBegin(id, title, []);
  recEvent({ type: 'user', text: shown, images });
  msgs.appendChild(userEl);
  recMsg('user', shown);
  scrollDown(true);
  return userEl;
}

// ---------- one chat in several panels ----------
// Chrome makes a page of this panel for every tab of the chat. One of them runs a turn: the worker gives it out (claim),
// so nothing is sent twice. That page (`lead`) passes on what it shows, and the others draw it too (`mirror`).
let others = 0;               // how many more pages of this panel are open
let lead = false;             // this page ran the last turn, or runs it now
let mirror = null;            // a turn that another page runs: {userEl, view, abort}
let greet = null;
const greeted = new Promise((res) => { greet = res; });       // the worker has told how many pages there are
let gotState = null;          // someone waits for the state of the chat
let peerWork = Promise.resolve();
const keeps = () => lead || !others;       // one page saves what all of them show
function toPeers(m) { if (others) toWorker({ type: 'peer', ...m }); }
async function claim(front) {
  let got = {};
  try { got = await rpc('claim', { front }); } catch (e) { /* the worker was restarted: Axon refuses a second turn itself */ }
  if (!got) return false;
  lead = true;
  if (got.tabId) working = got.tabId;
  return true;
}
function chatState(to) {
  return { op: 'state', to, id: curChat && curChat.id, title: curChat && curChat.title, msgs: curChat ? curChat.msgs : [],
    events: chatRecord ? chatRecord.events : [], live: !!chatAbort, asks: [...approvals.values()], newNext };
}
// Ask the other pages for the chat. False: nobody answered.
function askState() {
  return new Promise((res) => {
    const timer = setTimeout(() => res(false), 2000);
    gotState = () => { clearTimeout(timer); res(true); };
    toPeers({ op: 'want', from: pageId });
  });
}
function startMirror(userEl, trace) {
  mirror = { userEl, view: turnView(curChat.id, trace), abort: new AbortController() };
  chatAbort = mirror.abort;
  setBusy(true);
  setWorking('Working');
}
function endMirror(note) {
  const m = mirror;
  mirror = null;
  for (const close of Array.from(approvalCards.values())) close(null);
  if (m) endOfTurn(m.userEl, m.view, m.abort, note);
}
async function onPeer(m) {
  if (m.op === 'want') { if (chatAbort ? !mirror : restored) toPeers(chatState(m.from)); }
  else if (m.op === 'state') { if (!m.to || (m.to === pageId && (mirror || !chatAbort))) await takeState(m); }
  else if (m.op === 'start') {
    endMirror();
    lead = false; restored = true; newNext = false;
    $('historyView').hidden = true;
    if (!curChat || curChat.id !== m.id) curChat = { id: m.id, title: m.title, ts: Date.now(), msgs: [] };
    startMirror(drawUser(m.id, m.title, m.shown, m.images), newTrace());
  } else if (m.op === 'ev' && mirror) mirror.view.handle(m.t, m.d);
  else if (m.op === 'end' && mirror) endMirror(m.note);
}
async function takeState(s) {
  endMirror();
  lead = false; restored = true; newNext = s.newNext;
  curChat = s.id ? { id: s.id, title: s.title, ts: Date.now(), msgs: s.msgs } : null;
  $('historyView').hidden = true;
  msgs.textContent = '';
  const drawn = await replayEvents(s.events, s.id, s.live);
  if (!drawn) { for (const m of s.msgs) renderMsg(m); for (const h of openCards) if (h.card) msgs.appendChild(h.card); }
  if (s.id) recBegin(s.id, s.title, s.events); else chatRecord = null;
  if (s.live && drawn) {
    startMirror(drawn.userEl, drawn.trace);
    for (const ask of s.asks) approvalCard(ask, s.id);
  }
  updateEmpty();
  scrollDown(true);
  if (gotState) { gotState(); gotState = null; }
}
// The page that ran the turn is gone. With the daemon the turn goes on, and one of the others follows it now.
async function takeOver() {
  if (!mirror || !(await claim(null)) || !mirror) return;
  const server = await fetchServerChat(curChat.id);
  if (!server || !server.live) { endMirror({ text: 'The panel that ran this answer was closed, so it ended there.' }); return; }
  mirror = null; chatAbort = null;
  for (const close of Array.from(approvalCards.values())) close(null);
  await openChat(curChat.id);
}

let sending = false;
// The last message, for Try again, for the arrow key and for Edit.
let lastSent = null;
function putBack(sent) {
  const ta = $('prompt');
  ta.value = sent.text; attachments = sent.attached.slice(); renderAttach();
  ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}
function againRow() {
  const row = el('div', 'row again'), b = el('button', 'ghost', 'Try again');
  b.type = 'button';
  b.addEventListener('click', () => { sendPrompt(lastSent).catch(() => {}); });
  row.appendChild(b);
  return row;
}
// Only the last message can be taken back into the box.
function editable(userEl) {
  for (const b of msgs.querySelectorAll('.msg-edit')) b.remove();
  const b = el('button', 'msg-edit', 'Edit');
  b.type = 'button'; b.title = 'Put this message back in the box, to change it and send it again';
  b.addEventListener('click', () => { if (lastSent) putBack(lastSent); });
  userEl.appendChild(b);
}
// May a message go out now? Takes the chat for this page, and connects first when Axon was started or came back meanwhile.
async function readyToSend() {
  const mine = await claim(((await frontTab()) || {}).id || 0);
  if (!mine || chatAbort) { if (!chatAbort) addStep('Axon is still busy with this chat in another tab. Send it again in a moment.'); return false; }
  if (connected && trusted) return true;
  setWorking('Connecting to Axon');
  askedReconnect = true;
  const ok = await ensureConnected().catch(() => false);
  setWorking(null);
  if (!ok) { toWorker({ type: 'release' }); addStep('Axon is not connected, so your message was not sent.'); return false; }
  setConn(true); toWorker({ type: 'connect' });
  return true;
}
// `again`: a message that was sent before (Try again); what stands in the box stays there.
async function sendPrompt(again) {
  const ta = $('prompt');
  if ((!again && !ta.value.trim() && !attachments.length) || chatAbort || sending) return;
  sending = true;
  try { if (!(await readyToSend())) return; } finally { sending = false; }
  if (paused) resume();                      // a new message is a new order
  const { text: typed, attached } = again || { text: ta.value.trim(), attached: attachments };
  restored = true;
  const sentImages = attached.filter((a) => a.image).map((a) => a.image);
  const sentDocs = attached.filter((a) => a.doc).map((a) => a.doc);
  const prompt = (typed + (attached.some((a) => a.note) ? '\n\n' + attached.filter((a) => a.note).map((a) => a.note).join('\n\n') : '')).trim() || (sentImages.length ? 'Look at the attached image.' : (sentDocs.length ? 'Read the attached file.' : ''));
  const attNames = attached.map((a) => a.name);
  const shown = typed + (attNames.length ? '\n[' + attNames.join(', ') + ']' : '');
  if (!again) { ta.value = ''; attachments = []; renderAttach(); }
  $('historyView').hidden = true;
  const isNew = newNext;
  newNext = false;
  if (!curChat) curChat = { id: 'c' + Date.now() + Math.random().toString(36).slice(2, 6), title: (typed || attNames[0] || 'Chat').slice(0, 60), ts: Date.now(), msgs: [] };
  rememberTabChat(curChat.id);
  lastSent = { text: typed, attached };
  for (const r of msgs.querySelectorAll('.again')) r.remove();
  const userEl = drawUser(curChat.id, curChat.title, shown, sentImages);
  editable(userEl);
  toPeers({ op: 'start', id: curChat.id, title: curChat.title, shown, images: sentImages });
  chatAbort = new AbortController();
  const myAbort = chatAbort;
  setBusy(true);
  // Like Claude in Chrome: if the page in front of the user is not allowed yet, ask once now (before the model
  // runs) so the page can be read and screenshotted automatically for this very message.
  try {
    const t = await activeTab();
    if (t && t.url && actable(t.url) && !paused) {
      const o = new URL(t.url).origin;
      if (observeMode === 'full' && (await levelFor(o)) === 'ask') await rpc('ensureRead', { origin: o }).catch(() => {});
    }
  } catch (e) { /* ignore: the model can still ask later */ }
  try { const t = await activeTab(); if (t && t.id != null) toWorker({ type: 'turn', on: true, tabId: t.id }); } catch (e) { /* ignore */ }
  setWorking('Starting');
  try { window.AxonPanel.clearFrames(); } catch (e) { /* ignore */ }
  const view = turnView(curChat.id, newTrace());
  let note = null, reached = false;
  try {
    const body = { prompt, new: isNew, observe: observeMode, chat_id: curChat.id, panel: panelId };
    if (boundTabId) body.tab_id = working;
    if (sentImages.length) body.images = sentImages;
    if (sentDocs.length) body.files = sentDocs;
    if (modelSel.model) { body.model = modelSel.model; if (modelSel.provider) body.provider = modelSel.provider; if (modelSel.effort) body.effort = modelSel.effort; }
    const r = await api('/browser/chat', {
      method: 'POST',
      body: JSON.stringify(body),
      headers: { Accept: 'text/event-stream' },
      signal: myAbort.signal,
    });
    if (!r.ok || !r.body) throw new Error(String(((await r.json().catch(() => null)) || {}).error || 'Axon answered with an error (' + r.status + ').'));
    reached = true;
    setConn(true);
    try { await readEvents(r, view); }
    catch (e) { if (!view.live || myAbort.signal.aborted) throw e; }      // a daemon turn can be followed again
    await followLive(curChat.id, view, myAbort.signal);
    if (!view.result && !view.live && !view.gap) throw new TypeError('cut');      // Axon ended: its stream just closes
  } catch (e) {
    if (e && e.name === 'AbortError') note = { text: 'stopped' };
    else if (e instanceof TypeError) {         // fetch: nobody there, or the line was cut
      note = { text: reached ? 'The connection to Axon was lost, so this answer stops here.' : 'Axon did not answer, so your message was not sent.', err: true };
      setConn(false);
      startPolling();
    } else note = { text: String((e && e.message) || e), err: true };
  } finally {
    endOfTurn(userEl, view, myAbort, note);
  }
}
$('send').addEventListener('click', () => { if (chatAbort) stopAll(false); else sendPrompt().catch(() => {}); });
$('newChat').addEventListener('click', async () => {
  if (chatAbort) stopAll(false);          // also ends the turn in Axon, not only this view of it
  await saveChats().catch(() => {});
  curChat = null;
  forgetTabChat();
  chatRecord = null;
  msgs.textContent = '';
  $('historyView').hidden = true;
  newNext = true;
  updateEmpty();
  toPeers(chatState());
});
$('prompt').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendPrompt().catch(() => {}); }
  if (e.key === 'ArrowUp' && !$('prompt').value && !attachments.length && lastSent) { e.preventDefault(); putBack(lastSent); }
});

// ---------- voice input ----------
(function initVoice() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) return;
  const btn = $('mic');
  btn.hidden = false;
  let rec = null, on = false, finalText = '', interim = '', accept = false, micAsked = false;
  try { chrome.runtime.onMessage.addListener((m) => { if (m && m.type === 'axon-mic-granted') { micAsked = false; addStep('Microphone enabled. Press the mic button to talk.'); } }); } catch (e) { /* ignore */ }
  let dictBase = '';
  const liveText = () => { const t = (finalText + ' ' + interim).trim(); return t ? (dictBase && !/\s$/.test(dictBase) ? ' ' : '') + t : ''; };
  const showLive = () => { const ta = $('prompt'); ta.value = dictBase + liveText(); ta.scrollTop = ta.scrollHeight; };
  const finish = () => {
    on = false;
    btn.setAttribute('aria-pressed', 'false');
    $('micPill').hidden = true;
    const ta = $('prompt');
    if (!accept) ta.value = dictBase;          // cancelled: put the composer back as it was
    else { ta.value = dictBase + liveText(); ta.focus(); }
    finalText = ''; interim = ''; accept = false;
  };
  const end = (acc) => { accept = acc; try { if (rec) rec.stop(); else finish(); } catch (e) { finish(); } };
  btn.addEventListener('click', () => {
    if (on) { end(true); return; }
    try {
      rec = new SR();
      rec.lang = navigator.language || 'en-US';
      rec.interimResults = true;
      rec.continuous = true;
      finalText = ''; interim = ''; accept = false;
      dictBase = $('prompt').value;
      rec.onresult = (ev) => {
        interim = '';
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          if (ev.results[i].isFinal) finalText += (finalText ? ' ' : '') + ev.results[i][0].transcript.trim();
          else interim += ev.results[i][0].transcript;
        }
        showLive();   // the words appear in the prompt as you speak
      };
      rec.onerror = (ev) => {
        accept = false;
        const code = ev && ev.error ? ev.error : 'error';
        if (code === 'no-speech' || code === 'aborted') return;
        if (code === 'not-allowed' || code === 'service-not-allowed') {
          // A side panel cannot show the microphone prompt: open a normal extension tab that can, once.
          if (!micAsked) {
            micAsked = true;
            addStep('Voice input needs microphone access. A tab opened to grant it: click "Allow microphone" there, then press the mic here again.');
            try { chrome.tabs.create({ url: chrome.runtime.getURL('mic.html') }); } catch (e) { /* ignore */ }
          } else addStep('Microphone is still blocked. Enable it for this extension in ' + browserPage('settings/content/microphone') + '.');
          return;
        }
        addStep('voice input: ' + code);
      };
      rec.onend = () => finish();
      rec.start();
      on = true; btn.setAttribute('aria-pressed', 'true'); $('micPill').hidden = false;
    } catch (e) { finish(); }
  });
  $('micCancel').addEventListener('click', () => end(false));
  $('micAccept').addEventListener('click', () => end(true));
})();

// ---------- the tabs of this chat, and the one it works in ----------
let ownTabs = [boundTabId];       // told by the worker: the first tab and those the chat opened
let working = boundTabId;
async function frontTab() { return (await chrome.tabs.query({ active: true, currentWindow: true }))[0] || null; }
// While a turn runs: the tab it works in. Else the one the next message is about: the tab in front, when it is one of ours.
async function activeTab() {
  const front = boundTabId && !chatAbort ? await frontTab() : null;
  return front && ownTabs.includes(front.id) ? front : activeTabOf(working);
}
// Titles, addresses and icons come from web pages: they are set as text and as an image address, never as HTML.
let tabsDrawn = '';
function drawTabs(tabs, here) {
  const box = $('tabs');
  const now = tabs.length > 1 ? JSON.stringify([here && here.id, tabs.map((t) => [t.id, t.title, t.url, t.favIconUrl])]) : '';
  if (now === tabsDrawn) return;
  tabsDrawn = now;
  const focused = box.contains(document.activeElement) ? document.activeElement.dataset.tab : '';
  box.textContent = '';
  box.hidden = !now;
  $('siteFor').hidden = !now;
  if (!now) return;
  for (const t of tabs) {
    const site = hostOf(t.url).replace(/^www\./, '') || 'no page', title = (t.title || site).replace(/\s+/g, ' ').slice(0, 200), on = !!here && t.id === here.id;
    const b = el('button', 'tab');
    b.type = 'button';
    b.dataset.tab = t.id;
    if (on) b.setAttribute('aria-current', 'true');
    b.title = title + '\n' + site + (on ? '\nAxon works in this tab' : '\nShow this tab');
    b.setAttribute('aria-label', title + ', ' + site + (on ? ', Axon works in this tab' : ''));
    const icon = el('span', 'tab-icon', (site[0] || '?').toUpperCase());
    if (/^(https:|data:image\/)/.test(t.favIconUrl || '')) {
      const im = new Image();
      im.alt = ''; im.referrerPolicy = 'no-referrer';
      im.onload = () => icon.replaceChildren(im);
      im.src = t.favIconUrl;
    }
    b.append(icon, el('span', 'tab-title', title), el('span', 'tab-site', site));
    // This click also lets Chrome open the panel in that tab, which it does for no other reason than a click.
    b.addEventListener('click', () => {
      try { chrome.sidePanel.open({ tabId: t.id }).catch(() => {}); } catch (e) { /* not in this window */ }
      chrome.tabs.update(t.id, { active: true }).catch(() => {});
      chrome.windows.update(t.windowId, { focused: true }).catch(() => {});
    });
    box.appendChild(b);
    if (focused === String(t.id)) b.focus();
  }
  const cur = box.querySelector('[aria-current]');
  if (cur) box.scrollTop = Math.max(0, cur.offsetTop - box.clientHeight + cur.offsetHeight);
}
let siteRun = 0, shownOrigin = '';
async function refreshSite() {
  const run = ++siteRun;
  let t = null;
  try { t = await activeTab(); } catch (e) { /* ignore */ }
  const tabs = boundTabId ? (await Promise.all(ownTabs.map((id) => chrome.tabs.get(id).catch(() => null)))).filter(Boolean) : [];
  const o = t && t.url && actable(t.url) ? new URL(t.url).origin : '', level = o ? await levelFor(o) : 'off';
  if (run !== siteRun) return;
  drawTabs(tabs, t);
  shownOrigin = o;
  const sel = $('level');
  sel.title = 'Axon permission on ' + (o || 'this site');
  sel.setAttribute('aria-label', sel.title);
  if (!o) {
    $('origin').textContent = t && t.url ? 'not available here' : 'no page';
    $('origin').title = '';
    sel.value = 'off'; sel.disabled = true;
    $('sens').hidden = true;
    return;
  }
  $('origin').textContent = tabs.length > 1 ? hostOf(o) : o; $('origin').title = o;
  sel.disabled = false;
  sel.value = level;
  $('sens').hidden = !sensitiveUrl(t.url);
}
$('level').addEventListener('change', async () => {
  if (!shownOrigin) return;               // the site that stands beside it, whatever tab is in front by now
  try { await saveLevel(shownOrigin, $('level').value); } catch (e) { addStep('The permission could not be saved: ' + (e && e.message ? e.message : e)); }
});
$('notifyDone').addEventListener('change', () => { store.set({ notifyDone: $('notifyDone').checked }).catch(() => {}); });
$('newSites').addEventListener('change', () => { store.set({ newSites: $('newSites').value }).then(refreshSite).catch(() => {}); });
chrome.storage.onChanged.addListener((ch, area) => {
  if (area !== 'local') return;
  if (ch.newSites) $('newSites').value = ch.newSites.newValue === 'full' ? 'full' : 'ask';
  if (ch.siteLevels || ch.newSites) refreshSite().catch(() => {});
});
chrome.tabs.onActivated.addListener(() => refreshSite().catch(() => {}));
chrome.tabs.onUpdated.addListener((id, info) => { if (info.url || info.status === 'complete' || ownTabs.includes(id)) refreshSite().catch(() => {}); });
chrome.windows.onFocusChanged.addListener(() => refreshSite().catch(() => {}));

// ---------- activity log ----------
let log = [];
let logSeq = 0;
function fmtTime(t) { try { return new Date(t).toLocaleTimeString(); } catch (e) { return ''; } }
function renderLog() {
  const list = $('logList');
  list.textContent = '';
  $('actCount').textContent = log.length ? '(' + log.length + ')' : '';
  for (const e of log.slice(-60)) {
    const d = el('div', 'logent' + (e.ok ? '' : ' bad'));
    d.appendChild(document.createTextNode(fmtTime(e.t) + ' ' + e.action + (e.summary ? ' ' + e.summary : '') + (e.origin ? ' @ ' + e.origin : '') + ' ' + (e.ok ? 'ok' : 'ERR ' + (e.err || '')) + ' ' + e.ms + 'ms'));
    if (e.warn && e.warn.length) {
      d.appendChild(document.createTextNode(' '));
      const c = el('span', 'chip warn', 'injection?');
      c.title = e.warn.join(' | ').slice(0, 500);
      d.appendChild(c);
    }
    if (e.undoable && !e.undone) {
      const b = el('button', 'ghost', 'Undo');
      b.addEventListener('click', async () => {
        b.disabled = true;
        try {
          const out = await rpc('undo', { tabId: e.tabId, frames: e.frames });
          e.undone = true;
          addStep('undo: ' + (out || 'nothing to undo'));
        } catch (er) { addStep('undo failed: ' + (er && er.message ? er.message : er)); }
        persistLog(); renderLog();
      });
      d.appendChild(b);
    }
    list.appendChild(d);
  }
}
function persistLog() { store.set({ actionLog: log.slice(-200) }).catch(() => {}); }
chrome.storage.onChanged.addListener((ch, area) => {
  if (area === 'local' && ch.actionLog) { log = Array.isArray(ch.actionLog.newValue) ? ch.actionLog.newValue : []; renderLog(); }
});
$('clearLog').addEventListener('click', () => { log = []; persistLog(); renderLog(); });
async function exportLog() {
  const text = JSON.stringify(log, null, 2);
  const blob = new Blob([text], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const name = 'axon-activity-' + new Date().toISOString().replace(/[:.]/g, '-') + '.json';
  let done = false;
  try {
    if (chrome.downloads && chrome.downloads.download) {
      await new Promise((res, rej) => chrome.downloads.download({ url, filename: name, saveAs: false }, (id) => (chrome.runtime.lastError || id == null) ? rej(new Error('download failed')) : res(id)));
      done = true;
    }
  } catch (e) { /* fall back */ }
  if (!done) { const a = document.createElement('a'); a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove(); }
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
$('exportLog').addEventListener('click', () => { exportLog().catch(() => {}); });

// ---------- cards ----------
const openCards = new Set();
// build(card, finish) populates the card. finish(value) resolves it. Resolves `cancelValue` on stop/timeout.
function askCard({ label, cls, cancelValue = null, timeoutMs = 300000, build, ctx }) {
  return new Promise((resolve) => {
    const card = el('div', 'confirm' + (cls ? ' ' + cls : ''));
    card.setAttribute('role', 'alertdialog');
    card.setAttribute('aria-label', label);
    let timer = null;
    const handle = { finish: null, item: (ctx && ctx.item) || null, card };
    const finish = (v) => { clearTimeout(timer); openCards.delete(handle); card.remove(); resolve(v); };
    handle.finish = () => finish(cancelValue);
    openCards.add(handle);
    try { build(card, finish); } catch (e) { finish(cancelValue); return; }
    msgs.appendChild(card);
    scrollDown(true);
    requestAnimationFrame(() => { try { card.scrollIntoView({ block: 'nearest' }); } catch (e) { /* ignore */ } });   // the whole card, not just its top
    timer = setTimeout(() => finish(cancelValue), timeoutMs);
  });
}
function allowDenyRow(card, finish, note) {
  const row = el('div', 'row');
  const allow = el('button', null, 'Allow');
  const deny = el('button', 'ghost', 'Deny');
  allow.addEventListener('click', () => finish(true));
  deny.addEventListener('click', () => finish(false));
  row.append(allow, deny, el('span', 'muted small', note || 'no answer in 5 minutes counts as Deny'));
  card.appendChild(row);
  deny.focus();
}

// ---------- the worker ----------
// The service worker runs what Axon does on the page (sw/executor.js). This panel draws its steps and questions and
// sends the answers back. Without a panel the worker goes on, and its questions wait here for the next one.
let port = null;
let acting = false;               // a command runs in the page now
const rpcs = new Map();           // request id -> {resolve, reject}
let rpcSeq = 0;
const stepEls = new Map();        // command id -> its line in the chat
const workerCards = new Map();    // card id -> close it
function toWorker(message) {
  if (!port) {
    port = chrome.runtime.connect({ name: 'panel:' + panelId });
    port.onMessage.addListener(onWorker);
    port.postMessage({ type: 'shown', on: !document.hidden });
    port.onDisconnect.addListener(() => {                    // the worker was restarted: its questions are gone
      port = null;
      for (const close of Array.from(workerCards.values())) close(false);
      for (const r of rpcs.values()) r.reject(new Error('Axon restarted. Try again.'));
      rpcs.clear();
      setTimeout(() => {
        toWorker({ type: 'connect' });
        if (chatAbort && !mirror) claim(null).catch(() => {});       // the new worker does not know who runs the turn
        if (mirror) setTimeout(() => { if (mirror && !others) takeOver().catch(() => {}); else if (mirror) askState(); }, 3000);
      }, 500);
    });
  }
  port.postMessage(message);
}
function rpc(name, args) {
  return new Promise((resolve, reject) => {
    const id = ++rpcSeq;
    rpcs.set(id, { resolve, reject });
    toWorker({ type: 'rpc', id, name, args });
  });
}
function workerCard({ id, kind, data }) {
  if (workerCards.has(id)) return;
  let tell = true;                // false: the worker closed it, so it wants no answer
  const [build, cls, label, cancelValue] = CARDS[kind](data);
  if (kind === 'approve' || kind === 'question') setWorking('Waiting for your answer');
  askCard({
    label, cls, cancelValue, timeoutMs: 24 * 3600e3,       // the worker counts the time
    build: (card, finish) => { workerCards.set(id, (answer) => { tell = answer !== false; finish(cancelValue); }); build(card, finish); },
  }).then((value) => { workerCards.delete(id); if (tell && port) toWorker({ type: 'card_reply', id, value }); });
}
document.addEventListener('visibilitychange', () => toWorker({ type: 'shown', on: !document.hidden }));
function onWorker(m) {
  if (m.type === 'card') workerCard(m);
  else if (m.type === 'peer') peerWork = peerWork.then(() => onPeer(m)).catch(() => {});
  else if (m.type === 'tabs') { ownTabs = m.own; working = m.working; refreshSite().catch(() => {}); }
  else if (m.type === 'peers') { others = m.n; greet(); }
  else if (m.type === 'lead_gone') peerWork = peerWork.then(takeOver).catch(() => {});
  else if (m.type === 'moved') location.replace(m.path);
  else if (m.type === 'card_close') { const close = workerCards.get(m.id); if (close) close(false); }
  else if (m.type === 'step') {
    const line = stepEls.get(m.key), trace = chatAbort && turnTrace;
    if (line && line.isConnected && line.classList.contains('step')) { line.textContent = m.text; line.title = m.title; }
    else if (trace) stepEls.set(m.key, trace.step(m.key, m.text, m.title));      // in the card of its tool call
    else stepEls.set(m.key, addStep(m.text, m.title));
    acting = !/^[✓✗]/.test(m.text);
  } else if (m.type === 'shot') { if (showShots || !m.annotated) addShotCard({ ...m, after: stepEls.get(m.after) }); }
  else if (m.type === 'warn') addWarnChip(m.snippets);
  else if (m.type === 'working') setWorking(m.label);
  else if (m.type === 'paused') setPaused(m.paused);
  else if (m.type === 'stopped') stopAll(m.pause, true);
  else if (m.type === 'conn') { if (m.on) { if (trusted) setConn(true); } else if (connected) startPolling(); }
  else if (m.type === 'rpc_result') {
    const r = rpcs.get(m.id);
    if (!r) return;
    rpcs.delete(m.id);
    if (m.ok) r.resolve(m.value); else r.reject(new Error(m.error));
  }
}
// The questions of the worker: [build, css class, accessible name, what closing the card means (always the refusal)].
const CARDS = {
  confirm: ({ title, lines, purchase }) => [(card, finish) => {
    card.appendChild(el('div', null, title));
    if (lines && lines.length) { const ul = el('ul'); for (const l of lines) ul.appendChild(el('li', null, l)); card.appendChild(ul); }
    allowDenyRow(card, finish);
  }, purchase ? 'purchase' : '', 'Confirm action', false],
  review: ({ ref, value, origin }) => [(card, finish) => {
    card.appendChild(el('div', null, 'Axon drafted text for ' + ref + ' on ' + origin + '. Edit it if you like, then approve.'));
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('aria-label', 'Drafted text');
    card.appendChild(ta);
    const row = el('div', 'row');
    const ok = el('button', null, 'Approve');
    const edit = el('button', 'ghost', 'Edit');
    const skip = el('button', 'ghost', 'Skip');
    ok.addEventListener('click', () => finish({ skipped: false, value: ta.value, edited: ta.value !== value }));
    edit.addEventListener('click', () => { ta.focus(); ta.select(); });
    skip.addEventListener('click', () => finish({ skipped: true }));
    row.append(ok, edit, skip, el('span', 'muted small', 'auto-skip in 5 min'));
    card.appendChild(row);
    ta.focus();
  }, '', 'Review drafted text', { skipped: true }],
  access: ({ origin, action, once }) => [(card, finish) => {
    card.appendChild(el('div', null, 'Axon wants to ' + action.replace('_', ' ') + ' on ' + origin + '. What may it do on this site?'));
    const row = el('div', 'row');
    for (const [l, text, title] of [['full', 'Full control', 'Read, fill, click and open pages. Payments, deleting and sending still ask.'], ['read', 'Read only', 'Read the page and take screenshots.'], ['off', 'Not allowed', 'Axon does not read or change this site.']]) {
      const b = el('button', l === 'full' ? null : 'ghost', text);
      b.title = title;
      b.addEventListener('click', () => finish(l));
      row.appendChild(b);
    }
    if (once) {
      const b = el('button', 'ghost', 'This time');
      b.title = 'Allow this one action. The next one asks again.';
      b.addEventListener('click', () => finish('once'));
      row.appendChild(b);
    }
    card.append(row, el('div', 'muted small', 'Your choice is remembered, except "This time". You can change it at the top of this panel.'));
  }, '', 'Allow Axon on this site', null],
  show_tab: () => [(card, finish) => {
    card.appendChild(el('div', null, 'Axon needs a picture of its tab, which is not in front. Show it for a moment?'));
    allowDenyRow(card, finish);
  }, '', 'Show this tab', false],
  approve: ({ what, lines, choices }) => [(card, finish) => {
    card.appendChild(el('div', null, 'Axon wants to ' + what));
    if (lines.length) { const ul = el('ul'); for (const l of lines) ul.appendChild(el('li', null, String(l))); card.appendChild(ul); }
    const row = el('div', 'row');
    for (const c of ['Allow', 'Allow for this chat', 'Deny'].filter((x) => choices.includes(x))) {
      const b = el('button', c === 'Allow' ? null : 'ghost', c);
      b.addEventListener('click', () => finish(c));
      row.appendChild(b);
    }
    card.appendChild(row);
  }, '', 'Approve', 'Deny'],
  question: null,       // questionCard below
};

// ---------- stop / pause ----------
function setPaused(v) {
  paused = v;
  $('resume').hidden = !v;
  $('pausedBar').hidden = !v;
  $('stopAll').hidden = v;
}
// Stop ends this tab's Axon: its turn, its cards and the action that is running in the page, before its next step.
// Other tabs go on; "Stop Axon in all tabs" is a menu entry of its own. `fromWorker`: it has done its part already.
function stopAll(pause, fromWorker) {
  if (pause !== false) setPaused(true);   // the composer's Stop only ends this turn; the header Stop also pauses
  try { if (chatAbort) chatAbort.abort(); } catch (e) { /* ignore */ }
  // First the worker (so the action reports "stopped by user"), then the cards.
  if (!fromWorker) toWorker({ type: 'stop', pause: pause !== false, chat_id: curChat ? curChat.id : '' });
  for (const h of Array.from(openCards)) { try { h.finish(); } catch (e) { /* ignore */ } }
  if (mirror) endMirror({ text: 'stopped' });
}
function stopEverywhere() {
  setPaused(true);
  stopAll(true, true);
  toWorker({ type: 'stop_all' });
}
$('stopAll').addEventListener('click', stopAll);
function resume() { setPaused(false); toWorker({ type: 'resume' }); }
$('resume').addEventListener('click', () => { resume(); addStep('resumed'); });
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape' || e.isComposing) return;
  if (!$('settings').hidden) { toggleSettings(false); return; }
  if (POPS.some((id) => !$(id).hidden)) { closePops(); return; }
  if (!$('historyView').hidden) { $('historyView').hidden = true; updateEmpty(); return; }
  if (chatAbort) stopAll(false);                  // like the Stop button of the message box: the next message goes on
  else if (acting && !paused) stopAll();          // commands from a terminal: only a pause holds back the next one
});
// ---------- screenshot cards and annotated action shots (UI only, never sent to the server) ----------
function hostOf(u) { const x = parseUrl(u); return x ? x.host : ''; }
const shotCards = []; // cards that still hold an image, oldest first
const MAX_SHOT_IMGS = 24;
function dlName() { return 'axon-shot-' + new Date().toISOString().replace(/[:.]/g, '-') + '.png'; }
function downloadSrc(src) {
  if (!src) return;
  const a = document.createElement('a'); a.href = src; a.download = dlName(); document.body.appendChild(a); a.click(); a.remove();
}
let lightbox = null;
function closeLightbox() {
  if (!lightbox) return;
  const { root, opener, onKey } = lightbox;
  document.removeEventListener('keydown', onKey, true);
  root.remove();
  lightbox = null;
  try { if (opener && opener.isConnected) opener.focus(); } catch (e) { /* ignore */ }
}
function openLightbox(src, caption, opener) {
  if (!src) return;
  closeLightbox();
  const root = el('div', 'ax-lb');
  root.setAttribute('role', 'dialog'); root.setAttribute('aria-modal', 'true'); root.setAttribute('aria-label', caption || 'Screenshot');
  const img = el('img', 'ax-lb-img'); img.src = src; img.alt = caption || 'Screenshot';
  img.addEventListener('click', (e) => e.stopPropagation());
  const bar = el('div', 'ax-lb-bar');
  bar.addEventListener('click', (e) => e.stopPropagation());
  bar.appendChild(el('span', 'ax-lb-cap', caption || ''));
  const dl = el('button', 'ax-lb-btn', 'Download'); dl.type = 'button';
  dl.addEventListener('click', () => downloadSrc(src));
  const cl = el('button', 'ax-lb-btn', 'Close'); cl.type = 'button'; cl.setAttribute('aria-label', 'Close screenshot');
  cl.addEventListener('click', closeLightbox);
  bar.append(dl, cl);
  root.append(img, bar);
  root.addEventListener('click', closeLightbox);
  const onKey = (e) => {
    if (e.key === 'Escape') { e.stopImmediatePropagation(); e.preventDefault(); closeLightbox(); }
    else if (e.key === 'Tab') {
      e.preventDefault();
      const f = [dl, cl]; const i = f.indexOf(document.activeElement);
      f[(i + (e.shiftKey ? -1 : 1) + f.length) % f.length].focus();
    }
  };
  document.addEventListener('keydown', onKey, true);
  document.body.appendChild(root);
  lightbox = { root, opener, onKey };
  cl.focus();
}
function addShotCard({ src, w, h, host, label, caption, after, annotated, persist }) {
  const card = el('div', 'ax-shot' + (annotated ? ' ax-shot-ann' : ''));
  card.appendChild(el('div', 'ax-shot-label', label || 'Screenshot'));
  const btn = el('button', 'ax-shot-open'); btn.type = 'button';
  const cap = caption || ('Screenshot · ' + (host || 'page') + ' · ' + w + '×' + h);
  btn.setAttribute('aria-label', 'Open screenshot larger: ' + cap);
  const img = el('img', 'ax-shot-img'); img.alt = cap; img.src = src; img.decoding = 'async';
  btn.appendChild(img);
  btn.addEventListener('click', () => openLightbox(img.getAttribute('src'), cap, btn));
  card.appendChild(btn);
  const row = el('div', 'ax-shot-row');
  row.appendChild(el('span', 'ax-shot-cap', cap));
  const dl = el('button', 'ax-shot-dl', '↓'); dl.type = 'button'; dl.title = 'Download'; dl.setAttribute('aria-label', 'Download screenshot');
  dl.addEventListener('click', () => downloadSrc(img.getAttribute('src')));
  row.appendChild(dl);
  card.appendChild(row);
  if (after && after.isConnected) after.after(card); else if (lastFold && lastFold.body.isConnected && !chatAbort) lastFold.body.appendChild(card); else msgs.appendChild(card);
  shotCards.push({ card, img, dl });
  while (shotCards.length > MAX_SHOT_IMGS) {
    const o = shotCards.shift();
    o.img.removeAttribute('src'); o.card.classList.add('ax-shot-gone'); o.dl.disabled = true;
    o.card.querySelector('.ax-shot-open').disabled = true;
  }
  if (!replaying) recMsg('step', '[screenshot]');
  if (!replaying && src && String(src).startsWith('data:image/')) recEvent({ type: 'axon_image', dataUrl: src, caption: cap, kind: annotated ? 'action' : 'screenshot' });
  if (!replaying && persist !== false && keeps() && curChat && src && String(src).startsWith('data:image/')) {
    // keep the picture with the chat on disk, so it is there when the panel is reopened
    api('/browser/chats/' + encodeURIComponent(curChat.id) + '/asset', { method: 'POST', body: JSON.stringify({ kind: annotated ? 'action' : 'screenshot', caption: cap, data_url: src, ts: Date.now() }) }).catch(() => {});
  }
  try { if (!replaying && window.AxonPanel && src) window.AxonPanel.frames.push({ kind: annotated ? 'action' : 'screenshot', dataUrl: src, caption: cap, ts: Date.now() }); } catch (e) { /* ignore */ }
  scrollDown();
  return card;
}

// ---------- settings: show shots ----------
let shotsBox = null;
let syncObserveSel = () => {};
function syncShotsBox() { if (shotsBox) shotsBox.checked = showShots; syncObserveSel(); }
(function initShotsSetting() {
  const anchor = $('approval') && $('approval').closest('label');
  if (!anchor) return;
  const lab = el('label', 'switch');
  shotsBox = document.createElement('input'); shotsBox.type = 'checkbox'; shotsBox.id = 'showShots'; shotsBox.checked = true;
  shotsBox.addEventListener('change', () => { showShots = shotsBox.checked; store.set({ showShots }).catch(() => {}); });
  lab.append(shotsBox, document.createTextNode(' Show screenshots of what Axon does'));
  anchor.after(lab);
  // Page context: the main cost lever. Axon reads the page when the model asks (like Claude in Chrome).
  const ctxLab = el('label', null, 'Page context sent with each message');
  const sel = document.createElement('select'); sel.id = 'observeMode'; sel.setAttribute('aria-label', 'Page context');
  for (const [v, t] of [['light', 'Light: tab title and URL only (cheapest)'], ['full', 'Full: fields, text and a screenshot every time (costly)'], ['off', 'Off: nothing, only what you type']]) {
    const o = document.createElement('option'); o.value = v; o.textContent = t; sel.appendChild(o);
  }
  sel.value = observeMode;
  sel.addEventListener('change', () => { observeMode = sel.value; store.set({ observeMode }).catch(() => {}); });
  ctxLab.appendChild(sel);
  lab.after(ctxLab);
  syncObserveSel = () => { sel.value = observeMode; };
})();

// ---------- questions from the model ----------
// A card in the chat with the options (single or multiple choice) and a box for the user's own words; Skip dismisses.
CARDS.question = ({ q, index, total }) => [(card, finish) => {
      card.appendChild(el('div', 'q-head', (q.header ? q.header + ' · ' : '') + (total > 1 ? index + '/' + total + ' · ' : '') + 'Axon asks'));
      card.appendChild(el('div', 'q-text', q.question));
      const picked = new Set();
      const own = document.createElement('input');
      own.type = 'text'; own.className = 'q-own'; own.setAttribute('aria-label', 'Your answer');
      own.placeholder = (q.options || []).length ? 'Or type your own answer…' : 'Type your answer…';
      const submit = () => { const t = own.value.trim(); const out = [...picked]; if (t) out.push(t); if (!out.length) { own.focus(); return; } finish(out); };
      if ((q.options || []).length) {
        const list = el('div', 'q-opts');
        for (const o of q.options) {
          const b = el('button', 'q-opt ghost'); b.type = 'button';
          b.appendChild(el('span', 'q-label', o.label));
          if (o.description) b.appendChild(el('span', 'q-desc muted small', o.description));
          b.addEventListener('click', () => {
            if (q.multiSelect) { if (picked.has(o.label)) picked.delete(o.label); else picked.add(o.label); b.classList.toggle('on', picked.has(o.label)); }
            else finish([o.label]);
          });
          list.appendChild(b);
        }
        card.appendChild(list);
      }
      own.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
      card.appendChild(own);
      const row = el('div', 'row');
      const send = el('button', null, q.multiSelect || !(q.options || []).length ? 'Answer' : 'Send my answer'); send.type = 'button';
      send.addEventListener('click', submit);
      const skip = el('button', 'ghost', 'Skip'); skip.type = 'button';
      skip.addEventListener('click', () => finish(null));
      row.append(send, skip);
      card.appendChild(row);
      setTimeout(() => { try { (q.options || []).length ? card.querySelector('.q-opt').focus() : own.focus(); } catch (e) { /* ignore */ } }, 30);
  }, 'question', 'Axon asks', null];

window.addEventListener('pagehide', () => {
  if (cfg.token && !mirror) api('/browser/panel_closed', { method: 'POST', keepalive: true, body: JSON.stringify({ panel: panelId, page: pageId }) }).catch(() => {});
});

// ---------- automatic connection (no token to paste) ----------
const NATIVE_HOST = 'ai.axon.browser';
function nativeAsk(cmd, reconnect) {
  return new Promise((res) => {
    try {
      chrome.runtime.sendNativeMessage(NATIVE_HOST, { cmd, reconnect: !!reconnect, port: Number((parseUrl(base()) || {}).port) || 80 }, (r) => {
        if (chrome.runtime.lastError) res({ ok: false, missing: true, error: String(chrome.runtime.lastError.message || 'native host missing') });
        else res(r || { ok: false, error: 'no answer' });
      });
    } catch (e) { res({ ok: false, missing: true, error: String(e) }); }
  });
}
let connecting = null;
let hinted = false;
let codeCard = null;          // the open question for a pairing code
let codeSkipped = false;      // the user closed it: do not ask again until something changes
function hint(text) { if (!hinted) { hinted = true; addStep(text); } }
async function pairWith(token) {
  cfg.token = token;
  trusted = !!(await axonPing(base(), token)).ours;
  if (trusted) { hinted = false; await store.set({ token }); }
  return trusted;
}
// Start Axon if needed and make sure it is ours. Chrome hands the token over through the launcher that
// `axon browser install` registered (only this extension may talk to it). Without the launcher the user types a code
// from the terminal, once.
function ensureConnected() {
  if (connecting) return connecting;
  connecting = (async () => {
    const reconnect = askedReconnect;
    askedReconnect = false;         // used up now, so that a later stop is not undone
    trusted = false;
    setConn(false, stopped ? 'stopped' : 'connecting…');
    let p = await axonPing(base(), cfg.token);
    if (p.ours) { trusted = true; return true; }
    const n = await nativeAsk('pair', reconnect);   // starts Axon when it is not running, unless it was stopped by hand
    if (n.ok && n.token && await pairWith(n.token)) return true;
    p = await axonPing(base(), cfg.token);
    if (p.ours) { trusted = true; return true; }
    stopped = !p.up && !!n.stopped;
    if (stopped) {
      setConn(false, 'stopped');
      hint('Axon was stopped. Press Reconnect to start it again, or run `axon browser` in a terminal.');
      return false;
    }
    if (!p.up) {
      setConn(false, 'Axon not running');
      hint(n.missing ? 'Axon is not running, and ' + BROWSER + ' cannot start it yet. Run `axon browser install` once in a terminal, or start `axon browser`. This panel then connects by itself.'
        : 'Axon is not running and could not be started (' + (n.error || 'no reason given') + '). Start `axon browser` in a terminal; this panel then connects by itself.');
      return false;
    }
    if (p.old) {
      setConn(false, 'older Axon running');
      hint('An older Axon is still running. Run `axon browser stop` in a terminal; this panel then connects by itself.');
      return false;
    }
    return askCode();
  })().finally(() => { connecting = null; });
  return connecting;
}
async function askCode() {
  setConn(false, 'not paired');
  if (codeSkipped) return false;
  const answer = await askCard({
    label: 'Connect to Axon', cancelValue: null, timeoutMs: 24 * 3600e3,
    build: (card, finish) => {
      codeCard = finish;
      card.appendChild(el('div', null, 'Connect this panel to Axon. Run `axon browser pair` in a terminal and type the code here.'));
      const code = document.createElement('input');
      code.type = 'text'; code.autocomplete = 'off'; code.spellcheck = false; code.maxLength = 12; code.placeholder = 'XXXX-XXXX';
      code.setAttribute('aria-label', 'Pairing code');
      const msg = el('div', 'muted small', 'A code works once, for 5 minutes.');
      msg.setAttribute('role', 'status');
      const row = el('div', 'row');
      const go = el('button', null, 'Connect'), later = el('button', 'ghost', 'Not now');
      const send = async () => {
        if (!code.value.trim()) { code.focus(); return; }
        go.disabled = true;
        let j = {};
        try { j = await (await fetch(base() + '/browser/pair', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: code.value }) })).json(); } catch (e) { j = { error: 'Axon did not answer. Try again.' }; }
        go.disabled = false;
        if (j.token) finish(j.token); else { msg.textContent = j.error || 'That did not work. Try again.'; code.select(); }
      };
      go.addEventListener('click', send);
      code.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); send(); } });
      later.addEventListener('click', () => finish(null));
      row.append(go, later);
      card.append(code, row, msg);
    },
  });
  codeCard = null;
  if (answer) return pairWith(answer);
  codeSkipped = true;
  addStep('Not connected. To try again, reopen this panel or press Save in Settings.');
  return false;
}
// Paired in another panel: use the same token here.
chrome.storage.onChanged.addListener((ch, area) => {
  const t = area === 'local' && ch.token && ch.token.newValue;
  if (!t || t === cfg.token) return;
  if (codeCard) codeCard(t); else { cfg.token = t; codeSkipped = false; startPolling(); }
});

// ---------- connection ----------
// The panel pairs and starts Axon when needed; the worker does the polling with the same token.
let connectRun = 0;
function startPolling() {
  const run = ++connectRun;
  (async () => {
    const ok = await ensureConnected();
    if (run !== connectRun) return;
    if (ok) {
      try { if ((await api('/browser/health')).ok) { setConn(true); hinted = false; toWorker({ type: 'connect' }); return; } } catch (e) { /* try again */ }
      setConn(false);
    }
    await sleep(3000);
    if (run === connectRun) startPolling();
  })().catch(() => {});
}
window.addEventListener('unhandledrejection', (e) => { e.preventDefault(); });

(async () => {
  await migrate();
  await loadCfg();
  const v = await store.get(['actionLog', 'chats']);
  if (Array.isArray(v.actionLog)) { log = v.actionLog.slice(-200); logSeq = log.reduce((m, e) => Math.max(m, e.id || 0), 0); renderLog(); }
  if (Array.isArray(v.chats)) chats = v.chats.slice(0, MAX_CHATS);
  updateEmpty();
  await refreshSite().catch(() => {});
  toWorker({ type: 'connect' });
  startPolling();
})().catch(() => {});


// ---------- public API for features.js (shortcuts, schedule, recording, replay) ----------
window.AxonPanel = {
  frames: [],
  turnEnd: [],
  insertText(text, opts) {
    const ta = $('prompt');
    if (!ta) return;
    const t = String(text == null ? '' : text);
    ta.value = opts && opts.replace ? t : (ta.value && !/\s$/.test(ta.value) ? ta.value + ' ' : ta.value) + t;
    ta.focus();
    ta.dispatchEvent(new Event('input', { bubbles: true }));
  },
  send(prompt) {
    if (chatAbort) return false;
    $('prompt').value = String(prompt || '');
    sendPrompt().catch(() => {});
    return true;
  },
  isBusy() { return !!chatAbort; },
  clearFrames() { this.frames.length = 0; },
  activeTab() { return activeTab(); },
  api(path, opts) { return api(path, opts); },
  addNote(text) { addStep(String(text)); },
  onTurnEnd(cb) { if (typeof cb === 'function') this.turnEnd.push(cb); },
};
try { window.dispatchEvent(new Event('axon-panel-ready')); } catch (e) { /* ignore */ }
