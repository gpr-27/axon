// Axon in Chrome: what the person can choose in the panel: models, providers and keys, permissions, memory, usage and the
// rest. Loaded after sidepanel.js, whose state it uses. Keys go to Axon on this computer and are never shown again.
'use strict';

// ---------- pieces ----------
async function options(path, body) {
  const no = (text) => ({ ok: false, message: text, error: text });
  let r;
  try { r = await api('/browser/options/' + path, body ? { method: 'POST', body: JSON.stringify(body) } : undefined); } catch (e) { return no('Axon is not connected. Try again in a moment.'); }
  const j = await r.json().catch(() => ({}));
  if (r.ok) return j;
  return no(r.status === 404 && j.error === 'not found' ? 'The Axon that is running is older than this panel. Restart it, then try again.' : j.error || 'Axon could not do that. Try again.');
}
// One row of a settings page. `click` makes it a button that leads on; `control` stands at its end.
function opt({ icon: name, text, small, value, click, control, next = true }) {
  const r = h(click ? 'button' : control && control.matches('input') ? 'label' : 'div', 'opt', null, click ? { type: 'button', on: { click } } : null), t = h('span', 't');
  t.append(h('span', null, text));
  if (small) t.append(h('small', null, small));
  if (name) r.append(icon(name));
  r.append(t);
  if (value != null) r.append(h('span', 'v', value));
  if (control) r.append(control);
  if (click && next) r.append(icon('next', 16));
  return r;
}
const group = (...rows) => { const g = h('div', 'group'); g.append(...rows.flat().filter(Boolean)); return g; };
const head = (text) => h('h2', 'ax-h', text);
const note = (text) => h('p', 'ax-note', text);
const say = (text, kind) => h('div', 'say' + (kind ? ' ' + kind : ''), text, { role: 'status' });
const btn = (text, cls, click) => h('button', cls, text, { type: 'button', on: { click } });
const row = (...items) => { const r = h('div', 'ax-row'); r.append(...items.filter(Boolean)); return r; };
const field = (text, control) => { const l = h('label', 'fieldl', text); l.append(control); return l; };
const input = (attrs, value) => { const i = h('input', null, null, { type: 'text', autocomplete: 'off', spellcheck: 'false', ...attrs }); if (value) i.value = value; return i; };
function toggle(on, change) { const b = h('input', 'switch', null, { type: 'checkbox', role: 'switch' }); b.checked = !!on; b.addEventListener('change', () => change(b.checked, b)); return b; }
function choose(choices, value, change, label) {
  const s = h('select', null, null, { 'aria-label': label });
  for (const [v, t] of choices) s.append(h('option', null, t, { value: v }));
  s.value = value;
  s.addEventListener('change', () => change(s.value));
  return s;
}
function seg(choices, value, change, label) {
  const s = h('div', 'seg', null, { role: 'group', 'aria-label': label });
  for (const [v, t] of choices) s.append(h('button', null, t, { type: 'button', 'aria-pressed': String(v === value), on: { click: (e) => { for (const b of s.children) b.setAttribute('aria-pressed', String(b === e.currentTarget)); change(v); } } }));
  return s;
}
function radios(choices, value, change, label) {
  const g = group();
  g.setAttribute('role', 'radiogroup'); g.setAttribute('aria-label', label);
  for (const [v, text, small] of choices) {
    const r = opt({ text, small, click: () => { for (const b of g.children) b.setAttribute('aria-checked', String(b === r)); change(v); }, next: false });
    r.setAttribute('role', 'radio'); r.setAttribute('aria-checked', String(v === value));
    r.prepend(h('span', 'mark'));
    g.append(r);
  }
  return g;
}
// A button that asks once more before it does something that cannot be taken back.
function sure(text, cls, run) {
  const b = btn(text, cls, () => { if (b.dataset.sure) run(b); else { b.dataset.sure = '1'; b.textContent = 'Really ' + text.charAt(0).toLowerCase() + text.slice(1) + '?'; } });
  b.addEventListener('blur', () => { delete b.dataset.sure; b.textContent = text; });
  return b;
}
async function busy(b, text, work) {
  const was = b.textContent;
  b.disabled = true; b.textContent = text;
  try { return await work(); } finally { b.disabled = false; b.textContent = was; }
}
const count = (n, one) => n + ' ' + one + (n === 1 ? '' : 's');
const tokens = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e4 ? Math.round(n / 1e3) + 'k' : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(n || 0);
const openTab = (url) => { if (/^https:\/\//.test(url)) chrome.tabs.create({ url }).catch(() => {}); };
const linked = () => modelSel.providers.filter((p) => p.linked);

// ---------- the sheet and its pages ----------
const sheet = $('settings');
let trail = [];                    // the pages that led here: [name, argument]; the last one is on screen
function openSettings(name, arg) {
  closePops();
  if (sheet.hidden) trail = [];
  trail.push([name || 'home', arg]);
  showPage();
}
function closeSettings() { sheet.hidden = true; trail = []; $('prompt').focus(); }
function backPage() { trail.pop(); if (trail.length) showPage(); else closeSettings(); }
function showPage() {
  const [name, arg] = trail[trail.length - 1], page = PAGES[name], title = typeof page.title === 'function' ? page.title(arg) : page.title;
  const top = h('div', 'ax-sheet-head'), body = h('div', 'ax-sheet-body');
  if (trail.length > 1) top.append(iconBtn('back', 'Back', backPage));
  top.append(h('strong', null, title), h('span', 'spacer'), iconBtn('close', 'Close', closeSettings));
  sheet.replaceChildren(top, body);
  sheet.setAttribute('aria-label', title);
  sheet.hidden = false;
  top.querySelector('button').focus({ preventScroll: true });
  page.draw(body, arg);            // a form on it takes the focus
}
const go = (name, arg) => () => openSettings(name, arg);
// Draws a page from what Axon answers. A page that was left meanwhile is not drawn.
async function fill(body, path, draw) {
  body.replaceChildren(h('div', 'ax-empty', 'Loading…'));
  const got = await options(path);
  if (!sheet.contains(body)) return;
  body.replaceChildren();
  if (got.error) body.append(say(got.error, 'bad'), row(btn('Try again', 'ghost', () => fill(body, path, draw)))); else draw(got);
}
// What lies behind an open sheet cannot be reached with the keyboard. A question of Axon that comes meanwhile shows as a
// button above the sheet.
const SHEETS = '.ax-sheet:not([hidden]), .low:not([hidden])';
const waits = iconBtn('chat', '', () => { for (const s of document.querySelectorAll(SHEETS)) s.hidden = true; trail = []; scrollDown(true); }, 'waits main', 'Axon waits for your answer');
waits.hidden = true;
document.body.append(waits);
function sheetsChanged() {
  const open = !!document.querySelector(SHEETS);
  for (const n of [document.querySelector('header'), msgs, $('empty'), document.querySelector('footer')]) n.inert = open;
  const hide = !(open && openCards.size);
  if (waits.hidden !== hide) waits.hidden = hide;          // writing it again would call this again, for ever
}
new MutationObserver(sheetsChanged).observe(document.body, { subtree: true, attributes: true, attributeFilter: ['hidden'] });

const PAGES = {
  home: { title: 'Settings', draw(body) {
    const n = linked().length;
    body.append(
      group(opt({ icon: 'model', text: 'Model', value: modelSel.model || 'Not chosen', click: openModels }),
        opt({ icon: 'key', text: 'Providers and keys', value: n ? n + ' ready' : 'None yet', click: go('providers') }),
        opt({ icon: 'chart', text: 'Usage and context', click: go('usage') })),
      head('What Axon may do'),
      group(opt({ icon: 'shield', text: 'When Axon asks', value: approvalMode === 'auto' ? 'Risky steps' : 'Every step', click: go('approvals') }),
        opt({ icon: 'globe', text: 'Sites', click: go('sites') }),
        opt({ icon: 'list', text: 'Activity', value: log.length ? count(log.length, 'step') : '', click: go('activity') })),
      head('About you'),
      group(opt({ icon: 'person', text: 'Saved details', small: 'What forms are filled with', click: go('details') }),
        opt({ icon: 'memory', text: 'Memory', small: 'What Axon keeps from your chats', click: go('memory') })),
      head('Tools'),
      group(opt({ icon: 'plug', text: 'Connectors and skills', click: () => window.AxonPanel.library() }),
        opt({ icon: 'bolt', text: 'Shortcuts', click: () => window.AxonPanel.tools('shortcuts') }),
        opt({ icon: 'calendar', text: 'Scheduled tasks', click: () => window.AxonPanel.tools('schedule') })),
      head('This panel'),
      group(opt({ icon: 'eye', text: 'Answers and pictures', small: 'What Axon sees, shows and spends', click: go('answers') }),
        opt({ icon: 'look', text: 'Look', control: choose([['', 'Like the computer'], ['light', 'Light'], ['dark', 'Dark']], document.documentElement.dataset.theme || '', setLook, 'Look') }),
        opt({ icon: 'link', text: 'Connection', value: connected ? 'Connected' : 'Not connected', click: go('connection') }),
        opt({ icon: 'help', text: 'Commands and keys', click: go('help') })));
  } },

  // ---------- providers and keys ----------
  providers: { title: 'Providers and keys', draw(body) {
    const find = input({ placeholder: 'Search providers', 'aria-label': 'Search providers' }), list = h('div', 'ax-form');
    const draw = () => {
      const want = find.value.trim().toLowerCase(), hits = modelSel.providers.filter((p) => (p.name + ' ' + p.id).toLowerCase().includes(want));
      const part = (title, rows) => (rows.length ? [head(title), group(rows.map((p) => opt({ text: p.name, small: p.linked && p.id !== 'custom' ? (p.key_from ? 'Key in ' + p.key_from : 'No key needed') : p.about, value: p.linked ? count(p.models.length, 'model') : '', click: go('provider', p.id) })))] : []);
      list.replaceChildren(...part('Ready', hits.filter((p) => p.linked)), ...part('Add a key', hits.filter((p) => !p.linked && p.needs_key)), ...part('Runs on this computer', hits.filter((p) => !p.linked && !p.needs_key)));
      if (!hits.length) list.append(h('div', 'ax-empty', modelSel.providers.length ? 'No provider has that name. You can add its address below.' : 'Axon has not sent its providers yet.'));
      list.append(group(opt({ icon: 'plus', text: 'Add another provider', small: 'Any address that speaks the OpenAI or Anthropic format', click: go('endpoint') })));
    };
    find.addEventListener('input', draw);
    body.append(find, list);
    draw();
    loadModels(true).then(() => { if (sheet.contains(body)) draw(); });
  } },
  provider: { title: (id) => (modelSel.providers.find((p) => p.id === id) || { name: 'Provider' }).name, draw(body, id, said) {
    const p = modelSel.providers.find((x) => x.id === id), again = async (text) => { await loadModels(true); if (sheet.contains(body)) { body.replaceChildren(); this.draw(body, id, text); } };
    if (!p) { body.append(h('div', 'ax-empty', 'This provider is no longer on the list.')); return; }
    if (p.about) body.append(note(p.about));
    if (said) body.append(say(said, 'good'));
    if (p.linked) body.append(group(opt({ icon: 'model', text: 'Choose a model', value: count(p.models.length, 'model'), click: () => { chooseProvider(id); openModels(); } })));
    if (p.needs_key) body.append(keyBox(p, again));
    else if (!p.linked) {
      body.append(say('Start ' + p.name + ' on this computer first. Axon then finds it by itself.'));
      const b = btn('Look again', 'main', () => busy(b, 'Looking…', () => again('')));
      body.append(row(b));
    }
    if (p.custom) body.append(group(opt({ text: 'Address', value: p.url })), row(sure('Remove this provider', 'ghost bad', async () => { const got = await options('endpoint/remove', { provider: id }); if (got.ok) { await loadModels(true); backPage(); } else body.append(say(got.message, 'bad')); })));
  } },
  endpoint: { title: 'Add another provider', draw(body) {
    const name = input({ placeholder: 'For example: Work gateway', maxlength: 60 }), url = input({ placeholder: 'https://…/v1', inputmode: 'url' }), key = input({ type: 'password', placeholder: 'Leave empty if it needs none' });
    const model = input({ placeholder: 'Found by itself when the address has a list' }), out = h('div');
    const form = choose([['openai', 'OpenAI (most addresses)'], ['anthropic', 'Anthropic']], 'openai', () => {}, 'Format');
    const save = async (b, anyway) => {
      out.replaceChildren();
      const got = await busy(b, 'Checking…', () => options('endpoint', { name: name.value, url: url.value, key: key.value, model: model.value, format: form.value, anyway }));
      if (got.ok) { await loadModels(true); chooseProvider(got.id); trail.pop(); openSettings('provider', got.id); return; }
      out.append(say(got.message, 'bad'));
      if (got.can_save) out.append(row(btn('Save it anyway', 'ghost sm', (e) => save(e.currentTarget, true))));
    };
    const f = h('form', 'ax-form', null, { on: { submit: (e) => { e.preventDefault(); save(f.querySelector('.main')); } } });
    f.append(field('Address', url), field('Key', key), field('Name', name), field('Model', model), field('Format', form), out, row(h('button', 'main', 'Check and save', { type: 'submit' })));
    body.append(note('For a gateway, a company address or a program on this computer that is not on the list.'), f);
    url.focus();
  } },

  // ---------- permissions ----------
  approvals: { title: 'When Axon asks', async draw(body) {
    const { newSites } = await store.get('newSites');
    body.append(
      radios([['auto', 'Before risky steps', 'Buying, sending, deleting, signing up, uploads and downloads always ask. The rest goes on by itself.'], ['manual', 'Before every step', 'Every click, every field and every page waits for you.']], approvalMode, (v) => setApproval(v, true), 'When Axon asks'),
      head('A site that Axon has not used before'),
      radios([['ask', 'Ask once', 'Your answer is kept for that site.'], ['full', 'Go ahead', 'Banks, payments, tax and health sites still ask.']], newSites === 'full' ? 'full' : 'ask', (v) => { store.set({ newSites: v }); }, 'New sites'),
      note('Axon never fills in passwords or card numbers, and leaves sign-ins and CAPTCHAs to you.'),
      group(opt({ icon: 'globe', text: 'Sites', small: 'What you have allowed so far', click: go('sites') })));
  } },
  sites: { title: 'Sites', async draw(body) {
    const levels = await siteLevels(), names = Object.keys(levels).sort((a, b) => hostOf(a).localeCompare(hostOf(b)));
    const LEVELS = [['ask', 'Ask first'], ['off', 'Not allowed'], ['read', 'Read only'], ['fill', 'Read + fill'], ['full', 'Full control']];
    if (shownOrigin && !names.includes(shownOrigin)) body.append(head('This page'), group(opt({ text: hostOf(shownOrigin), control: choose(LEVELS, await levelFor(shownOrigin), (v) => saveLevel(shownOrigin, v), hostOf(shownOrigin)) })));
    if (!names.length) { body.append(note('No site has a permission of its own yet. Axon asks when it first needs one, and keeps your answer here.')); return; }
    const list = group();
    for (const o of names) {
      const r = opt({ text: hostOf(o) || o, small: sensitiveUrl(o) ? 'Sensitive: clicks always ask' : '', control: choose(LEVELS, levels[o], (v) => saveLevel(o, v), hostOf(o)) });
      r.append(iconBtn('trash', 'Forget ' + hostOf(o), async () => { const now = await siteLevels(); delete now[o]; await store.set({ siteLevels: now }); r.remove(); if (!list.childElementCount) { body.replaceChildren(); this.draw(body); } }, 'icon sm'));
      list.append(r);
    }
    body.append(head('Saved'), list, row(sure('Forget all sites', 'ghost bad', async () => { await store.set({ siteLevels: {} }); body.replaceChildren(); this.draw(body); })));
  } },
  activity: { title: 'Activity', draw(body) {
    body.append(note('Every step that Axon did in a page, the newest first. Kept in this browser only.'),
      row(btn('Save as a file', 'ghost sm', () => exportLog().catch(() => {})), sure('Clear', 'ghost sm bad', () => { log = []; persistLog(); renderLog(); })), h('div', 'loglist', null, { id: 'logList' }));
    renderLog();
  } },

  // ---------- about the person ----------
  details: { title: 'Saved details', draw(body) { fill(body, 'details', (got) => drawDetails(body, got)); } },
  memory: { title: 'Memory', draw(body) { fill(body, 'memory', (got) => drawMemory(body, got)); } },

  // ---------- usage ----------
  usage: { title: 'Usage and context', draw(body) { drawUsage(body); } },

  // ---------- answers ----------
  answers: { title: 'Answers and pictures', draw(body) {
    body.append(head('What Axon sees with each message'),
      radios([['light', 'Title and address of the tab', 'Axon reads the page when it needs to. This costs least.'], ['full', 'The whole page and a picture', 'Quicker for forms, but every message costs more.'], ['off', 'Nothing', 'Only what you type.']], observeMode, (v) => { observeMode = v; store.set({ observeMode }); }, 'What Axon sees'),
      head('In the chat'),
      group(opt({ text: 'Pictures of what Axon does', control: toggle(showShots, (v) => { showShots = v; store.set({ showShots }); }) }),
        opt({ text: 'Fold the steps of finished answers', control: toggle(foldSteps, (v) => { foldSteps = v; store.set({ foldSteps }); }) }),
        opt({ text: 'Tell me when a long task ends', small: 'A notice of ' + BROWSER + ', when you look elsewhere', control: toggle(true, (v) => store.set({ notifyDone: v })) })));
    store.get('notifyDone').then((v) => { body.querySelectorAll('.switch')[2].checked = v.notifyDone !== false; });
    const more = h('div', 'ax-form');
    body.append(more);
    fill(more, 'settings', ({ settings }) => {
      const out = h('div');
      const save = async (key, value) => { const got = await options('settings', { key, value }); out.replaceChildren(say(got.message, got.ok ? 'good' : 'bad')); };
      more.append(head('For all chats with Axon, also in the terminal'), group(settings.map((s) => {
        const change = (v) => save(s.key, v);
        if (s.type === 'bool') return opt({ text: s.label, control: toggle(s.value, change) });
        if (s.type === 'choice') return opt({ text: s.label, control: choose(s.choices.map((c) => [String(c), String(c)]), String(s.value), change, s.label) });
        const i = h('input', null, null, { type: 'number', min: 0, step: '0.5', 'aria-label': s.label }); i.value = s.value;
        i.addEventListener('change', () => change(Number(i.value)));
        return opt({ text: s.label, control: i });
      })), out);
    });
  } },

  // ---------- connection ----------
  connection: { title: 'Connection', draw(body) {
    const url = input({ inputmode: 'url', placeholder: DEFAULT_URL }, cfg.url), token = input({ type: 'password', placeholder: cfg.token ? 'Saved. Type to replace it.' : 'Paste the token' }), out = h('div'), about = h('div', 'ax-form');
    body.append(about);
    const mine = chrome.runtime.getManifest().version;
    const state = async () => {
      let server = '';
      try { const r = await api('/browser/health'); if (r.ok) server = (await r.json()).version || ''; } catch (e) { /* shown as not connected */ }
      if (!sheet.contains(body)) return;
      about.replaceChildren(group(opt({ icon: 'link', text: server ? 'Connected to Axon on this computer' : 'Not connected', small: server ? '' : connHint || 'Axon is not answering.' }), opt({ text: 'Axon', value: server || 'unknown' }), opt({ text: 'Axon in ' + BROWSER, value: mine })));
      if (!server) about.append(row(btn('Connect', 'main', (e) => { reconnect(); busy(e.currentTarget, 'Connecting…', () => sleep(4000)).then(state); })));
    };
    state();
    const f = h('form', 'ax-form', null, { on: { submit: async (e) => {
      e.preventDefault();
      const tok = token.value.trim();
      await store.set({ serverUrl: url.value.trim() || DEFAULT_URL, ...(tok ? { token: tok } : {}) });
      await loadCfg();
      reconnect();
      out.replaceChildren(say('Saved. Connecting…'));
      await sleep(3000);
      if (sheet.contains(body)) { out.replaceChildren(say(connected ? 'Connected.' : 'Axon did not answer at this address with this token.', connected ? 'good' : 'bad')); state(); }
    } } });
    f.append(field('Address', url), field('Token', token), out, row(h('button', 'ghost', 'Save', { type: 'submit' })));
    const d = h('details', 'ax-said');
    d.append(h('summary', null, 'Connect by hand'), note('Axon connects by itself. You need this only when it runs at another address.'), f);
    body.append(d);
  } },

  help: { title: 'Commands and keys', draw(body) {
    body.append(note('Type / in the message box. Your shortcuts and skills are in the same list.'),
      group(COMMANDS.map(([name, text]) => opt({ text: '/' + name, small: text, click: () => { closeSettings(); runCommand('/' + name); }, next: false }))),
      head('Keys'),
      group([['Enter', 'Send'], ['Shift + Enter', 'New line'], ['Arrow up in an empty box', 'Change your last message'], ['Esc', 'Close what is open, or stop Axon'], [/Mac/.test(navigator.platform) ? 'Cmd + E' : 'Ctrl + E', 'Open Axon']].map(([k, t]) => opt({ text: t, value: k }))));
  } },
};

function setLook(v) {
  if (v) { document.documentElement.dataset.theme = v; store.set({ look: v }); } else { delete document.documentElement.dataset.theme; store.remove('look'); }
}

// ---------- a provider's key ----------
function keyBox(p, again) {
  const box = h('div', 'box'), out = h('div');
  const edit = () => {
    const key = input({ type: 'password', placeholder: 'Paste the key', 'aria-label': 'Key of ' + p.name });
    const save = async (b, anyway) => {
      out.replaceChildren();
      const got = await busy(b, 'Checking…', () => options('key', { provider: p.id, key: key.value, anyway }));
      if (!got.ok) { out.replaceChildren(say(got.message, 'bad')); if (got.can_save) out.append(row(btn('Save it anyway', 'ghost sm', (e) => save(e.currentTarget, true)))); return; }
      const first = !currentProvider() || !currentProvider().linked;
      await again(got.message);
      if (first) chooseProvider(p.id);
    };
    const f = h('form', 'ax-form', null, { on: { submit: (e) => { e.preventDefault(); save(f.querySelector('.main')); } } });
    f.append(key, out, row(h('button', 'main', 'Save', { type: 'submit' }), p.docs_url && btn('Get a key', 'ghost', () => openTab(p.docs_url)), p.key_set && btn('Cancel', 'ghost', show)));
    box.replaceChildren(h('div', null, p.key_set ? 'New key' : 'This provider needs a key'), note('Kept only on this computer. Axon tries it first, then every Axon here can use it.'), f);
    queueMicrotask(() => key.focus());          // once the box is on the page
  };
  const show = () => {
    out.replaceChildren();
    const test = btn('Check it', 'ghost sm', async () => { const got = await busy(test, 'Checking…', () => options('key/test', { provider: p.id })); out.replaceChildren(say(got.message, got.ok ? 'good' : 'bad')); });
    const drop = sure('Remove', 'ghost sm bad', async () => { const got = await options('key/remove', { provider: p.id }); if (got.ok) again(got.message); else out.replaceChildren(say(got.message, 'bad')); });
    box.replaceChildren(h('div', null, 'A key is set'), note('It is in ' + p.key_from + '.'), out, row(test, btn('Replace', 'ghost sm', edit), drop));
  };
  if (p.key_set) show(); else edit();
  return box;
}

// ---------- saved details ----------
const COMMON = ['full name', 'email', 'phone', 'date of birth', 'street', 'city', 'postcode', 'country', 'company', 'job title', 'website', 'linkedin'];
function drawDetails(body, got, said) {
  const list = group(), out = h('div');
  const change = async (what, text) => { const now = await options('details', what); if (now.ok) { body.replaceChildren(); drawDetails(body, now, text); } else out.replaceChildren(say(now.message, 'bad')); };
  const edit = (key, value) => {
    const isFile = key.startsWith('file:'), k = input({ placeholder: isFile ? 'resume' : 'phone', list: isFile ? null : 'common', maxlength: 60 }, key.replace(/^file:/, '')), v = input({ placeholder: isFile ? '/Users/…/resume.pdf' : '' }, value);
    const f = h('form', 'ax-form box', null, { on: { submit: (e) => { e.preventDefault(); const name = (isFile ? 'file:' : '') + k.value.trim(); change({ set: { [name]: v.value }, unset: value && name !== key ? [key] : [] }, 'Saved.'); } } });
    f.append(field(isFile ? 'What it is' : 'Name', k), field(isFile ? 'Full path of the file' : 'Value', v), out, row(h('button', 'main', 'Save', { type: 'submit' }), btn('Cancel', 'ghost', () => { body.replaceChildren(); drawDetails(body, got); })));
    form.replaceChildren(f);
    (key.replace(/^file:/, '') ? v : k).focus();
    f.scrollIntoView({ block: 'nearest' });
  };
  for (const d of got.details) {
    const r = opt({ text: d.key.replace(/^file:/, ''), small: d.value, icon: d.key.startsWith('file:') ? 'file' : 'person' });
    r.append(iconBtn('edit', 'Change ' + d.key, () => edit(d.key, d.value), 'icon sm'), iconBtn('trash', 'Remove ' + d.key, () => change({ unset: [d.key] }, 'Removed.'), 'icon sm'));
    list.append(r);
  }
  const form = h('div'), names = h('datalist', null, null, { id: 'common' });
  for (const c of COMMON) names.append(h('option', null, null, { value: c }));
  body.append(note('Axon fills forms with these, so you do not type them again. They are kept ' + got.kept + '.'), names);
  if (said) body.append(say(said, 'good'));
  if (got.details.length) body.append(list);
  body.append(form, out, row(btn('Add a detail', got.details.length ? 'ghost' : 'main', () => edit('', '')), btn('Add a file to upload', 'ghost', () => edit('file:', ''))),
    note('Passwords, codes and card numbers are never saved or filled in.'));
}

// ---------- memory ----------
function drawMemory(body, got, said) {
  const out = h('div'), form = h('div'), reload = async (text) => { const now = await options('memory'); if (!sheet.contains(body)) return; body.replaceChildren(); if (now.error) body.append(say(now.error, 'bad')); else drawMemory(body, now, text); };
  const send = async (path, what, text) => { const r = await options('memory/' + path, what); if (r.ok) reload(text); else out.replaceChildren(say(r.message, 'bad')); };
  const edit = (m) => {
    const ta = h('textarea', null, null, { rows: 4, placeholder: 'For example: I prefer short answers', 'aria-label': 'What Axon should remember' });
    if (m) ta.value = m.body;
    const scope = choose([['global', 'In every chat with Axon'], ['project', 'Only in ' + BROWSER]], 'global', () => {}, 'Where it counts');
    const f = h('form', 'ax-form box', null, { on: { submit: (e) => { e.preventDefault(); if (m) send('update', { scope: m.scope, id: m.id, body: ta.value, expected_sha: m.sha }, 'Saved.'); else send('save', { scope: scope.value, body: ta.value }, 'Axon will remember this.'); } } });
    f.append(ta, m ? '' : field('Where it counts', scope), out, row(h('button', 'main', 'Save', { type: 'submit' }), btn('Cancel', 'ghost', () => form.replaceChildren())));
    form.replaceChildren(f);
    ta.focus();
    f.scrollIntoView({ block: 'nearest' });
  };
  body.append(group(opt({ text: 'Remember by itself', small: 'Axon keeps facts that help in later chats', control: toggle(got.auto, (v) => send('auto', { enabled: v }, v ? 'Axon remembers by itself.' : 'Axon saves only what you add.')) })));
  if (said) body.append(say(said, 'good'));
  body.append(form, out, row(btn('Add something to remember', got.memories.length ? 'ghost' : 'main', () => edit())));
  if (!got.memories.length) { body.append(note('Nothing is saved yet.')); return; }
  body.append(group(got.memories.map((m) => {
    const r = opt({ text: m.name, small: m.body === m.name ? '' : m.body.length > 180 ? m.body.slice(0, 180) + '…' : m.body, icon: m.scope === 'global' ? 'memory' : 'globe' });
    if (!m.cut) r.append(iconBtn('edit', 'Change', () => edit(m), 'icon sm'));
    r.append(iconBtn('trash', 'Delete', (e) => { const b = e.currentTarget; if (!b.textContent) { b.textContent = 'Delete?'; b.className = 'bad sm'; } else send('delete', { scope: m.scope, id: m.id }, 'Deleted. A copy is kept; /memory restore in the terminal brings it back.'); }, 'icon sm'));
    return r;
  })));
}

// ---------- usage ----------
const usageView = { period: '7d', scope: 'all' };
function facts(t) {
  const d = h('dl', 'facts');
  for (const [k, v] of [['Read by the model', tokens(t.input) + ' tokens'], ['of that from the cache', tokens(t.cache_read)], ['Written by the model', tokens(t.output) + ' tokens'], ['Requests', String(t.calls)]]) d.append(h('dt', null, k), h('dd', null, v));
  return d;
}
async function drawUsage(body) {
  const chat = h('div', 'ax-form'), all = h('div', 'ax-form');
  body.append(chat, seg([['today', 'Today'], ['7d', '7 days'], ['30d', '30 days'], ['all', 'All time']], usageView.period, (v) => { usageView.period = v; load(); }, 'Period'), all);
  const load = async () => {
    const id = curChat ? encodeURIComponent(curChat.id) : '';
    const [got, ctx] = await Promise.all([options('usage?period=' + usageView.period + '&scope=' + usageView.scope + '&chat_id=' + id), id ? options('context?chat_id=' + id) : {}]);
    if (!sheet.contains(body)) return;
    if (got.error) { all.replaceChildren(say(got.error, 'bad')); return; }
    const box = h('div', 'box');
    box.append(h('div', 'ax-row', 'This chat'), h('div', 'big', got.chat ? got.chat.cost_text : '$0.00'));
    if (got.chat) box.append(facts(got.chat)); else box.append(note('Nothing has been asked in this chat yet.'));
    if (ctx.total) {
      const full = Math.min(100, Math.round(ctx.total / ctx.window * 100)), m = h('div', 'meter', null, { role: 'img', 'aria-label': full + '% full' }), i = h('i');
      i.style.width = Math.max(1, full) + '%'; m.append(i);
      box.append(m, note(full + '% full: ' + tokens(ctx.total) + ' of ' + tokens(ctx.window) + ' tokens that the model can keep in mind.'), row(btn('Shorten this chat', 'ghost sm', () => { closeSettings(); compactChat(); })));
    }
    chat.replaceChildren(box);
    const sum = h('div', 'box'), top = Math.max(...got.days.map((d) => d.cost), 0);
    sum.append(h('div', 'big', got.total.cost_text));
    if (top > 0 && got.days.length > 1) { const bars = h('div', 'bars', null, { role: 'img', 'aria-label': 'Cost per day' }); for (const d of got.days) { const i = h('i', null, null, { title: d.day + ': ' + d.cost_text }); i.style.height = Math.round(d.cost / top * 100) + '%'; bars.append(i); } sum.append(bars); }
    sum.append(got.total.calls ? facts(got.total) : note('No requests in this time.'));
    all.replaceChildren(sum, seg([['all', 'All of Axon'], ['chrome', 'Only ' + BROWSER]], usageView.scope, (v) => { usageView.scope = v; load(); }, 'Which chats'));
    if (got.total.models.length) all.append(head('By model'), group(got.total.models.map((m) => opt({ text: m.name, small: count(m.calls, 'request') + ', ' + tokens(m.input + m.output) + ' tokens', value: m.cost_text }))));
  };
  await load();
}
async function compactChat(focus) {
  if (!curChat || !chatRecord) { addStep('This chat has nothing to shorten yet.'); return; }
  setWorking('Shortening this chat');
  const got = await options('compact', { chat_id: curChat.id, model: modelSel.model, provider: modelSel.provider, effort: modelSel.effort, focus: typeof focus === 'string' ? focus : '' });
  setWorking(null);
  addStep(got.message + (got.ok && got.after < got.before ? ' ' + tokens(got.before) + ' tokens are now ' + tokens(got.after) + '.' : ''));
}

// ---------- the model sheet ----------
let modelFind = '';
function openModels(find) {
  closePops();
  if (modelSel.providers.length && !linked().length) { openSettings('providers'); return; }
  modelFind = typeof find === 'string' ? find : '';
  drawModels();
  $('modelPop').hidden = false;
  loadModels().then(() => { if (!$('modelPop').hidden) drawModels(); }).catch(() => {});
}
function closeModels() { $('modelPop').hidden = true; if (sheet.hidden) $('prompt').focus(); }
function drawModels() {
  const pr = currentProvider(), box = h('div', null, null, { role: 'dialog', 'aria-label': 'Model' }), top = h('div', 'ax-sheet-head');
  const again = iconBtn('refresh', 'Read the list again', async () => { again.disabled = true; await loadModels(true); drawModels(); });
  top.append(h('strong', null, 'Model'), h('span', 'spacer'), again, iconBtn('close', 'Close', closeModels));
  const provs = h('div', 'provs', null, { role: 'group', 'aria-label': 'Provider' });
  for (const p of linked()) provs.append(h('button', null, p.name, { type: 'button', 'aria-pressed': String(p.id === modelSel.provider), on: { click: () => { chooseProvider(p.id); modelFind = ''; drawModels(); } } }));
  provs.append(iconBtn('plus', '', () => { closeModels(); openSettings('providers'); }, 'add', 'Add'));
  const list = h('div', 'mlist', null, { role: 'radiogroup', 'aria-label': 'Models' }), names = pr ? pr.models : modelSel.models.map((m) => m.id), prices = (pr && pr.prices) || {};
  const pick = (m) => { modelSel.model = m; saveModelChoice(); closeModels(); };
  const draw = () => {
    const want = modelFind.trim().toLowerCase(), hits = names.filter((m) => m.toLowerCase().includes(want));
    if (!want && modelSel.model && !names.includes(modelSel.model)) hits.unshift(modelSel.model);
    list.replaceChildren(...hits.map((m) => {
      const b = h('button', null, null, { type: 'button', role: 'radio', 'aria-checked': String(m === modelSel.model), title: m, on: { click: () => pick(m) } });
      b.append(h('span', 'n', m));
      if (prices[m]) b.append(h('small', null, prices[m]));
      if (m === modelSel.model) b.append(icon('check', 18));
      return b;
    }));
    if (want && !names.some((m) => m.toLowerCase() === want)) { const b = h('button', null, null, { type: 'button', on: { click: () => pick(find.value.trim()) } }); b.append(h('span', 'n', 'Use “' + modelFind.trim() + '”'), h('small', null, 'A model that is not on the list')); list.append(b); }
  };
  const find = input({ placeholder: 'Search ' + count(names.length, 'model'), 'aria-label': 'Search models' }, modelFind), findBox = h('div', 'ax-sheet-find');
  find.addEventListener('input', () => { modelFind = find.value; draw(); });
  find.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing && list.firstChild) list.firstChild.click(); });
  findBox.append(find);
  const effort = h('div', 'effort');
  effort.append(h('span', null, 'Effort'), seg(modelSel.efforts.map((x) => [x, x.charAt(0).toUpperCase() + x.slice(1)]), modelSel.effort, setEffort, 'Effort'));
  box.append(top, provs, findBox, list, effort);
  draw();
  $('modelPop').replaceChildren(box);
  const on = list.querySelector('[aria-checked=true]'), chip = provs.querySelector('[aria-pressed=true]');
  if (on) list.scrollTop = on.offsetTop - list.offsetTop - 60;
  if (chip) provs.scrollLeft = chip.offsetLeft - provs.offsetLeft - 60;
  find.focus({ preventScroll: true });
}
function setEffort(v) { modelSel.effort = v; store.set({ chatEffort: v }).catch(() => {}); drawModelButton(); }
$('modelPop').addEventListener('click', (e) => { if (e.target === $('modelPop')) closeModels(); });
$('modelBtn').addEventListener('click', openModels);

