
// ---------- phone access: a QR code that pairs a phone, and the phones that are paired ----------
// One paired phone: its name, when it was here, what it may do, rename and sign out. Also used by Settings > Devices.
function phoneDevice(d, r, act) {
  const box = (c) => h('label', { class: 'phone-cap' }, h('input', { type: 'checkbox', checked: d.caps.includes(c.id), disabled: c.id === 'read', onchange: async (e) => {
    if (c.id === 'control' && e.target.checked && !(await wbConfirm('Give ' + d.name + ' full control?', 'Whoever holds that phone can then run any program on this computer, and change its settings and files.', 'Give full control', true))) { e.target.checked = false; return; }
    act('caps', { id: d.id, caps: e.target.checked ? [...d.caps, c.id] : d.caps.filter(x => x !== c.id) }); } }), ' ' + c.label);
  return h('div', { class: 'phone-dev', 'data-id': d.id }, h('div', { class: 'formrow' }, h('b', null, d.name), h('span', { class: 'muted' }, r.online.includes(d.id) ? 'connected now' : 'last seen ' + age(d.last_seen)), h('span', { style: 'flex:1' }),
    h('button', { class: 'mini', type: 'button', 'aria-label': 'Rename ' + d.name, onclick: async () => { const v = await mgAsk('Rename this phone', 'Name', d.name, 'Rename', 40); if (v) act('rename', { id: d.id, name: v }); } }, 'Rename'),
    h('button', { class: 'mini', type: 'button', 'aria-label': 'Sign out ' + d.name, onclick: async () => { if (await wbConfirm('Sign out ' + d.name + '?', 'It is cut off now and has to pair again.', 'Sign out', true)) act('revoke', { id: d.id }); } }, 'Sign out')),
    h('details', { class: 'adv' }, h('summary', null, 'What it may do'), ...r.caps.map(box)));
}
// The real reasons a phone does not open the link, in the order worth trying.
function phoneHelp() {
  return h('details', { class: 'adv' }, h('summary', null, 'It does not open on the phone?'), h('ol', { class: 'phone-help' },
    h('li', null, 'The phone and this computer must be on the same Wi-Fi, or this computer on the phone\u2019s hotspot. Guest, hotel and office Wi-Fi often keep devices apart: use the hotspot there.'),
    h('li', null, 'Pause the VPN on this computer and on the phone. On an iPhone, also turn off iCloud Private Relay for this network.'),
    h('li', null, 'Allow incoming connections for Axon in this computer\u2019s firewall (it runs as Python).'),
    h('li', null, 'The phone warns about the certificate. In Safari: Show Details, then \u201cvisit this website\u201d, then Visit Website. In Chrome: Advanced, then Proceed.')));
}
async function phoneModal() {
  const away = h('p', { class: 'notice warn', role: 'status', hidden: true }, 'This computer has left the network this link is for. A new code appears here when it is on another one.');
  const top = h('div'), ask = h('div', { 'aria-live': 'polite' }), list = h('div');
  const body = h('div', { class: 'phone-box' }, ask, away, top, list);
  top.append(h('p', { class: 'muted' }, 'Preparing a code...'));
  const m = mgModal('Open on your phone', body, [{ label: 'Close', fn: (close) => close() }]);
  let seen = '', known = null, url = '', far = false;
  const six = (s) => s.slice(0, 3) + ' ' + s.slice(3);
  const act = async (action, more) => { try { const r = await api('/api/phone', Object.assign({ action }, more)); seen = ''; draw(r); return r; } catch (e) { toast(e.message); refresh(); return null; } };
  const drawAsk = (r) => {     // a group, not an alertdialog: the keys that answer a chat's requests must not let a phone in
    ask.replaceChildren(...r.waiting.map(w => h('div', { class: 'approve', role: 'group', 'aria-label': 'A phone wants to pair' },
      h('h4', null, w.name + ' wants to pair'), h('p', null, 'From ' + w.address + '. Allow it only if the phone in your hand shows these digits:'),
      h('p', { class: 'phone-digits' }, six(w.digits)),
      h('div', { class: 'acts' }, h('button', { class: 'btn primary', type: 'button', onclick: async () => { if (await act('allow', { id: w.id })) toast(w.name + ' is allowed. It signs in by itself now.'); } }, 'Allow'),
        h('button', { class: 'btn danger', type: 'button', onclick: () => act('deny', { id: w.id }) }, 'Deny')))));
  };
  const drawList = (r) => {
    const was = [...list.querySelectorAll('.phone-dev')].filter(x => x.querySelector('details').open).map(x => x.dataset.id);
    list.replaceChildren(...(r.devices.length ? [h('h4', null, 'Paired phones'), ...r.devices.map(d => { const el = phoneDevice(d, r, act); el.dataset.id = d.id; if (was.includes(d.id)) el.querySelector('details').open = true; return el; })] : []),
      h('div', { class: 'acts' }, r.active ? h('button', { class: 'btn', type: 'button', onclick: async () => { if (await act('stop')) off(r); } }, 'Turn off phone access') : null,
        r.devices.length > 1 ? h('button', { class: 'btn danger', type: 'button', onclick: async () => { if (await wbConfirm('Sign out all phones?', 'Every phone is cut off now and has to pair again.', 'Sign out all', true)) act('revoke_all'); } }, 'Sign out all phones') : null));
  };
  const off = () => { top.replaceChildren(h('p', null, 'Phone access is off. Paired phones stay paired and can come back when it is on.'), h('div', { class: 'acts' }, h('button', { class: 'btn primary', type: 'button', onclick: pair }, 'Turn on and make a code'))); };
  const used = () => { top.replaceChildren(h('p', null, 'To pair another phone, make a new code.'), h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'New code'))); };
  const draw = (r) => {
    if (r.active && url && r.url !== url) {      // not when somebody made a code for the new address already, in the terminal for example: a second one would end it
      url = ''; if (r.code_open) used(); else { toast('This computer is on another network now, so the code is new.'); pair(); return; } }
    const now = JSON.stringify([r.waiting.map(w => w.id), r.devices, r.online, r.active, r.code_open, r.here]); if (now === seen) return; seen = now;
    if (known && !r.waiting.length && r.devices.some(d => !known.includes(d.id))) toast(r.devices.filter(d => !known.includes(d.id)).map(d => d.name).join(', ') + ' is paired.');
    known = r.devices.map(d => d.id);
    if (!r.active) off(); else if (!r.code_open) used();
    away.hidden = !r.active || r.here;
    drawAsk(r); drawList(r);
  };
  // Same network, or any network through the owner's own Tailscale.
  const where = () => h('div', { class: 'seg', role: 'group', 'aria-label': 'Where the phone is' }, ...[[false, 'Same Wi-Fi or hotspot'], [true, 'Any network']].map(([v, label]) =>
    h('button', { type: 'button', 'aria-pressed': String(far === v), onclick: () => { if (far !== v) { far = v; pair(v ? 'any' : 'here'); } } }, label)));
  const pair = async (net0) => {
    const net1 = typeof net0 === 'string' ? net0 : far ? 'any' : '';
    let r; try { r = await api('/api/phone', { action: 'pair', network: net1 }); } catch (e) { top.replaceChildren(where(), h('p', { class: 'bad' }, e.message), far ? h('ol', { class: 'phone-help' },
      h('li', null, 'On this computer, open Tailscale and turn it on. Get it at tailscale.com/download if it is not there.'),
      h('li', null, 'On the phone, install the Tailscale app, sign in with the same account and turn it on.'),
      h('li', null, 'Press Try again here and scan the code. Only your own devices can reach Axon; it is never put on the public internet.')) : null, h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'Try again'))); refresh(); return; }
    url = r.url; const net = r.about || {};
    top.replaceChildren(where(),
      h('p', null, 'Scan this with your phone camera. The link is for ' + (net.network || 'this computer\u2019s Wi-Fi or hotspot') + (far ? ': the phone needs Tailscale on, with the same account.' : ': use a phone on it, or the phone that gives the hotspot.') + ' It opens this same chat: messages show live here, in the terminal and on the phone.'),
      h('div', { class: 'phone-qr', html: r.svg, style: 'width:240px;max-width:100%;margin:12px auto;background:#fff;padding:6px;border-radius:8px' }),
      h('p', { class: 'muted', style: 'word-break:break-all;user-select:all' }, r.link),
      h('p', { class: 'muted' }, 'The code works once and expires in ' + Math.round(r.expires_in / 60) + ' minutes. Then compare six digits here and press Allow.'),
      h('p', { class: 'muted' }, 'The first time, the phone warns that it does not know this certificate, because this computer made it. To be sure nobody is in between, open the certificate details in that warning and compare its SHA-256 fingerprint:'),
      h('p', { class: 'phone-fp' }, r.fingerprint),
      ...(net.notes || []).map(n => h('p', { class: 'notice warn' }, n)), phoneHelp(),
      h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: pair }, 'New code')));
    draw(r);
  };
  const refresh = async () => { try { draw(await api('/api/phone')); } catch (e) { /* the page says so when Axon is gone */ } };
  await pair();
  const t = setInterval(() => { if (!document.body.contains(m.box)) { clearInterval(t); return; } refresh(); }, 1000);
  return m;
}
