"""Pages and page code for signing in and for phones: the page key, the pairing page, the signed-out page, the app
manifest, and the "Open on your phone" dialog with the list of paired phones.

:func:`public` is everything the server gives to somebody who is not signed in. Keep it free of anything about this
computer, its project or its user.
"""
from __future__ import annotations

import json
from pathlib import Path

HTML, JS, CSS = "text/html; charset=utf-8", "text/javascript; charset=utf-8", "text/css; charset=utf-8"

# ─── before sign-in ─────────────────────────────────────────────────────────

_SHELL = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>{title}</title>
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<link rel="manifest" href="/static/manifest.webmanifest">
<link rel="stylesheet" href="/static/signin.css">
{script}</head><body><main>
{body}
</main></body></html>
"""

_PAIR_FORM = """<form id="pair" novalidate>
<label for="code">Code from the computer</label>
<input id="code" name="code" autocomplete="off" autocapitalize="characters" autocorrect="off" spellcheck="false" maxlength="16" placeholder="10 letters and digits">
<label for="name">Name for this phone</label>
<input id="name" name="name" autocomplete="off" maxlength="40">
<button class="go" type="submit">Pair this phone</button>
</form>
<div id="match" hidden><p>On the computer, press <b>Allow</b> only if it shows this phone's name and the same six digits:</p>
<p id="digits" aria-live="polite"></p></div>
<p id="say" role="status" aria-live="polite"></p>
<noscript><p>This page needs JavaScript to pair the phone.</p></noscript>"""

_HOW = (
    "<p>Scan the QR code the computer shows, or type its code here. To get one, type <code>/phone</code> in Axon in the terminal, "
    "or choose More, then Open on your phone, in Axon's web page.</p>\n")
PAIR_PAGE = _SHELL.format(title="Axon: pair this phone", script='<script src="/static/pair.js" defer></script>\n',
                          body="<h1>Pair this phone with Axon</h1>\n" + _HOW + _PAIR_FORM)
PHONE_SIGNED_OUT = _SHELL.format(title="Axon: signed out", script='<script src="/static/pair.js" defer></script>\n', body=(
    "<h1>This phone is signed out</h1>\n<p>It is not paired yet, was not used for a week, or was signed out on the computer.</p>\n") + _HOW + _PAIR_FORM)
SIGNED_OUT = _SHELL.format(title="Axon: signed out", script="", body=(
    "<h1>This tab is signed out</h1>\n<p>Type <code>/open</code> inside Axon, press Enter where <code>axon open</code> is running, "
    "or run <code>axon open</code> again. That opens a new link, which signs this browser in.</p>"))

_SIGNIN_CSS = """
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--page);color:var(--ink);font:16px/1.5 ui-sans-serif,-apple-system,"Segoe UI",system-ui,sans-serif;-webkit-text-size-adjust:100%}
main{max-width:30rem;margin:0 auto;padding:max(48px,9vh) 20px 48px}
h1{font-size:24px;line-height:1.25;font-weight:600;margin:0 0 12px}
p{margin:0 0 14px}
code{font:14px ui-monospace,Menlo,monospace;background:var(--raised);padding:1px 6px;border-radius:4px}
label{display:block;font-size:14px;color:var(--ink2);margin:16px 0 6px}
input{width:100%;min-height:48px;padding:10px 12px;font:inherit;color:inherit;background:var(--surface);border:1px solid var(--line);border-radius:8px}
#code{font-family:ui-monospace,Menlo,monospace;letter-spacing:.08em;text-transform:uppercase}
#code::placeholder{letter-spacing:0;text-transform:none;font-family:ui-sans-serif,system-ui,sans-serif}
.go{width:100%;min-height:48px;margin-top:20px;font:inherit;font-weight:600;border:0;border-radius:8px;background:var(--primary);color:var(--page);cursor:pointer}
.go[disabled]{opacity:.55;cursor:default}
:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
#digits{font:600 44px/1.2 ui-monospace,Menlo,monospace;letter-spacing:.06em;text-align:center;margin:18px 0}
#say:empty{display:none}#say{margin-top:18px}#say.bad{color:var(--bad)}
"""

PAIR_JS = r"""(() => {
"use strict";
const $ = (id) => document.getElementById(id);
const code = $('code'), name = $('name'), form = $('pair'), go = form.querySelector('.go'), say = $('say');
// The code is behind the # of the link. It leaves the address bar at once, so it is not kept in the history.
const signedOut = location.hash === '#signed-out';
const fromLink = /^#([A-Za-z0-9]{6,16})$/.exec(location.hash);
if (location.hash) history.replaceState(null, '', location.pathname);
if (fromLink) code.value = fromLink[1].toUpperCase();
if (signedOut) { document.querySelector('h1').textContent = 'This phone is signed out'; }
const ua = navigator.userAgent;
name.value = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1) ? 'iPad' : /Android/.test(ua) ? 'Android phone' : 'Phone';
const tell = (text, bad) => { say.textContent = text; say.className = bad ? 'bad' : ''; };
const post = async (path, body) => {
  let r; try { r = await fetch(path, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }); }
  catch (e) { throw Object.assign(new Error('Could not reach the computer. Check that this phone is on the same network and that phone access is still on there.'), { offline: true }); }
  let d = {}; try { d = await r.json(); } catch (e) { /* an answer without a body */ }
  if (!r.ok) throw new Error(d.error || 'That did not work. Make a new code on the computer and try again.');
  return d;
};
const again = (text) => { $('match').hidden = true; form.hidden = false; go.disabled = false; code.value = ''; tell(text, true); };
const wait = async (ticket, until) => {
  let d;
  try { d = await post('/pair/wait', { ticket }); }
  catch (e) { if (!e.offline || Date.now() > until) return again(e.message); tell(e.message, true); return setTimeout(() => wait(ticket, until), 2000); }
  if (d.state === 'waiting') { tell('Waiting for the computer...'); return setTimeout(() => wait(ticket, until), 1000); }
  if (d.state === 'allowed') {
    try { localStorage.setItem('axon-page-key', d.key); }
    catch (e) { return again('This browser does not let the page keep its sign-in. Turn private browsing off, then pair with a new code.'); }
    tell('Paired. Opening Axon...'); location.replace('/'); return;
  }
  again(d.state === 'denied' ? 'The computer said no, so this phone was not paired.' : 'Nobody answered on the computer in time. Make a new code there and try again.');
};
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!code.value.trim()) { tell('Type the code from the computer first.', true); code.focus(); return; }
  go.disabled = true; tell('Checking the code...');
  try {
    const d = await post('/pair/start', { code: code.value, name: name.value });
    form.hidden = true; code.value = ''; $('digits').textContent = d.digits.slice(0, 3) + ' ' + d.digits.slice(3); $('match').hidden = false;
    wait(d.ticket, Date.now() + d.expires_in * 1000);
  } catch (err) { go.disabled = false; tell(err.message, true); }
});
})();
"""

MANIFEST = json.dumps({"id": "/", "name": "Axon", "short_name": "Axon", "start_url": "/", "scope": "/", "display": "standalone",
                       "background_color": "#0B1117", "theme_color": "#0B1117",
                       "icons": [{"src": f"/static/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                                 for n in (192, 512) for p in ("any", "maskable")]})


def signed_out_page(phone: bool) -> bytes:
    return (PHONE_SIGNED_OUT if phone else SIGNED_OUT).encode("utf-8")


def public(route: str, phone: bool) -> tuple[bytes, str] | None:
    """(body, type) of what anybody may load before signing in; None for everything else."""
    if route in ("/favicon.ico", "/static/icon.svg"):
        from axon.features import dashboard_web as web
        return web.asset("icon.svg")[0].encode("utf-8"), "image/svg+xml"  # type: ignore[index]
    if route in ("/static/icon-180.png", "/static/icon-192.png", "/static/icon-512.png"):
        return (Path(__file__).parent / "icons" / route.rsplit("/", 1)[1]).read_bytes(), "image/png"
    if route == "/static/manifest.webmanifest":
        return MANIFEST.encode("utf-8"), "application/manifest+json"
    if route == "/static/signin.css":
        from axon.features import dashboard as d
        return (d.theme_css() + _SIGNIN_CSS).encode("utf-8"), CSS
    if phone and route == "/pair":
        return PAIR_PAGE.encode("utf-8"), HTML
    if phone and route == "/static/pair.js":
        return PAIR_JS.encode("utf-8"), JS
    return None


# ─── the page: its key, and what a phone may do ─────────────────────────────

# First in the bundle. A browser sends the cookie of 127.0.0.1 to every port, so the cookie alone is not enough for the
# API: this key is kept in localStorage, which is separate for each port, and goes along with every request of the page.
JS_KEY = r"""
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
"""

JS_PHONE = r"""
// ---------- phone access: a QR code that pairs a phone on the same network, and the phones that are paired ----------
async function phoneModal() {
  const top = h('div'), ask = h('div', { 'aria-live': 'polite' }), list = h('div');
  const body = h('div', { class: 'phone-box' }, ask, top, list);
  top.append(h('p', { class: 'muted' }, 'Preparing a code...'));
  const m = mgModal('Open on your phone', body, [{ label: 'Close', fn: (close) => close() }]);
  let seen = '', known = null;
  const six = (s) => s.slice(0, 3) + ' ' + s.slice(3);
  const act = async (action, more) => { try { const r = await api('/api/phone', Object.assign({ action }, more)); seen = ''; draw(r); return r; } catch (e) { toast(e.message); refresh(); return null; } };
  const drawAsk = (r) => {     // a group, not an alertdialog: the keys that answer a chat's requests must not let a phone in
    ask.replaceChildren(...r.waiting.map(w => h('div', { class: 'approve', role: 'group', 'aria-label': 'A phone wants to pair' },
      h('h4', null, w.name + ' wants to pair'), h('p', null, 'From ' + w.address + '. Allow it only if the phone in your hand shows these digits:'),
      h('p', { class: 'phone-digits' }, six(w.digits)),
      h('div', { class: 'acts' }, h('button', { class: 'btn primary', type: 'button', onclick: async () => { if (await act('allow', { id: w.id })) toast(w.name + ' is allowed. It signs in by itself now.'); } }, 'Allow'),
        h('button', { class: 'btn danger', type: 'button', onclick: () => act('deny', { id: w.id }) }, 'Deny')))));
  };
  const deviceRow = (d, r) => {
    const box = (c) => h('label', { class: 'phone-cap' }, h('input', { type: 'checkbox', checked: d.caps.includes(c.id), disabled: c.id === 'read', onchange: async (e) => {
      if (c.id === 'control' && e.target.checked && !(await wbConfirm('Give ' + d.name + ' full control?', 'Whoever holds that phone can then run any program on this computer, and change its settings and files.', 'Give full control', true))) { e.target.checked = false; return; }
      act('caps', { id: d.id, caps: e.target.checked ? [...d.caps, c.id] : d.caps.filter(x => x !== c.id) }); } }), ' ' + c.label);
    return h('div', { class: 'phone-dev' }, h('div', { class: 'formrow' }, h('b', null, d.name), h('span', { class: 'muted' }, r.online.includes(d.id) ? 'connected now' : 'last seen ' + age(d.last_seen)), h('span', { style: 'flex:1' }),
      h('button', { class: 'mini', type: 'button', onclick: async () => { const v = await mgAsk('Rename this phone', 'Name', d.name, 'Rename', 40); if (v) act('rename', { id: d.id, name: v }); } }, 'Rename'),
      h('button', { class: 'mini', type: 'button', onclick: async () => { if (await wbConfirm('Sign out ' + d.name + '?', 'It is cut off now and has to pair again.', 'Sign out', true)) act('revoke', { id: d.id }); } }, 'Sign out')),
      h('details', { class: 'adv' }, h('summary', null, 'What it may do'), ...r.caps.map(box)));
  };
  const drawList = (r) => {
    const was = [...list.querySelectorAll('.phone-dev')].filter(x => x.querySelector('details').open).map(x => x.dataset.id);
    list.replaceChildren(...(r.devices.length ? [h('h4', null, 'Paired phones'), ...r.devices.map(d => { const el = deviceRow(d, r); el.dataset.id = d.id; if (was.includes(d.id)) el.querySelector('details').open = true; return el; })] : []),
      h('div', { class: 'acts' }, r.active ? h('button', { class: 'btn', type: 'button', onclick: async () => { if (await act('stop')) off(r); } }, 'Turn off phone access') : null,
        r.devices.length > 1 ? h('button', { class: 'btn danger', type: 'button', onclick: async () => { if (await wbConfirm('Sign out all phones?', 'Every phone is cut off now and has to pair again.', 'Sign out all', true)) act('revoke_all'); } }, 'Sign out all phones') : null));
  };
  const off = () => { top.replaceChildren(h('p', null, 'Phone access is off. Paired phones stay paired and can come back when it is on.'), h('div', { class: 'acts' }, h('button', { class: 'btn primary', type: 'button', onclick: pair }, 'Turn on and make a code'))); };
  const used = () => { top.replaceChildren(h('p', null, 'To pair another phone, make a new code.'), h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'New code'))); };
  const draw = (r) => {
    const now = JSON.stringify([r.waiting.map(w => w.id), r.devices, r.online, r.active, r.code_open]); if (now === seen) return; seen = now;
    if (known && !r.waiting.length && r.devices.some(d => !known.includes(d.id))) toast(r.devices.filter(d => !known.includes(d.id)).map(d => d.name).join(', ') + ' is paired.');
    known = r.devices.map(d => d.id);
    if (!r.active) off(); else if (!r.code_open) used();
    drawAsk(r); drawList(r);
  };
  const pair = async () => {
    let r; try { r = await api('/api/phone', { action: 'pair' }); } catch (e) { top.replaceChildren(h('p', { class: 'bad' }, e.message), h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'Try again'))); refresh(); return; }
    top.replaceChildren(
      h('p', null, 'Scan this with your phone camera (same Wi-Fi as this computer). It opens this same chat: messages show live here, in the terminal and on the phone.'),
      h('div', { class: 'phone-qr', html: r.svg, style: 'width:240px;max-width:100%;margin:12px auto;background:#fff;padding:6px;border-radius:8px' }),
      h('p', { class: 'muted', style: 'word-break:break-all;user-select:all' }, r.link),
      h('p', { class: 'muted' }, 'The code works once and expires in ' + Math.round(r.expires_in / 60) + ' minutes. Then compare six digits here and press Allow.'),
      h('p', { class: 'muted' }, 'The first time, the phone warns that it does not know this certificate, because this computer made it. To be sure nobody is in between, open the certificate details in that warning and compare its SHA-256 fingerprint:'),
      h('p', { class: 'phone-fp' }, r.fingerprint),
      h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'New code')));
    draw(r);
  };
  const refresh = async () => { try { draw(await api('/api/phone')); } catch (e) { /* the page says so when Axon is gone */ } };
  await pair();
  const t = setInterval(() => { if (!document.body.contains(m.box)) { clearInterval(t); return; } refresh(); }, 1000);
  return m;
}
"""

PHONE_CSS = """
.phone-box h4{margin:18px 0 6px;font-size:14px;font-weight:600}
.phone-digits{font-size:22px;font-weight:600;line-height:1.3;font-variant-numeric:tabular-nums;letter-spacing:.06em;margin:8px 0}
.phone-fp{font:12px/1.7 ui-monospace,Menlo,monospace;overflow-wrap:anywhere;user-select:all;margin:0 0 10px}
.phone-dev{border-top:1px solid var(--line);padding:8px 0}
.phone-cap{display:flex;gap:6px;align-items:baseline;padding:4px 0;font-size:14px}
html.no-control .cfoot .fw{pointer-events:none}
html.no-control .approve[id^="ap-"] .acts .btn:not(.primary):not(.danger){display:none}
html.no-control .tbicons [data-wb="terminal"],html.no-control .tbicons [data-wb="browser"]{display:none}
html.no-chat .composer{display:none}
html.no-approve .approve .acts{display:none}
"""

__all__ = ["public", "signed_out_page", "JS_KEY", "JS_PHONE", "PHONE_CSS"]
