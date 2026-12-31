// Axon in Chrome service worker. Keep it restart-safe: all listeners are registered at top level and all state lives in storage.
importScripts('bridge.js', 'sw/policy.js', 'sw/executor.js', 'sw/connection.js');
const FILL_PROMPT = 'Fill every field on this page using my saved details and stop before submitting.';
const TASK_PREFIX = 'axon-task:';
const NOTE_ID = 'axon-run';
let lastWindowId = null;
// The token and the saved levels are for Axon's own pages, not for the scripts it puts into web pages.
try { chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' }).catch(() => {}); } catch (e) { /* ignore */ }

// ---------- one Axon per tab ----------
// There is no global panel. Every tab gets its own panel page (sidepanel.html?tab=<id>): its own chat, bound to that
// tab. Clicking the Axon icon (or Cmd+E, or the right-click menu) on a tab opens that tab's Axon; switching to
// another tab shows that tab's own Axon, not a shared one that follows you around. A tab that a chat opened belongs to
// that chat (sw/connection.js): its panel is a second page of the same one (?tab=<the chat's first tab>&at=<this tab>).
// Chrome opens a panel only on a click, so a new tab shows it after a click on the icon or on the tab in the panel.
function panelPath(tabId) {
  const owner = ownerOf(tabId);
  return 'sidepanel.html?tab=' + (owner && owner.tab !== tabId ? owner.tab + '&at=' + tabId : tabId);
}
async function enableTab(tabId) {
  if (tabId == null || tabId < 0) return;
  await restored;
  try { chrome.sidePanel.setOptions({ tabId, path: panelPath(tabId), enabled: true }).catch(() => {}); } catch (e) { /* ignore */ }
}
function enableAllTabs() {
  try { chrome.tabs.query({}).then((tabs) => tabs.forEach((t) => enableTab(t.id))).catch(() => {}); } catch (e) { /* ignore */ }
}
function enablePanel() {
  try {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
    chrome.sidePanel.setOptions({ enabled: false }).catch(() => {});      // nothing global
  } catch (e) { /* ignore */ }
  enableAllTabs();
}
// An Axon whose last tab was closed must stop: its running turn is cancelled and what was waiting on it fails now, not after a timeout.
async function tellBridgeTabClosed(tabId) {
  try {
    const c = await chrome.storage.local.get(['serverUrl', 'token']);
    const base = (c.serverUrl || DEFAULT_URL).replace(/\/+$/, '');
    if (!c.token || !(await axonPing(base, c.token)).ours) return;
    await fetch(base + '/browser/panel_closed', {
      method: 'POST', headers: { 'Authorization': 'Bearer ' + c.token, 'Content-Type': 'application/json' }, body: JSON.stringify({ panel: 'tab' + tabId }),
    });
  } catch (e) { /* the bridge is not running: nothing to clean up */ }
}
let lastTabId = null;
try {
  chrome.tabs.onCreated.addListener((t) => enableTab(t.id));
  chrome.tabs.onActivated.addListener((i) => { lastTabId = i.tabId; enableTab(i.tabId); });
  chrome.tabs.onUpdated.addListener((id, change) => { if (change.status === 'loading' || change.url) enableTab(id); });
} catch (e) { /* ignore */ }

// ---------- context menu ----------
function buildMenus() {
  try {
    chrome.contextMenus.removeAll(() => {
      void chrome.runtime.lastError;
      chrome.contextMenus.create({ id: 'axon-ask', title: 'Ask Axon about “%s”', contexts: ['selection'] }, () => void chrome.runtime.lastError);
      chrome.contextMenus.create({ id: 'axon-fill', title: 'Fill this form with Axon', contexts: ['page', 'editable'] }, () => void chrome.runtime.lastError);
    });
  } catch (e) { /* contextMenus unavailable */ }
}

function hostOf(url) { try { return new URL(url).host; } catch (e) { return 'this page'; } }

try {
  chrome.contextMenus.onClicked.addListener((info, tab) => {
    // Open first, synchronously, so the user gesture is still alive.
    try {
      if (tab && tab.id != null) { enableTab(tab.id); chrome.sidePanel.open({ tabId: tab.id }).catch(() => {}); }
    } catch (e) { /* ignore */ }
    let text = '';
    if (info.menuItemId === 'axon-ask') {
      const sel = String(info.selectionText || '').slice(0, 4000);
      text = 'About this selected text from ' + hostOf(info.pageUrl || (tab && tab.url) || '') + ':\n"""' + sel + '"""\n\n';
    } else if (info.menuItemId === 'axon-fill') {
      text = FILL_PROMPT;
    } else { return; }
    chrome.storage.session.set({ pendingInsert: { type: 'insert', text, ts: Date.now() } }).catch(() => {});
  });
} catch (e) { /* ignore */ }

// ---------- scheduled tasks ----------
function parseHM(s) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(s || ''));
  return m ? [Math.min(23, +m[1]), Math.min(59, +m[2])] : [9, 0];
}

