
// ---------- page key ----------
let PAGE_KEY = '';
function pageKeySet(k) { PAGE_KEY = k; try { localStorage.setItem('axon-page-key', k); } catch (e) { /* storage may be blocked: it lasts until the page is reloaded */ } }
function pageKey() { try { return localStorage.getItem('axon-page-key') || PAGE_KEY; } catch (e) { return PAGE_KEY; } }   // read each time: signing out elsewhere replaces it in every tab
{ const m = /^#k=([0-9a-f]{64})$/.exec(location.hash); if (m) { pageKeySet(m[1]); history.replaceState(null, '', location.pathname); } }
// An address that cannot carry a header (event streams, pictures, downloads) has the key as ?k=
function keyed(u) { return typeof u === 'string' && u.startsWith('/api/') && !/[?&]k=/.test(u) ? u + (u.includes('?') ? '&' : '?') + 'k=' + encodeURIComponent(pageKey()) : u; }
{
  const plainFetch = window.fetch;
  window.fetch = function (u, o) {
    if (typeof u !== 'string' || !u.startsWith('/api/')) return plainFetch.call(window, u, o);
    const opts = Object.assign({}, o); opts.headers = Object.assign({}, opts.headers, { 'X-Axon-Key': pageKey() });
    return plainFetch.call(window, u, opts);
  };
  const PlainES = window.EventSource;
  if (PlainES) window.EventSource = class extends PlainES { constructor(u, o) { super(keyed(u), o); } };
}
// ---------- what this phone may do (this computer may do everything) ----------
function phoneMay(cap) { const d = state.info && state.info.device; return !d || d.caps.includes(cap); }
function phoneRights() {
  const d = state.info && state.info.device; if (!d) return;
  for (const c of ['chat', 'approve', 'files', 'control']) document.documentElement.classList.toggle('no-' + c, !d.caps.includes(c));
  // The message box offers "! shell", which the server refuses from a phone without control.
  const plain = () => { const t = document.querySelectorAll('.composer textarea'); if (!phoneMay('control')) for (const x of t) if (x.placeholder.includes('! shell')) x.placeholder = 'Message Axon   (/ commands, @ files)'; };
  plain(); new MutationObserver(plain).observe(document.body, { childList: true, subtree: true });
}
function onPhone() { return location.protocol === 'https:'; }      // phones get https only, the page on this computer is http
const PHONE_ONLY_HERE = 'This phone may not do that. It can be allowed on the computer: More, then Open on your phone.';