// ---------- menus ----------
async function useSelection() {
  try {
    const tab = await activeTab();
    const res = await chrome.scripting.executeScript({ target: { tabId: tab.id, allFrames: true }, func: () => String(getSelection()) });
    const text = (res.map((r) => r.result).find((s) => s && s.trim()) || '').trim();
    if (text) window.AxonPanel.insertText('About this selected text from ' + (hostOf(tab.url) || 'this page') + ':\n"""' + text.slice(0, 4000) + '"""\n\n');
    else addStep('No text is selected on the page.');
  } catch (e) { addStep('Axon cannot read a selection on this page.'); }
}
const TOOLS = [
  ['bolt', 'Shortcuts', () => window.AxonPanel.tools('shortcuts')], ['calendar', 'Scheduled tasks', () => window.AxonPanel.tools('schedule')],
  ['record', 'Record a workflow', () => window.AxonPanel.tools('record')]];
POP_ITEMS.menu = () => [
  ['model', 'Models and providers', openModels], ['chart', 'Usage and context', go('usage')], ['person', 'Saved details', go('details')], ['memory', 'Memory', go('memory')], null,
  ['plug', 'Connectors and skills', () => window.AxonPanel.library(), { id: 'mLibrary' }], ...TOOLS, null,
  ['globe', 'Sites', go('sites')], ['list', 'Activity', go('activity')], ['sliders', 'Settings', go('home'), { id: 'mSettings' }], null,
  ['pause', 'Stop Axon in all tabs', stopEverywhere, { id: 'mStopAll' }]];