// Returns the next fire time (ms) strictly after `from`, or null.
function computeNext(t, from) {
  if (t.kind === 'once') return t.at && t.at > from ? t.at : null;
  if (t.kind === 'interval') return from + Math.max(15, Number(t.every) || 15) * 60000;
  const [h, mi] = parseHM(t.time);
  const days = t.kind === 'weekly' ? (t.days && t.days.length ? t.days : [1, 2, 3, 4, 5]) : [0, 1, 2, 3, 4, 5, 6];
  for (let i = 0; i < 9; i++) {
    const d = new Date(from);
    d.setDate(d.getDate() + i);
    d.setHours(h, mi, 0, 0);
    if (d.getTime() > from && days.includes(d.getDay())) return d.getTime();
  }
  return null;
}

async function getTasks() {
  const o = await chrome.storage.local.get('scheduledTasks');
  return Array.isArray(o.scheduledTasks) ? o.scheduledTasks : [];
}

let syncing = Promise.resolve();
function syncAlarms() {
  syncing = syncing.then(doSync).catch(() => {});
  return syncing;
}
async function doSync() {
  if (!chrome.alarms) return;
  const tasks = await getTasks();
  const alarms = await chrome.alarms.getAll();
  const byName = new Map(alarms.map((a) => [a.name, a]));
  const now = Date.now();
  let changed = false;
  const wanted = new Set();
  for (const t of tasks) {
    const name = TASK_PREFIX + t.id;
    if (!t.enabled) {
      if (t.nextRun != null) { t.nextRun = null; changed = true; }
      continue;
    }
    if (!t.nextRun || (t.nextRun <= now - 60000 && t.kind !== 'once')) {
      // recurring runs missed while Chrome was closed are skipped; one-time runs still fire
      t.nextRun = computeNext(t, now);
      changed = true;
    }
    if (t.nextRun == null) continue;
    wanted.add(name);
    const ex = byName.get(name);
    if (!ex || Math.abs(ex.scheduledTime - t.nextRun) > 1000) await chrome.alarms.create(name, { when: Math.max(t.nextRun, now + 1000) });
  }
  for (const a of alarms) if (a.name.startsWith(TASK_PREFIX) && !wanted.has(a.name)) await chrome.alarms.clear(a.name);
  if (changed) await chrome.storage.local.set({ scheduledTasks: tasks });
}

async function onTaskAlarm(alarm) {
  const id = alarm.name.slice(TASK_PREFIX.length);
  const tasks = await getTasks();
  const t = tasks.find((x) => x.id === id);
  if (!t || !t.enabled) return;
  try { const w = await chrome.windows.getLastFocused(); if (w && w.id != null) lastWindowId = w.id; } catch (e) { /* ignore */ }
  await chrome.storage.local.set({ pendingRun: { id: id + ':' + Date.now(), taskId: id, name: t.name, prompt: t.prompt, ts: Date.now() } });
  if (t.kind === 'once') { t.enabled = false; t.nextRun = null; } else { t.nextRun = computeNext(t, Date.now() + 1000); }
  await chrome.storage.local.set({ scheduledTasks: tasks });
  try { await chrome.action.setBadgeBackgroundColor({ color: '#4FE3C4' }); await chrome.action.setBadgeText({ text: '1' }); } catch (e) { /* ignore */ }
  try {
    chrome.notifications.create(NOTE_ID, {
      type: 'basic',
      iconUrl: chrome.runtime.getURL('icons/icon128.png'),
      title: 'Axon in ' + BROWSER,
      message: 'Axon: ' + t.name + ' is ready to run',
      contextMessage: 'Click to open the Axon panel. It runs after a 3 second countdown.',
      priority: 1
    }, () => void chrome.runtime.lastError);
  } catch (e) { /* notifications unavailable */ }
}

