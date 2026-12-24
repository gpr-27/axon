// The worker's side of the bridge: one long poll for the commands of every tab that has had an Axon, one executor per
// tab, and a port to each open side panel. Closing a panel changes nothing here; closing its tab does.
'use strict';
const WORKER_ID = 'sw-' + Math.random().toString(36).slice(2) + Date.now().toString(36);   // a restarted worker is a new one
const POLL_ALARM = 'axon-poll';
const panels = new Map();          // panel id -> {executor, ports, tab}
let link = null;                   // {base, token} of the program that has proved it is the Axon we are paired with
let poll = null;                   // AbortController of the running poll loop
let linkUp = null;

async function connect() {
  const c = await store.get(['serverUrl', 'token']);
  const base = (c.serverUrl || 'http://127.0.0.1:8799').replace(/\/+$/, '');
  if (!c.token) return false;
  if (link && link.base === base && link.token === c.token) return true;
  link = null;
  if ((await axonPing(base, c.token)).ours) link = { base, token: c.token };
  return !!link;
}
function bridgeApi(path, opts = {}) {
  if (!link) return Promise.reject(new Error('Axon is not connected'));
  return fetch(link.base + path, {
    ...opts,
    headers: { 'Authorization': 'Bearer ' + link.token, 'Content-Type': 'application/json', ...(opts.headers || {}) },
  });
}

// ---------- the command journal: a command that changed something is never run a second time ----------
// Kept in session storage, so it survives a restart of this worker.
let journalWrites = Promise.resolve();
async function readJournal() { await journalWrites; return (await chrome.storage.session.get('journal')).journal || {}; }
function writeJournal(id, record) {
  journalWrites = journalWrites.then(async () => {
    const all = (await chrome.storage.session.get('journal')).journal || {};
    delete all[id];
    all[id] = record;
    const ids = Object.keys(all);
    for (const old of ids.slice(0, Math.max(0, ids.length - 200))) delete all[old];
    await chrome.storage.session.set({ journal: all });
  }).catch(() => {});
  return journalWrites;
}
const UNKNOWN = 'Unknown result: the action was started and may have happened (the extension restarted). Check the page with BrowserRead before you try again.';
function report(id, rec) {
  const done = rec.state === 'done';
  return bridgeApi('/browser/result', { method: 'POST', body: JSON.stringify({ id, ok: done && rec.ok, result: (done && rec.result) || '', error: done ? rec.error : UNKNOWN }) }).catch(() => {});
}
let recovered = false;             // once per worker: what an earlier worker started and never finished
async function recover() {
  if (recovered) return;
  recovered = true;
  for (const [id, rec] of Object.entries(await readJournal())) {
    if (rec.state !== 'started') continue;
    await writeJournal(id, { state: 'done', ok: false, result: '', error: UNKNOWN });
    await report(id, { state: 'started' });
  }
}
async function receive(cmd) {
  if (cmd.type === 'cancel') { for (const p of panels.values()) p.executor.dropCommands(cmd.ids || []); return; }
  if (!cmd.id || !cmd.action || !cmd.owner) return;
  const panel = panelFor(cmd.owner);
  await panel.executor.ready;
  if (panel.executor.holding.has(cmd.id)) return;
  const seen = (await readJournal())[cmd.id];
  if (seen) await report(cmd.id, seen);
  else panel.executor.enqueue(cmd);
}