POP_ITEMS.plusMenu = () => [
  ['file', 'File from this computer', () => $('fileInput').click()], ['camera', 'Picture of this page', attachShot], ['select', 'Selected text of this page', useSelection], null, ...TOOLS,
  ['plug', 'Connectors and skills', () => window.AxonPanel.library()]];
POP_ITEMS.approvalPop = () => [
  ['bolt', 'Ask before risky steps', () => setApproval('auto', true), { small: 'Buying, sending and deleting always ask', on: approvalMode === 'auto' }],
  ['shield', 'Ask before every step', () => setApproval('manual', true), { small: 'Each click and field waits for you', on: approvalMode === 'manual' }], null,
  ['globe', 'Sites and what is allowed', go('sites')]];
for (const id in POP_ITEMS) fillMenu($(id), POP_ITEMS[id]());

// ---------- commands ----------
async function copyAnswer() {
  const all = msgs.querySelectorAll('.ax-answer'), last = all[all.length - 1];
  if (!last) { addStep('There is no answer to copy yet.'); return; }
  try { await navigator.clipboard.writeText(last.axText || last.innerText); addStep('The last answer is copied.'); } catch (e) { addStep('It could not be copied.'); }
}
async function exportChat() {
  const text = chatText();
  if (!text) { addStep('There is nothing to save in this chat yet.'); return; }
  await saveFile('axon-chat-' + stamp() + '.md', text, 'text/markdown');
  addStep('This chat is in your downloads.');
}
const COMMANDS = [                 // [name, what it does, run(the words after it), other names]
  ['model', 'Choose the model', (arg) => {
    const has = arg && [currentProvider(), ...linked()].find((p) => p && p.models.includes(arg));
    if (!has) { openModels(arg); return; }
    if (has.id !== modelSel.provider) chooseProvider(has.id);
    modelSel.model = arg; saveModelChoice();
    addStep('The model is now ' + arg + '.');
  }],
  ['provider', 'Providers and their keys', go('providers'), 'providers keys key endpoint'],
  ['effort', 'How long the model thinks: low, medium or high', (arg) => { if (modelSel.efforts.includes(arg)) { setEffort(arg); addStep('Effort is now ' + arg + '.'); } else openModels(); }],
  ['new', 'Start a new chat', newChat, 'clear reset'],
  ['resume', 'Open an earlier chat', () => showHistory(), 'chats history sessions'],
  ['compact', 'Shorten this chat to a summary', compactChat],
  ['usage', 'Cost and tokens of this chat and the last days', go('usage'), 'cost context stats'],
  ['memory', 'What Axon remembers', go('memory')],
  ['details', 'Saved details that forms are filled with', go('details'), 'profile'],
  ['sites', 'What Axon may do on which site', go('sites')],
  ['permissions', 'When Axon asks you', go('approvals'), 'approvals mode'],
  ['connectors', 'Apps and services that Axon can use', () => window.AxonPanel.library('connectors'), 'mcp marketplace plugin plugins'],
  ['skills', 'Skills that Axon can follow', () => window.AxonPanel.library('skills')],
  ['shortcuts', 'Your saved prompts', () => window.AxonPanel.tools('shortcuts')],
  ['schedule', 'Run a prompt at a set time', () => window.AxonPanel.tools('schedule'), 'tasks'],
  ['record', 'Record what you do as a shortcut', () => window.AxonPanel.tools('record')],
  ['copy', 'Copy the last answer', copyAnswer],
  ['export', 'Save this chat as a file', exportChat],
  ['activity', 'Every step Axon did in a page', go('activity')],
  ['stop', 'Stop Axon in all tabs', stopEverywhere],
  ['settings', 'All settings', go('home'), 'config'],
  ['help', 'All commands and keys', go('help'), 'commands kb'],
];
const command = (name) => COMMANDS.find((c) => c[0] === name || (c[3] || '').split(' ').includes(name));
// Runs "/usage" and the like. False: it is a message for the model.
function runCommand(text) {
  const m = /^\/([a-z][a-z-]*)(?:\s+([\s\S]*))?$/i.exec(text), done = () => { $('prompt').value = ''; $('prompt').dispatchEvent(new Event('input', { bubbles: true })); };
  if (!m) return false;
  const c = command(m[1].toLowerCase()), saved = !c && window.AxonPanel.shortcut && window.AxonPanel.shortcut(m[1].toLowerCase());
  if (saved) { $('prompt').value = saved + (m[2] ? '\n' + m[2] : ''); return false; }
  if (!c && m[2]) return false;
  done();
  if (c) c[2]((m[2] || '').trim()); else addStep('There is no command /' + m[1] + '. Type / to see them all.');
  return true;
}