try {
  chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name.startsWith(TASK_PREFIX)) onTaskAlarm(alarm).catch(() => {}); });
} catch (e) { /* ignore */ }

try {
  chrome.notifications.onClicked.addListener((id) => {
    const about = /^axon-(?:wait|done):(\d+)$/.exec(id), tab = about && Number(about[1]);
    if (tab) {
      chrome.sidePanel.open({ tabId: tab }).catch(() => {});       // first: Chrome opens it only inside the click
      chrome.tabs.update(tab, { active: true }).then((t) => chrome.windows.update(t.windowId, { focused: true })).catch(() => {});
      chrome.notifications.clear(id, () => void chrome.runtime.lastError);
      return;
    }
    if (id !== NOTE_ID) return;
    try { chrome.notifications.clear(id); } catch (e) { /* ignore */ }
    // Called inside the click handler so the side panel is allowed to open.
    chrome.tabs.query({ active: true, lastFocusedWindow: true }).then((t) => { if (t[0]) { enableTab(t[0].id); return chrome.sidePanel.open({ tabId: t[0].id }); } }).catch(() => {});
  });
} catch (e) { /* ignore */ }

function clearBadge() { try { chrome.action.setBadgeText({ text: '' }); } catch (e) { /* ignore */ } }

chrome.storage.onChanged.addListener((ch, area) => {
  if (area === 'local' && ch.scheduledTasks) syncAlarms();
  if (area === 'local' && ch.pendingRun && !ch.pendingRun.newValue) clearBadge();
});

// A due task is offered to every open panel. The first one to claim it here gets it, and it can be started once: this
// worker answers one question at a time. A claim of a panel that is closed again no longer counts.
let claims = Promise.resolve();
async function claimRun(id, url, start) {
  const { runClaim: c } = await chrome.storage.session.get('runClaim');
  if (c && c.id === id) {
    if (c.started) return false;
    if (c.url !== url && (await chrome.runtime.getContexts({})).some((x) => x.documentUrl === c.url)) return false;
  }
  await chrome.storage.session.set({ runClaim: { id, url, started: !!start } });
  return true;
}
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (m && m.type === 'axon-schedule-sync') syncAlarms();
  if (m && m.type === 'axon-claim-run' && sender.id === chrome.runtime.id && String(sender.url).startsWith(chrome.runtime.getURL(''))) {
    claims = claims.then(() => claimRun(String(m.id), sender.url, m.start)).then(reply, () => reply(false));
    return true;
  }
  return false;
});

// ---------- added, and updated ----------
// Axon renews the folder that Chrome loaded this from (`axon chrome` made it). The new version is taken over while no chat is
// open in any tab; with one open, the panel offers it. An extension from the Chrome Web Store is updated by Chrome.
const UPDATE_ALARM = 'axon-update';
async function takeUpdate() {
  await restored;
  const mine = chrome.runtime.getManifest();
  if (!panels.size && !mine.update_url && newer(await diskVersion(), mine.version)) chrome.runtime.reload();
}
try {
  chrome.alarms.get(UPDATE_ALARM).then((a) => { if (!a) chrome.alarms.create(UPDATE_ALARM, { periodInMinutes: 30 }); }).catch(() => {});
  chrome.alarms.onAlarm.addListener((a) => { if (a.name === UPDATE_ALARM) takeUpdate().catch(() => {}); });
} catch (e) { /* ignore */ }

chrome.runtime.onInstalled.addListener((d) => {
  enablePanel(); buildMenus(); syncAlarms();
  if (d.reason === 'install') chrome.tabs.create({ url: 'welcome.html' }).catch(() => {});       // it connects, which tells `axon chrome`
  else nativeAsk('hello', DEFAULT_URL);
});
chrome.runtime.onStartup.addListener(() => { enablePanel(); syncAlarms(); });
enablePanel();
syncAlarms();
