// Who is listening on Axon's port? Shared by the panel and the service worker.
// Any program on this computer could answer there, so the token is sent only after the other side has proved that it
// knows the token already: it answers a random number with a code that can only be made with the token.
'use strict';
// The browser this runs in, for words that name it and for its own pages.
const BROWSER = /\bEdg\//.test(navigator.userAgent) ? 'Edge' : navigator.brave ? 'Brave' : 'Chrome';
const browserPage = (path) => (BROWSER === 'Edge' ? 'edge' : BROWSER === 'Brave' ? 'brave' : 'chrome') + '://' + path;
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
