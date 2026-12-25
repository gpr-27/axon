// Site permission levels and what a page address allows. Used by the service worker (which enforces them) and the
// side panel (which shows and changes them).
'use strict';
const store = {
  get: (k) => new Promise((res) => { try { chrome.storage.local.get(k, (v) => res(v || {})); } catch (e) { res({}); } }),
  set: (o) => new Promise((res) => { try { chrome.storage.local.set(o, () => res()); } catch (e) { res(); } }),
  remove: (k) => new Promise((res) => { try { chrome.storage.local.remove(k, () => res()); } catch (e) { res(); } }),
};
// ---------- permission levels ----------
const RANK = { off: 0, read: 1, fill: 2, full: 3 };
const NEEDED = {
  tabs: null, close: null, history: null, ask: null, approve: null, active_tab: null,
  read: 'read', extract: 'read', debug: 'read', screenshot: 'read', wait: 'read', scroll: 'read', hover: 'read', video: 'read',
  fill: 'fill', upload: 'fill', type: 'fill', key: 'fill', undo: 'fill', highlight_clear: 'fill',
  click: 'full', click_at: 'full', drag: 'full', navigate: 'full',
};
const MANUAL_ACTIONS = new Set(['fill', 'click', 'click_at', 'type', 'key', 'upload', 'navigate', 'drag', 'close']);
const RISKY_ACTIONS = new Set(['click', 'click_at', 'drag', 'navigate']); // always ask on sensitive sites
const PURCHASE_RE = /(place|complete|confirm) (order|purchase|payment)|buy now|pay now|create account|sign up|trade|wire transfer/i;

// Built-in sensitive-site heuristics: banks, payments, brokerages, crypto exchanges, tax and health portals.
const SENS_HOST = /(^|\.)(chase|bankofamerica|wellsfargo|citi|citibank|capitalone|usbank|pnc|tdbank|hsbc|barclays|santander|ally|discover|americanexpress|amex|schwab|fidelity|vanguard|etrade|robinhood|merrilledge|interactivebrokers|tdameritrade|paypal|venmo|stripe|squareup|wise|revolut|payoneer|coinbase|binance|kraken|gemini|bitstamp|kucoin|bybit|okx|zerodha|icicibank|hdfcbank|sbi|axisbank|mychart|irs|hmrc|medicare|healthcare|ssa)\./i;
const SENS_HOST2 = /(^|[.-])(bank|banking|netbanking|onlinebanking|ebanking|payments?|brokerage|trading|exchange|wallet|taxes)([.-]|$)|\.bank$|incometax|efile|patientportal|myhealth/i;
function sensitiveUrl(url) {
  const u = parseUrl(url);
  if (!u) return false;
  return SENS_HOST.test(u.hostname + '.') || SENS_HOST2.test(u.hostname)
    || /\/(checkout|payment|billing|wire|trade)/i.test(u.pathname + u.search);
}

const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
async function siteLevels() { const v = await store.get('siteLevels'); return v.siteLevels && typeof v.siteLevels === 'object' ? v.siteLevels : {}; }
// The level of a site: what the user chose for it, else 'ask' (one question, the answer is saved). The setting "New
// sites" can give ordinary sites full control instead; banks, payments and similar sites ask in any case. Risky clicks,
// uploads and purchases still always ask.
async function levelFor(origin, once) {
  const v = await store.get(['siteLevels', 'newSites']);
  const saved = v.siteLevels && typeof v.siteLevels === 'object' ? v.siteLevels : {};
  if (own(saved, origin) && own(RANK, saved[origin])) return saved[origin];
  if (once && once.has(origin)) return 'full';   // "This time": for the command that asked, never saved
  if (own(saved, origin) && saved[origin] === 'ask') return 'ask';
  return v.newSites === 'full' && !sensitiveUrl(origin) ? 'full' : 'ask';
}
async function mayRead(url) { const u = parseUrl(url); return !!u && RANK[await levelFor(u.origin)] >= RANK.read; }
async function saveLevel(origin, level) {
  const sl = await siteLevels();
  sl[origin] = level;
  await store.set({ siteLevels: sl });
}
async function migrate() {
  const v = await store.get(['allowedOrigins', 'siteLevels']);
  if (Array.isArray(v.allowedOrigins)) {
    const sl = v.siteLevels && typeof v.siteLevels === 'object' ? v.siteLevels : {};
    for (const o of v.allowedOrigins) if (!own(sl, o)) sl[o] = 'full';
    await store.set({ siteLevels: sl });
    await store.remove('allowedOrigins');
  }
}

const BLANK = /^(|about:blank|chrome:\/\/newtab\/?|chrome:\/\/new-tab-page\/?|edge:\/\/newtab\/?)$/;
function isBlank(url) { return BLANK.test(url || ''); }
function parseUrl(url) { try { return new URL(url); } catch (e) { return null; } }
function actable(url) {
  const u = parseUrl(url);
  if (!u || (u.protocol !== 'http:' && u.protocol !== 'https:')) return false;
  if (u.hostname === 'chromewebstore.google.com' || (u.hostname === 'microsoftedge.microsoft.com' && u.pathname.startsWith('/addons'))) return false;
  if (u.hostname === 'chrome.google.com' && u.pathname.startsWith('/webstore')) return false;
  return true;
}
async function activeTabOf(boundTabId) {
  if (boundTabId) { try { return await chrome.tabs.get(boundTabId); } catch (e) { return null; } }
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  const t = tabs[0] || null;
  // In the real side panel the active tab is the page. If this panel was opened as a normal tab (testing), act on
  // the most recently used other tab instead of on the panel itself.
  if (t && t.url && t.url.startsWith(chrome.runtime.getURL(''))) {
    const all = (await chrome.tabs.query({ currentWindow: true })).filter((x) => x.id !== t.id && x.url && actable(x.url));
    all.sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0));
    if (all[0]) return all[0];
  }
  return t;
}
function str(v) {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  try { return JSON.stringify(v); } catch (e) { return String(v); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function blobToDataUrl(blob) {
  return new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(String(fr.result)); fr.onerror = () => rej(new Error('read failed')); fr.readAsDataURL(blob); });
}