// ---------- panels ----------
function toPanel(panel, message) {
  let sent = false;
  for (const port of panel.ports) { try { port.postMessage(message); sent = true; } catch (e) { panel.ports.delete(port); } }
  return sent;
}
function savePanels() {
  chrome.storage.session.set({ axonPanels: [...panels].filter(([, p]) => p.tab != null).map(([id]) => id) }).catch(() => {});
}
function panelFor(id) {
  let panel = panels.get(id);
  if (panel) return panel;
  const tab = /^tab\d+$/.test(id) ? Number(id.slice(3)) : null;
  panel = { ports: new Set(), tab, executor: null };
  panel.executor = makeExecutor(id, tab, {
    api: bridgeApi,
    journal: writeJournal,
    send: (message) => toPanel(panel, message),
    waiting: () => tellWaiting(tab),
  });
  panels.set(id, panel);
  savePanels();
  chrome.alarms.create(POLL_ALARM, { periodInMinutes: 0.5 });
  repoll();
  return panel;
}
function dropPanel(id) {
  const panel = panels.get(id);
  if (!panel) return;
  panels.delete(id);
  const running = panel.executor.current;
  if (running) running.stop('the tab was closed');
  for (const h of Array.from(panel.executor.openCards)) h.finish();
  panel.executor.endTurnOverlay();
  savePanels();
  repoll();
}
// A question with no panel to show it in: the command waits, and Chrome says so.
function tellWaiting(tab) {
  try {
    chrome.action.setBadgeText({ text: '?' });
    chrome.notifications.create('axon-wait:' + (tab == null ? '' : tab), {
      type: 'basic', iconUrl: chrome.runtime.getURL('icons/icon128.png'), title: 'Axon in Chrome',
      message: 'Axon is waiting for your answer.', contextMessage: 'Click to open the Axon panel.', priority: 2,
    }, () => void chrome.runtime.lastError);
  } catch (e) { /* notifications unavailable */ }
}
function stopPanel(panel, pause, chatId, fromPanel) {
  panel.executor.stop(pause, chatId);
  if (!fromPanel) toPanel(panel, { type: 'stopped', pause });
}

const RPC = {
  async screenshot(ex) {
    const ctx = { warn: [], origin: '', tabId: null, user: true };      // the user pressed the button: that is the permission
    const out = JSON.parse(await ex.actions.screenshot({ format: 'jpeg', max_width: 1280, quality: 0.8, quiet: true }, ctx));
    return { ...out, origin: ctx.origin };
  },
  undo: (ex, a) => ex.undoFrames(a.tabId, a.frames),
  ensureRead: (ex, a) => ex.ensureLevel(a.origin, 'read', 'read', false),
};
function onPanelMessage(panel, port, m) {
  const ex = panel.executor;
  if (m.type === 'card_reply') { for (const h of Array.from(ex.openCards)) if (h.id === m.id) h.answer(m.value); }
  else if (m.type === 'stop') stopPanel(panel, m.pause !== false, m.chat_id, true);
  else if (m.type === 'stop_all') {
    for (const p of panels.values()) stopPanel(p, true, '', p === panel);
    bridgeApi('/browser/cancel', { method: 'POST', body: JSON.stringify({ all: true }) }).catch(() => {});
  } else if (m.type === 'resume') ex.resume();
  else if (m.type === 'connect') { link = null; repoll(); }
  else if (m.type === 'turn') { if (m.on && m.tabId != null) ex.startTurnOverlay(m.tabId); else ex.endTurnOverlay(); }
  else if (m.type === 'rpc' && Object.prototype.hasOwnProperty.call(RPC, m.name)) {
    const answer = (more) => { try { port.postMessage({ type: 'rpc_result', id: m.id, ...more }); } catch (e) { /* the panel closed */ } };
    Promise.resolve(RPC[m.name](ex, m.args || {})).then((value) => answer({ ok: true, value }), (e) => answer({ ok: false, error: String((e && e.message) || e) }));
  }
}
chrome.runtime.onConnect.addListener((port) => {
  // Only the side panel page may answer Axon's questions; a script in a web page can open a port too.
  const id = port.name.startsWith('panel:') ? port.name.slice(6) : '';
  const from = String((port.sender && port.sender.url) || '');
  if (!id || port.sender.id !== chrome.runtime.id || !from.startsWith(chrome.runtime.getURL('sidepanel.html'))) return;
  const panel = panelFor(id);
  panel.ports.add(port);
  port.onDisconnect.addListener(() => {
    panel.ports.delete(port);
    if (panel.tab == null && !panel.ports.size) dropPanel(id);
  });
  port.onMessage.addListener((m) => { if (m && m.type) onPanelMessage(panel, port, m); });
  try { chrome.action.setBadgeText({ text: '' }); chrome.notifications.clear('axon-wait:' + panel.tab, () => void chrome.runtime.lastError); } catch (e) { /* no badge */ }
  panel.executor.ready.then(() => {
    port.postMessage({ type: 'paused', paused: panel.executor.paused });
    for (const h of panel.executor.openCards) port.postMessage(h.message);       // what waited while no panel was open
    if (linkUp !== null) port.postMessage({ type: 'conn', on: linkUp });
  }).catch(() => {});
  if (!poll) repoll();
});

