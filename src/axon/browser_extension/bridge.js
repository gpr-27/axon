// Who is listening on Axon's port? Shared by the panel and the service worker.
// Any program on this computer could answer there, so the token is sent only after the other side has proved that it
// knows the token already: it answers a random number with a code that can only be made with the token.
'use strict';
// The browser this runs in, for words that name it and for its own pages.
const BROWSER = /\bEdg\//.test(navigator.userAgent) ? 'Edge' : navigator.brave ? 'Brave' : 'Chrome';
const browserPage = (path) => (BROWSER === 'Edge' ? 'edge' : BROWSER === 'Brave' ? 'brave' : 'chrome') + '://' + path;
// The version in the folder this extension was loaded from. It is newer than the one that runs after an update of Axon,
// until the extension is loaded again.
async function diskVersion() {
  try { return String((await (await fetch(chrome.runtime.getURL('manifest.json'), { cache: 'no-store' })).json()).version); } catch (e) { return ''; }
}
function newer(a, b) {
  const x = String(a).split('.').map(Number), y = String(b).split('.').map(Number);
  for (let i = 0; i < 3; i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0);
  return false;
}
const DEFAULT_URL = 'http://127.0.0.1:8799';
const AXON_PAGE = 'https://github.com/gpr-27/axon#readme';
// Chrome hands this to the launcher that `axon chrome` registered; only this extension may talk to it. 'pair' starts Axon when
// it does not run and brings its token, 'hello' only says that this version is here.
function nativeAsk(cmd, base, more) {
  return new Promise((res) => {
    try {
      const port = Number(new URL(base).port) || 80;
      chrome.runtime.sendNativeMessage('ai.axon.browser', { cmd, port, version: chrome.runtime.getManifest().version, ...more }, (r) => {
        if (chrome.runtime.lastError) res({ ok: false, missing: true, error: String(chrome.runtime.lastError.message || 'native host missing') });
        else res(r || { ok: false, error: 'no answer' });
      });
    } catch (e) { res({ ok: false, missing: true, error: String(e) }); }
  });
}
async function axonPing(base, token) {
  const nonce = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('');
  let j;
  try { j = await (await fetch(base + '/browser/ping?nonce=' + nonce, { cache: 'no-store' })).json(); } catch (e) { return { up: false }; }
  if (!j || !j.axon) return { up: false };
  if (!j.proof) return { up: true, old: true };          // an Axon from before this check
  if (!token) return { up: true, ours: false };
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey('raw', enc.encode(token), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const mac = new Uint8Array(await crypto.subtle.sign('HMAC', key, enc.encode('axon-bridge:' + nonce)));
  return { up: true, ours: Array.from(mac, (b) => b.toString(16).padStart(2, '0')).join('') === j.proof };
}
