// Axon in Chrome: connectors (MCP servers), skills and plugins. The same catalog and installer as the terminal's
// /marketplace, so whatever you add here every Axon session can use. Plain script loaded after sidepanel.js.
(function () {
  'use strict';
  let started = false;
  function boot() {
    if (started || !window.AxonPanel) return;
    started = true;
    try { init(window.AxonPanel); } catch (e) { console.error('axon library', e); }
  }
  window.addEventListener('axon-panel-ready', boot);
  document.addEventListener('DOMContentLoaded', boot);
  if (document.readyState !== 'loading') setTimeout(boot, 0);

  const TABS = [['connectors', 'Connectors'], ['skills', 'Skills'], ['plugins', 'Plugins']];
  const BLURB = {
    connectors: 'Connectors let Axon use other apps and services (GitHub, Slack, databases, search) as tools.',
    skills: 'Skills are saved instructions Axon follows for a kind of task.',
    plugins: 'Plugins bundle skills, connectors and commands together.',
  };

  function h(tag, cls, text, attrs) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    if (attrs) for (const k of Object.keys(attrs)) {
      if (k === 'on') for (const e of Object.keys(attrs.on)) n.addEventListener(e, attrs.on[e]);
      else n.setAttribute(k, attrs[k]);
    }
    return n;
  }

  function init(P) {
    const $ = (id) => document.getElementById(id);
    let tab = 'connectors', query = '', data = null, busy = '', note = '', timer = 0, asking = null;

    const sheet = h('div', 'ax-sheet lib-sheet', null, { hidden: true, role: 'dialog', 'aria-label': 'Connectors, skills and plugins' });
    const head = h('div', 'ax-sheet-head');
    const tabs = h('div', 'ax-tabs', null, { role: 'tablist' });
    const tabBtns = {};
    for (const [k, label] of TABS) {
      tabBtns[k] = h('button', 'ax-tab', label, { type: 'button', role: 'tab', on: { click: () => { tab = k; query = ''; search.value = ''; asking = null; note = ''; data = null; load(); } } });
      tabs.appendChild(tabBtns[k]);
    }
    const close = h('button', 'icon', '×', { type: 'button', 'aria-label': 'Close', title: 'Close', on: { click: () => { sheet.hidden = true; } } });
    head.append(tabs, h('span', 'spacer'), close);
    const search = h('input', null, null, { type: 'text', placeholder: 'Search', 'aria-label': 'Search', spellcheck: 'false', autocomplete: 'off' });
    search.addEventListener('input', () => { query = search.value; clearTimeout(timer); timer = setTimeout(load, 250); });
    const body = h('div', 'ax-sheet-body');
    sheet.append(head, h('div', 'lib-search', null), body);
    sheet.children[1].appendChild(search);
    document.body.appendChild(sheet);

    async function call(path, opts) {
      try {
        const r = await P.api(path, opts);
        const j = await r.json().catch(() => ({}));
        return r.ok ? j : { ok: false, error: j.error || 'Axon could not do that. Try again.' };
      } catch (e) { return { ok: false, error: 'Axon is not reachable. Check that it is running, then try again.' }; }
    }
    async function load() {
      busy = 'loading'; render();
      const j = await call('/browser/library?tab=' + tab + '&q=' + encodeURIComponent(query));
      busy = '';
      if (j.error) { data = null; note = j.error; } else data = j;
      render();
    }
    async function act(what, payload, okText) {
      busy = payload.id; note = ''; render();
      const j = await call('/browser/library/' + what, { method: 'POST', body: JSON.stringify({ tab, ...payload }) });
      note = (j.ok === false ? (j.message || j.error) : (j.message || okText || '')) || '';
      asking = null;
      await load();
      const waits = ((data && data.mine) || []).some((m) => m.signed_out && (j.installed || [payload.id]).includes(m.name));
      if (j.ok !== false && what === 'install') P.addNote && P.addNote('Added "' + payload.id + '". ' + (waits ? 'Sign in once to use it.' : 'New chats can use it right away.'));
    }
    async function signIn(m, together) {
      busy = m.name; note = ''; render();
      const j = await call('/browser/library/signin', { method: 'POST', body: JSON.stringify({ tab, id: m.name, together: !!together }) });
      busy = '';
      if (!j.url) { note = j.message || j.error || 'There is no sign-in page.'; render(); return; }
      try { chrome.tabs.create({ url: j.url }); } catch (e) { note = 'The sign-in page could not be opened.'; render(); return; }
      note = 'Sign in in the new tab.'; render();
      for (let i = 0; i < 200 && !sheet.hidden && tab === 'connectors'; i++) {        // until the list says it worked, or why not
        await new Promise((r) => setTimeout(r, 3000));
        const now = await call('/browser/library?tab=connectors&q=' + encodeURIComponent(query));
        const row = (now.mine || []).find((x) => x.name === m.name);
        if (now.error || (row && row.signed_out && !row.problem)) continue;
        data = now; note = row && row.problem ? row.problem : 'Signed in.'; render();
        return;
      }
    }

    function linked(tag, text) {        // a step with its addresses as links
      const el = h(tag);
      for (const part of text.split(/(https:\/\/[^\s]+[^\s.,)])/)) {
        el.append(part.startsWith('https://') ? h('a', null, new URL(part).hostname, { href: part, target: '_blank', rel: 'noopener noreferrer' }) : part);
      }
      return el;
    }
    function entryRow(e) {
      const row = h('div', 'lib-row');
      const top = h('div', 'ax-row');
      top.append(h('strong', null, e.name || e.id));
      if (e.verified) top.append(h('span', 'lib-tag', 'verified'));
      if (e.transport) top.append(h('span', 'lib-tag', e.transport === 'stdio' ? 'runs on this computer' : 'web'));
      top.append(h('span', 'spacer'));
      if (e.installed) top.append(h('span', 'lib-tag on', 'added'));
      else if (e.usable) {
        const needs = (e.needs || []).filter((n) => n.required);
        const b = h('button', 'ax-primary', busy === e.id ? 'Adding…' : 'Add', { type: 'button', disabled: busy ? 'disabled' : null });
        if (!busy) b.removeAttribute('disabled');
        b.addEventListener('click', () => { if (needs.length || (e.steps || []).length) { asking = asking === e.id ? null : e.id; render(); } else act('install', { id: e.id }, 'Added.'); });
        top.append(b);
      }
      row.append(top, h('div', 'lib-desc', e.description || ''));
      if (e.note && !e.installed) row.append(h('div', 'lib-help', e.note));
      if (e.sign_in && e.usable && !e.installed) row.append(h('div', 'lib-help', 'You sign in once after adding it.'));
      if (asking === e.id) row.append(keyForm(e));
      return row;
    }
    function keyForm(e) {
      const f = h('form', 'lib-form');
      if ((e.steps || []).length) { const ol = h('ol', 'lib-steps'); for (const s of e.steps) ol.append(linked('li', s)); f.append(ol); }
      const picks = (e.includes || []).map((m) => {
        const box = h('input', null, null, { type: 'checkbox', value: m.id }), lab = h('label', 'lib-pick');
        box.checked = true; lab.append(box, m.name); f.append(lab); return box;
      });
      const inputs = {};
      for (const n of e.needs || []) {
        const lab = h('label', null, n.help || n.name);
        const i = h('input', null, null, { type: 'password', autocomplete: 'off', spellcheck: 'false', 'aria-label': n.help || n.name, placeholder: n.name });
        if (n.required) i.required = true;
        inputs[n.name] = i; lab.appendChild(i); f.appendChild(lab);
      }
      if (Object.keys(inputs).length) f.appendChild(h('div', 'lib-help', 'Saved only on this computer, in your Axon settings folder.'));
      f.appendChild(h('button', 'ax-primary', 'Add', { type: 'submit' }));
      f.addEventListener('submit', (ev) => {
        ev.preventDefault();
        const env = {};
        for (const k of Object.keys(inputs)) env[k] = inputs[k].value.trim();
        const only = picks.filter((b) => b.checked).map((b) => b.value);
        if (picks.length && !only.length) { picks[0].focus(); return; }
        act('install', { id: e.id, env, only }, 'Added.');
      });
      return f;
    }
    function mineRow(m) {
      const row = h('div', 'lib-row');
      const top = h('div', 'ax-row');
      top.append(h('strong', null, m.name));
      const from = { plugin: 'from a plugin', bundled: 'built in', project: 'this project', local: 'this project' }[m.scope];       // 'user': everywhere, not worth a word
      if (from) top.append(h('span', 'lib-tag', from));
      top.append(h('span', 'spacer'));
      if (!m.managed) {
        top.append(h('button', 'ghost', m.enabled ? 'Turn off' : 'Turn on', { type: 'button', on: { click: () => act('toggle', { id: m.name, enabled: !m.enabled }) } }));
      }
      if (!m.managed) top.append(h('button', 'ghost', 'Remove', { type: 'button', on: { click: () => { if (row.dataset.sure) act('remove', { id: m.name }); else { row.dataset.sure = '1'; row.querySelector('.lib-rm').textContent = 'Really remove?'; } } } }));
      const rm = top.lastChild; if (rm && rm.textContent === 'Remove') rm.classList.add('lib-rm');
      row.append(top);
      if (m.description) row.append(h('div', 'lib-desc', m.description));
      if (!m.enabled) row.append(h('div', 'lib-help', 'Off: Axon will not use it.'));
      if (m.signed_out) {
        const line = h('div', 'ax-row');
        line.append(h('span', 'lib-help', 'Axon can use it after you sign in.'), h('span', 'spacer'), h('button', 'ax-primary', 'Sign in', { type: 'button', on: { click: () => signIn(m) } }));
        row.append(line);
      }
      return row;
    }

    function render() {
      for (const [k] of TABS) tabBtns[k].classList.toggle('on', k === tab);
      body.textContent = '';
      body.append(h('div', 'lib-blurb', BLURB[tab]));
      if (note) body.append(h('div', 'lib-note', note, { role: 'status' }));
      if (busy === 'loading' && !data) { body.append(h('div', 'ax-empty', 'Loading…')); return; }
      if (!data) { body.append(h('button', 'ghost', 'Try again', { type: 'button', on: { click: load } })); return; }
      const mine = data.mine || [];
      if (mine.length && !query) {
        body.append(h('div', 'lib-h', 'Yours'));
        const out = mine.filter((m) => m.signed_out && m.group), first = out.find((m) => out.some((o) => o !== m && o.group === m.group));
        if (first) body.append(h('button', 'ax-primary', 'Sign in to all ' + out.filter((o) => o.group === first.group).length + ' at once', { type: 'button', on: { click: () => signIn(first, true) } }));
        for (const m of mine) body.append(mineRow(m));
      }
      body.append(h('div', 'lib-h', query ? 'Results' : 'Browse'));
      const entries = (data.entries || []).filter((e) => !(e.installed && !query));
      if (!entries.length) body.append(h('div', 'ax-empty', query ? 'Nothing matches that search.' : 'You have added everything on this list.'));
      for (const e of entries) body.append(entryRow(e));
      if (data.total > (data.entries || []).length) body.append(h('div', 'ax-empty', 'Showing the first ' + data.entries.length + ' of ' + data.total + '. Search to narrow it.'));
    }

    function open(k) { tab = k || tab; sheet.hidden = false; search.value = ''; query = ''; asking = null; note = ''; load(); }
    const menu = $('menu');
    if (menu) {
      const item = h('button', null, 'Connectors & skills', { type: 'button', role: 'menuitem', id: 'mLibrary', on: { click: () => { menu.hidden = true; open(); } } });
      const first = $('mSites');
      menu.insertBefore(item, first || menu.firstChild);
    }
    const plus = $('plusMenu');
    if (plus) plus.appendChild(h('button', null, 'Connectors & skills', { type: 'button', role: 'menuitem', on: { click: () => { plus.hidden = true; open(); } } }));
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !sheet.hidden) { sheet.hidden = true; e.stopPropagation(); } }, true);
  }
})();