// ---------- the poll loop ----------
function tellConn(on) {
  if (on === linkUp) return;
  linkUp = on;
  for (const p of panels.values()) toPanel(p, { type: 'conn', on });
}
function repoll() {
  if (poll) poll.abort();
  const ctl = new AbortController();
  poll = ctl;
  pollLoop(ctl).catch(() => {}).finally(() => { if (poll === ctl) poll = null; });
}
async function pollLoop(ctl) {
  // Each round calls Chrome (storage), which also keeps this worker awake: a round is at most 25 s.
  while (!ctl.signal.aborted && panels.size) {
    try {
      if (!(await connect())) { tellConn(false); await sleep(2000); continue; }
      await recover();
      const have = [];
      for (const p of panels.values()) have.push(...p.executor.holding);
      const r = await bridgeApi('/browser/poll', { method: 'POST', body: JSON.stringify({ panels: [...panels.keys()], page: WORKER_ID, proto: 2, have }), signal: ctl.signal });
      if (r.status === 204) { tellConn(true); continue; }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      tellConn(true);
      await receive(await r.json());
    } catch (e) {
      if (ctl.signal.aborted) return;
      link = null;                      // whatever answers next has to prove itself first
      tellConn(false);
      await sleep(2000);
    }
  }
}

// ---------- the browser ----------
const each = (fn) => { for (const p of panels.values()) fn(p.executor); };
chrome.webNavigation.onCreatedNavigationTarget.addListener((d) => each((ex) => ex.navTarget(d)));
chrome.tabs.onCreated.addListener((t) => each((ex) => ex.tabCreated(t)));
chrome.tabs.onRemoved.addListener((id) => { dropPanel('tab' + id); each((ex) => ex.tabRemoved(id)); });
chrome.tabs.onActivated.addListener((i) => each((ex) => ex.tabActivated(i.tabId)));
chrome.tabs.onUpdated.addListener((id, info) => { if (info.status === 'complete') each((ex) => ex.tabLoaded(id)); });
chrome.storage.onChanged.addListener((ch, area) => {
  if (area !== 'local') return;
  if (ch.siteLevels) each((ex) => ex.levelsChanged(ch.siteLevels.newValue || {}));      // answered in a panel or in its menu
  if ((ch.serverUrl || ch.token) && panels.size) { link = null; repoll(); }
});
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m || sender.id !== chrome.runtime.id) return;
  // A hidden page waits here, where Chrome does not slow the timers down (content.js sleep).
  if (m.type === 'axon-wait') { setTimeout(() => reply(true), Math.min(Number(m.ms) || 0, 25000)); return true; }
  if (m.type !== 'axon-stop') return;
  // The Stop button in a page: it is for the Axon that put it there, else for the Axon of that tab.
  const panel = panels.get(m.panel || (sender.tab && 'tab' + sender.tab.id));
  if (panel) stopPanel(panel, true, '', false);
});
chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name === POLL_ALARM && !poll && panels.size) repoll(); });
chrome.storage.session.get('axonPanels').then((v) => { for (const id of v.axonPanels || []) panelFor(id); }).catch(() => {});