// ---------- nothing said yet ----------
const STARTS = [['form', 'Fill in this form', 'fill-form'], ['summary', 'Summarize this page', 'summarize'], ['table', 'Pull out the tables', 'extract-tables'], ['alert', 'Find out why this page fails', 'find-problems']];
function drawEmpty() {
  const box = $('empty');
  box.replaceChildren();
  const starts = (list) => { const s = h('div', 'starts'); for (const [name, text, run] of list) s.append(iconBtn(name, '', run, 'start', text)); return s; };
  if (!connected) {
    if (connHint) { box.append(h('h1', null, stopped ? 'Axon is stopped' : 'Axon is not running'), h('p', null, connHint)); box.append(row(btn(stopped ? 'Start Axon' : 'Try again', 'main', reconnect), stopped ? null : btn('How to install Axon', 'ghost', () => openTab(AXON_PAGE)))); }
  } else if (modelSel.providers.length && !linked().length) {
    const known = ['anthropic', 'openai', 'gemini', 'openrouter'].map((id) => modelSel.providers.find((p) => p.id === id)).filter(Boolean);
    box.append(h('h1', null, 'Choose who answers'), h('p', null, 'Axon works with the provider you like. Add its key once; it stays on this computer.'),
      starts([...known.map((p) => ['key', p.name, go('provider', p.id)]), ['more', 'All providers', go('providers')]]));
  } else {
    const put = (text) => () => window.AxonPanel.insertText(text, { replace: true });
    if (shownOrigin) box.append(h('h1', null, 'What should we do on this page?'), starts(STARTS.map(([name, text, id]) => [name, text, () => put(window.AxonPanel.shortcut(id))()])));
    else box.append(h('h1', null, 'What can Axon do for you?'), h('p', null, 'Axon cannot work on the page that is open now. Open a website, or let Axon open one.'),
      starts([['search', 'Find something on the web', put('Search the web for ')], ['globe', 'Open a website and do something there', put('Open ')], ['panels', 'Compare my open tabs', () => put(window.AxonPanel.shortcut('compare-tabs'))()]]));
  }
}
drawEmpty();

// ---------- versions ----------
let versionTold = false;
async function versionNote(health) {
  const mine = chrome.runtime.getManifest(), theirs = String(health.panel_version || '');
  if (versionTold || !theirs || theirs === mine.version) return;
  if (mine.update_url && newer(theirs, mine.version)) return;          // from the Chrome Web Store: Chrome updates it by itself
  versionTold = true;
  const box = h('div', 'note');
  if (newer(await diskVersion(), mine.version)) box.append(h('span', null, 'A new version of Axon in ' + BROWSER + ' is ready.'), btn('Update now', 'main sm', () => chrome.runtime.reload()));
  else if (newer(theirs, mine.version)) box.append(h('span', null, 'This panel is older than your Axon. Run axon chrome in a terminal once, then it updates by itself.'));
  else box.append(h('span', null, 'The Axon that is running is older than this panel. Close Axon in the terminal and start it again.'));
  msgs.append(box);
  scrollDown();
}
