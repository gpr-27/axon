// Axon in Chrome: the page that opens once, right after the extension was added. It says whether Axon answers and opens the panel.
'use strict';
const el = (id) => document.getElementById(id);
const HOME = 'https://github.com/gpr-27/axon#readme';
let tab = null;
el('title').textContent = document.title = 'Axon is in ' + BROWSER;
async function connect() {
  el('again').hidden = el('get').hidden = true;
  el('state').textContent = 'Connecting to Axon on this computer…';
  const { serverUrl } = await chrome.storage.local.get('serverUrl');
  const n = await nativeAsk('pair', serverUrl || DEFAULT_URL, { reconnect: true });
  if (n.ok && n.token) await chrome.storage.local.set({ token: n.token });
  const ok = !!n.ok;
  el('open').hidden = el('tips').hidden = !ok;
  el('again').hidden = ok;
  el('get').hidden = !n.missing;
  el('title').textContent = ok ? 'Axon is ready in ' + BROWSER : 'One step is left';
  el('state').textContent = ok ? 'It opens beside the page you are on, reads it, and works in it with you.'
    : BROWSER + (n.missing ? ' cannot start Axon yet.' : ' could not start Axon (' + (n.error || 'no reason given') + ').') + ' Run axon chrome in a terminal, then press Try again.';
}
// Chrome hides the icon of a new extension behind the puzzle piece until the person pins it.
async function pinned() {
  let on = false;
  try { on = (await chrome.action.getUserSettings()).isOnToolbar; } catch (e) { /* this browser does not say */ }
  el('pin').firstChild.replaceChildren(icon(on ? 'check' : 'puzzle', 18));
  el('pinText').textContent = on ? 'The Axon icon is at the top right of ' + BROWSER + '. A click on it opens Axon on any page.'
    : 'Keep its icon in view: press the puzzle piece at the top right of ' + BROWSER + ', then the pin beside Axon.';
  if (!on) setTimeout(pinned, 1500);
}
el('open').addEventListener('click', () => { chrome.sidePanel.open({ tabId: tab.id }).catch(() => {}); });
el('again').addEventListener('click', connect);
el('get').addEventListener('click', () => { chrome.tabs.create({ url: HOME }); });
(async () => {
  tab = await chrome.tabs.getCurrent();
  chrome.sidePanel.setOptions({ tabId: tab.id, path: 'sidepanel.html?tab=' + tab.id, enabled: true }).catch(() => {});
  const key = ((await chrome.commands.getAll()).find((c) => c.name === '_execute_action') || {}).shortcut;
  el('keys').textContent = 'On the keyboard: ' + key;
  el('keysTip').hidden = !key;
  pinned();
  connect();
})();
