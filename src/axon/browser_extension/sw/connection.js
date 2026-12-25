// The worker's side of the bridge: one long poll for the commands of every tab that has had an Axon, one executor per
// tab, and a port to each open side panel. Closing a panel changes nothing here; closing its tab does.
'use strict';
const WORKER_ID = 'sw-' + Math.random().toString(36).slice(2) + Date.now().toString(36);   // a restarted worker is a new one
const POLL_ALARM = 'axon-poll';
const panels = new Map();          // panel id -> {id, executor, ports, tab, own, working, openers, lost, closing, lead, note} (see "the tabs of a chat")
let link = null;                   // {base, token} of the program that has proved it is the Axon we are paired with
let poll = null;                   // AbortController of the running poll loop
let linkUp = null;

let proving = null;                // one proof at a time, whoever asks for it
function connect() { return (proving = proving || prove().finally(() => { proving = null; })); }
async function prove() {
  const c = await store.get(['serverUrl', 'token']);
  const base = (c.serverUrl || 'http://127.0.0.1:8799').replace(/\/+$/, '');
  if (!c.token) return false;
  if (link && link.base === base && link.token === c.token) return true;
  link = null;
  if ((await axonPing(base, c.token)).ours) link = { base, token: c.token };
  return !!link;
}
// A panel that opens, or one lost poll, makes Axon prove itself again. What is running meanwhile waits for that.
async function bridgeApi(path, opts = {}) {
  if (!link && !(await connect())) throw new Error('Axon is not connected');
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
  if (cmd.type === 'news') { const p = panels.get(cmd.panel); if (p) (cmd.kind === 'turn_over' ? tellDone(p, cmd) : tellWaiting(p)); return; }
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
// To every page of this panel but `except`. True when the person can see one of them.
function toPanel(panel, message, except) {
  let seen = false;
  for (const port of panel.ports) {
    if (port === except) continue;
    try { port.postMessage(message); seen = seen || !!port.shown; } catch (e) { panel.ports.delete(port); }
  }
  return seen;
}
function savePanels() {
  const all = [...panels.values()].filter((p) => p.tab != null).map((p) => [p.id, { own: [...p.own], working: p.working, openers: [...p.openers] }]);
  chrome.storage.session.set({ axonPanels: Object.fromEntries(all) }).catch(() => {});
}
// `saved`: its tabs, as an earlier worker left them.
function panelFor(id, saved) {
  let panel = panels.get(id);
  if (panel) {
    if (saved) { for (const t of saved.own) panel.own.add(t); panel.working = saved.working; for (const [t, from] of saved.openers) panel.openers.set(t, from); }
    return panel;
  }
  const tab = /^tab\d+$/.test(id) ? Number(id.slice(3)) : null;
  panel = { id, ports: new Set(), tab, own: new Set(saved ? saved.own : tab == null ? [] : [tab]), working: saved ? saved.working : tab, openers: new Map(saved ? saved.openers : []), lost: false, closing: null, lead: null, note: '', executor: null };
  panel.executor = makeExecutor(id, tab, {
    api: bridgeApi,
    journal: writeJournal,
    send: (message) => { if (message.type === 'card_close' && !panel.executor.openCards.size) clearWaiting(panel); return toPanel(panel, message); },
    waiting: () => tellWaiting(panel),
    openers: panel.openers,
    owns: (id) => tab == null || panel.own.has(id),
    own: (id, work) => takeTab(panel, id, work),
    work: (id) => workIn(panel, id),
    working: () => panel.working,
    lost: () => { const l = panel.lost; panel.lost = false; return l; },
    closing: (id) => { panel.closing = id; },
    // Why this Axon may not close a tab ('' when it may): only the ones it opened, and never its last one.
    keep: (id) => (tab == null || !panel.own.has(id) ? 'Axon closes only tabs that this chat opened, and this is not one of them'
      : id === tab ? 'this chat was started in that tab' : panel.own.size === 1 ? 'it is the last tab of this chat, which would end with it' : ''),
    homeOf: (id) => { const o = ownerOf(id); return o ? o.tab : id; },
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
// ---------- the tabs of a chat ----------
// A chat owns the tab it was started in (`tab`, which also names it) and every tab it opened (`own`). They share one
// conversation, and commands that name no tab go to `working`: the one it opened or navigated last. No other Axon acts
// in them. When the first tab is closed the chat lives on in the others; it ends with the last one.
function ownerOf(tabId) { for (const p of panels.values()) if (p.own.has(tabId)) return p; return null; }
function tellTabs(panel) { savePanels(); toPanel(panel, { type: 'tabs', own: [...panel.own], working: panel.working }); }
function takeTab(panel, tabId, work) {
  if (panel.tab == null) return;
  const old = ownerOf(tabId);
  if (old !== panel) {
    if (old) dropPanel(old.id);                   // the person opened Axon in the new tab a moment before it was taken
    panel.own.add(tabId);
    enableTab(tabId);
  }
  if (work) workIn(panel, tabId); else tellTabs(panel);
}
function workIn(panel, tabId) {
  panel.lost = false;
  if (!panel.own.has(tabId) || panel.working === tabId) return;
  panel.working = tabId;
  panel.executor.moveTurnOverlay(tabId);
  tellTabs(panel);
}
async function tabGone(tabId) {
  await restored;
  const panel = ownerOf(tabId);
  if (panel && panel.own.size === 1) {
    dropPanel(panel.id);
    chrome.storage.session.remove('tabChat:' + panel.tab).catch(() => {});
    tellBridgeTabClosed(panel.tab);
  } else if (panel) {
    panel.own.delete(tabId);
    const running = panel.executor.current;
    if (running && running.ctx && running.ctx.tabId === tabId) running.stop('the tab was closed');
    if (panel.working === tabId) { workIn(panel, panel.own.has(panel.tab) ? panel.tab : [...panel.own].pop()); panel.lost = panel.closing !== tabId; }
    tellTabs(panel);
  }
  each((ex) => ex.tabRemoved(tabId));
}
// Can the person see this panel now: it is open, and its window is the one in front?
async function inFront(panel) {
  const open = [...panel.ports].filter((p) => p.shown);
  if (!open.length) return false;
  if (panel.working == null) return true;
  const w = await chrome.tabs.get(panel.working).then((t) => chrome.windows.get(t.windowId)).catch(() => null);
  return !w || !!w.focused;
}
async function notify(panel, kind, badge, message, contextMessage, priority) {
  if (await inFront(panel)) return;
  const tab = panel.working;
  try {
    chrome.action.setBadgeText({ text: badge });
    panel.note = 'axon-' + kind + ':' + (tab == null ? '' : tab);
    chrome.notifications.create(panel.note, {
      type: 'basic', iconUrl: chrome.runtime.getURL('icons/icon128.png'), title: 'Axon in ' + BROWSER, message, contextMessage, priority, silent: true,
    }, () => void chrome.runtime.lastError);
  } catch (e) { /* notifications unavailable */ }
}
// A question that nobody can see (no panel is open, its tab or its window is not in front): it waits, and the browser says so.
function tellWaiting(panel) { return notify(panel, 'wait', '?', 'Axon is waiting for your answer.', 'Click to open the Axon panel.', 2); }
// A task that took a while is over, and nobody was looking.
const LONG_TASK = 30;              // seconds
async function tellDone(panel, { ok, seconds, about }) {
  if (seconds < LONG_TASK || (await store.get('notifyDone')).notifyDone === false) return;
  const took = seconds < 60 ? seconds + ' seconds' : Math.round(seconds / 60) + ' min';
  await notify(panel, 'done', ok ? '✓' : '!', (ok ? 'Done: ' : 'Stopped with an error: ') + (about || 'your task'), 'After ' + took + '. Click to open the chat.', 1);
}
function clearWaiting(panel) {
  if (!panel.note) return;
  try { chrome.action.setBadgeText({ text: '' }); chrome.notifications.clear(panel.note, () => void chrome.runtime.lastError); } catch (e) { /* no badge */ }
  panel.note = '';
}
// The person came back to a window: what its panel shows needs no notice any more.
chrome.windows.onFocusChanged.addListener(() => { for (const p of panels.values()) if (p.note) inFront(p).then((yes) => { if (yes) clearWaiting(p); }); });
// `from`: the page of the panel that has stopped its part already.
function stopPanel(panel, pause, chatId, from) {
  panel.executor.stop(pause, chatId);
  toPanel(panel, { type: 'stopped', pause }, from);
}

const RPC = {
  async screenshot(ex, a) {
    const ctx = { warn: [], origin: '', tabId: null, user: true };      // the user pressed the button: that is the permission
    const out = JSON.parse(await ex.actions.screenshot({ tab_id: a.tabId, format: 'jpeg', max_width: 1280, quality: 0.8, quiet: true }, ctx));
    return { ...out, origin: ctx.origin };
  },
  undo: (ex, a) => ex.undoFrames(a.tabId, a.frames),
  ensureRead: (ex, a) => ex.ensureLevel(a.origin, 'read', 'read', false),
  // One page of the panel runs a turn, the others show it: null when another one has it. `front`: the tab the person is
  // looking at while sending; if it is one of this chat, the work goes on there.
  claim(ex, a, panel, port) {
    if (panel.lead && panel.lead !== port) return null;
    panel.lead = port;
    if (a.front != null) { panel.lost = false; workIn(panel, a.front); }
    return { tabId: panel.working };
  },
};
function onPanelMessage(panel, port, m) {
  const ex = panel.executor;
  if (m.type === 'card_reply') { for (const h of Array.from(ex.openCards)) if (h.id === m.id) h.answer(m.value); }
  else if (m.type === 'stop') stopPanel(panel, m.pause !== false, m.chat_id, port);
  else if (m.type === 'stop_all') {
    for (const p of panels.values()) stopPanel(p, true, '', port);
    bridgeApi('/browser/cancel', { method: 'POST', body: JSON.stringify({ all: true }) }).catch(() => {});
  } else if (m.type === 'resume') ex.resume();
  else if (m.type === 'connect') { link = null; repoll(); }
  else if (m.type === 'peer') toPanel(panel, m, port);              // from one page of the panel to the others
  else if (m.type === 'release') { if (panel.lead === port) panel.lead = null; }
  else if (m.type === 'shown') { port.shown = m.on; if (m.on) clearWaiting(panel); }
  else if (m.type === 'turn') { if (m.on && m.tabId != null) ex.startTurnOverlay(m.tabId); else ex.endTurnOverlay(); }
  else if (m.type === 'rpc' && Object.prototype.hasOwnProperty.call(RPC, m.name)) {
    const answer = (more) => { try { port.postMessage({ type: 'rpc_result', id: m.id, ...more }); } catch (e) { /* the panel closed */ } };
    Promise.resolve(RPC[m.name](ex, m.args || {}, panel, port)).then((value) => answer({ ok: true, value }), (e) => answer({ ok: false, error: String((e && e.message) || e) }));
  }
}
chrome.runtime.onConnect.addListener((port) => {
  // Only the side panel page may answer Axon's questions; a script in a web page can open a port too.
  const id = port.name.startsWith('panel:') ? port.name.slice(6) : '';
  const from = String((port.sender && port.sender.url) || '');
  if (!id || port.sender.id !== chrome.runtime.id || !from.startsWith(chrome.runtime.getURL('sidepanel.html'))) return;
  let panel = null, gone = false;
  const attached = restored.then(() => { if (!gone) panel = attach(port, id); });
  port.onDisconnect.addListener(() => {
    gone = true;
    if (!panel) return;
    panel.ports.delete(port);
    if (panel.lead === port) { panel.lead = null; toPanel(panel, { type: 'lead_gone' }); }
    tellPeers(panel);
    if (panel.tab == null && !panel.ports.size) dropPanel(id);
  });
  port.onMessage.addListener((m) => { if (m && m.type) attached.then(() => { if (panel) onPanelMessage(panel, port, m); }); });
});
function tellPeers(panel) { toPanel(panel, { type: 'peers', n: panel.ports.size - 1 }); }
function attach(port, id) {
  const home = Number(id.slice(3)), owner = id.startsWith('tab') && !panels.has(id) ? ownerOf(home) : null;
  if (owner) { port.postMessage({ type: 'moved', path: panelPath(home) }); return null; }     // that tab belongs to a chat
  const panel = panelFor(id);
  panel.ports.add(port);
  port.postMessage({ type: 'tabs', own: [...panel.own], working: panel.working });
  tellPeers(panel);
  panel.executor.ready.then(() => {
    port.postMessage({ type: 'paused', paused: panel.executor.paused });
    for (const h of panel.executor.openCards) port.postMessage(h.message);       // what waited while no panel was open
    if (linkUp !== null) port.postMessage({ type: 'conn', on: linkUp });
  }).catch(() => {});
  if (!poll) repoll();
  return panel;
}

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
chrome.tabs.onRemoved.addListener((id) => { tabGone(id).catch(() => {}); });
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
  const panel = panels.get(m.panel) || (sender.tab && ownerOf(sender.tab.id));
  if (panel) stopPanel(panel, true, '', null);
});
chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name === POLL_ALARM && !poll && panels.size) repoll(); });
// What an earlier worker knew. Whatever asks who owns a tab waits for this.
const restored = chrome.storage.session.get('axonPanels').then((v) => { for (const [id, saved] of Object.entries(v.axonPanels || {})) panelFor(id, saved); }).catch(() => {});
