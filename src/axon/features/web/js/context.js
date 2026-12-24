
// ---------- context inspector ----------
const CI_ORDER = ['overview', 'messages', 'system_prompt', 'system_tools', 'mcp_tools', 'mcp_instructions', 'skills', 'custom_agents', 'memory_files', 'autocompact', 'free', 'permissions', 'hooks'];
const CI_LABEL = { overview: 'Overview', messages: 'Messages', system_prompt: 'System prompt', system_tools: 'System tools', mcp_tools: 'MCP tools', mcp_instructions: 'MCP server instructions', skills: 'Skills', custom_agents: 'Custom agents', memory_files: 'Memory files', autocompact: 'Autocompact buffer', free: 'Free space', permissions: 'Permissions', hooks: 'Hooks' };
const CI_COLOR = { overview: 'var(--ink2)', messages: 'var(--c-msg)', system_prompt: 'var(--c-prompt)', system_tools: 'var(--c-sys)', mcp_tools: 'var(--c-mcp)', mcp_instructions: 'var(--c-minst)', skills: 'var(--c-skill)', custom_agents: 'var(--c-agent)', memory_files: 'var(--c-mem)', autocompact: 'var(--c-buf)', free: 'transparent', permissions: 'var(--ink2)', hooks: 'var(--ink2)' };
const CI_LANG = { markdown: 'md', md: 'md', bash: 'sh', shell: 'sh', sh: 'sh', zsh: 'sh', python: 'python', py: 'python', json: 'json', yaml: 'yaml', yml: 'yaml', toml: 'toml', js: 'js', javascript: 'js', typescript: 'js', ts: 'js', diff: 'diff', patch: 'diff', go: 'go', rust: 'rust', sql: 'sql', text: 'text' };
const CI = { sid: '', cache: {}, q: '', open: new Set(), rend: new Set(), shown: 150 };
for (const [arr, v] of [[SINGLE_TAB, 'context']]) if (!arr.includes(v)) arr.push(v);
PAGE_TITLE.context = 'Context'; TAB_ICON.context = 'usage';

const ciN = (n) => n == null ? '—' : Number(n).toLocaleString();
const ciHash = (key, sid) => '#/context/' + key + (sid ? '?s=' + encodeURIComponent(sid) : '');
function ciSession(query) {
  const m = /(?:^|&)s=([^&]*)/.exec(query || ''); let sid = m ? decodeURIComponent(m[1]) : '';
  if (!sid && UI.chat && UI.chat.sid) sid = UI.chat.sid;
  if (!sid) { const t = UI.tabs.find(x => x.C && x.C.sid); if (t) sid = t.C.sid; }
  if (!sid) sid = lsGet('ci-sid') || '';
  if (sid) lsSet('ci-sid', sid);
  return sid;
}
// One source line, coloured by language. Diff lines are coloured by their first character; everything else reuses the Files highlighter.
function ciLine(text, lang) {
  const row = h('span', { class: 'ci-ln' });
  if (lang === 'diff') { row.classList.add(text[0] === '+' ? 'add' : text[0] === '-' ? 'del' : text.startsWith('@@') ? 'hunk' : 'ctx'); row.textContent = text || '​'; return row; }
  if (!text) { row.textContent = '​'; return row; }
  row.append(hlLine(text, lang)); return row;
}
// The full text in a code block. Only the first 300 lines are drawn; the rest arrives on request, so a huge body never stalls the page.
function ciCode(text, lang) {
  let src = String(text);
  if (lang === 'json' && src.length < 200000 && src.indexOf('\n') < 0) { try { src = JSON.stringify(JSON.parse(src), null, 2); } catch (e) { /* shown as it is */ } }
  const lines = src.split('\n'); const pre = h('pre', { class: 'ci-code', tabindex: '0', 'aria-label': 'Full text, ' + lines.length + ' lines' });
  const wrap = h('div', { class: 'ci-codewrap' }, pre); let n = 0;
  const more = h('button', { class: 'ci-more', type: 'button' }, '');
  const paint = (to) => { const frag = document.createDocumentFragment(); for (; n < Math.min(lines.length, to); n++) frag.append(ciLine(lines[n], lang)); pre.append(frag); more.hidden = n >= lines.length; more.textContent = 'Show ' + Math.min(500, lines.length - n).toLocaleString() + ' more lines (' + (lines.length - n).toLocaleString() + ' left)'; };
  more.addEventListener('click', () => paint(n + 500));
  paint(300); wrap.append(more); return wrap;
}
function ciBadge(b) {
  const tone = { pinned: 'ok', loaded: 'ok', enabled: 'ok', dropped: 'bad', deny: 'bad', allow: 'ok', ask: 'warn', deferred: 'warn', project: '', user: '' }[b] || '';
  return h('span', { class: 'ci-badge ' + tone }, b);
}
function ciCopy(text) { return h('button', { class: 'ci-btn', type: 'button', onclick: (e) => { axCopy(text).then(() => { const b = e.currentTarget; b.textContent = 'Copied'; setTimeout(() => { b.textContent = 'Copy'; }, 1200); }); } }, 'Copy'); }

function ciBody(it, reload, goto) {
  const box = h('div', { class: 'ci-open' });
  if (it.explain) box.append(h('div', { class: 'ci-explain' }, h('b', null, 'What this does'), h('span', null, it.explain)));
  if ((it.meta || []).length) box.append(h('dl', { class: 'ci-meta' }, ...it.meta.flatMap(([k, v]) => [h('dt', null, k), h('dd', null, String(v == null ? '' : v))])));
  const text = typeof it.body === 'string' ? it.body : '';
  if (text) {
    const lang = CI_LANG[String(it.lang || 'text').toLowerCase()] || 'text'; const isMd = lang === 'md';
    if (isMd && it.kind === 'message') { const seen = CI.seenMsg || (CI.seenMsg = new Set()); if (!seen.has(it.id)) { seen.add(it.id); CI.rend.add(it.id); } }
    const slot = h('div', { class: 'ci-slot' });
    const draw = () => { const rawOn = !isMd || !CI.rend.has(it.id) || text.length > 150000; slot.replaceChildren(rawOn ? ciCode(text, lang) : h('div', { class: 'ci-md', html: mdLite(text) })); };
    const seg = isMd ? h('span', { class: 'ci-seg', role: 'group', 'aria-label': 'Markdown view' }, ...[['Rendered', true], ['Raw', false]].map(([l, r]) => h('button', { type: 'button', 'aria-pressed': String(CI.rend.has(it.id) === r), onclick: (e) => { r ? CI.rend.add(it.id) : CI.rend.delete(it.id); [...e.currentTarget.parentNode.children].forEach(b => b.setAttribute('aria-pressed', String(b === e.currentTarget))); draw(); } }, l))) : null;
    const size = it.size_chars != null ? it.size_chars : text.length; const cut = it.body_truncated;
    box.append(h('div', { class: 'ci-codehead' }, h('span', { class: 'ci-lang' }, String(it.lang || 'text')), h('span', { class: 'ci-size' + (cut ? ' warn' : '') }, cut ? 'Cut at ' + text.length.toLocaleString() + ' of ' + size.toLocaleString() + ' characters to keep this page fast. The rest is not shown here.' : size.toLocaleString() + ' characters, shown in full'), h('span', { style: 'flex:1' }), seg, ciCopy(text)), slot);
    draw();
  } else box.append(h('p', { class: 'ci-none' }, 'This item has no text of its own.'));
  const acts = (it.actions || []).map(a => h('button', { class: 'ci-btn' + (/drop/i.test(a.label) ? ' danger' : ''), type: 'button', title: /drop/i.test(a.label) ? 'Replace with a short stub. The full text is saved to disk.' : /^pin$/i.test(a.label) ? 'Keep this in full, always' : '', onclick: async (e) => {
    e.currentTarget.disabled = true;
    try { const p = Object.assign({ session: CI.sid }, a.payload || {}); if (/\/(pin|unpin)$/.test(a.api || '') && p.target == null && p.id != null) p.target = p.id; const r = await api(a.api, p); toast((r && r.message) || (r && r.ok === false ? 'Not done' : 'Done')); CI.cache = {}; reload(true); } catch (er) { toast(er.message); e.currentTarget.disabled = false; }
  } }, a.label));
  const links = (it.links || []).map(l => h('a', { class: 'ci-btn', href: l.href }, l.label));
  const go = goto ? h('button', { class: 'ci-btn primary', type: 'button', onclick: goto.fn }, goto.label) : null;
  if (acts.length || links.length || go) box.append(h('div', { class: 'ci-acts' }, go, ...links, ...acts));
  return box;
}
function ciCard(it, max, reload, goto) {
  const open = CI.open.has(it.id); const body = h('div', { class: 'ci-bodyslot' });
  const card = h('article', { class: 'ci-card' + (open ? ' open' : ''), 'data-kind': it.kind || 'text', id: 'ci-' + String(it.id).replace(/[^\w-]/g, '_') });
  const head = h('button', { class: 'ci-head', type: 'button', 'aria-expanded': String(open), onclick: () => toggle(!card.classList.contains('open')) },
    h('span', { class: 'ci-chev', 'aria-hidden': 'true' }, '▸'),
    h('span', { class: 'ci-ttl' }, h('span', { class: 'ci-t1' }, it.title || '(untitled)'), it.subtitle ? h('span', { class: 'ci-t2' }, it.subtitle) : null),
    h('span', { class: 'ci-bd' }, ...(it.badges || []).map(ciBadge), it._bm ? h('span', { class: 'ci-badge' }, 'match in text') : null),
    it.tokens != null ? h('span', { class: 'ci-tk' }, h('span', { class: 'num' }, tok(it.tokens)), h('i', { class: 'ci-heat', 'aria-hidden': 'true' }, h('b', { style: 'width:' + Math.max(2, Math.round(100 * it.tokens / (max || 1))) + '%' }))) : h('span', { class: 'ci-tk' }));
  function toggle(on) {
    card.classList.toggle('open', on); head.setAttribute('aria-expanded', String(on)); on ? CI.open.add(it.id) : CI.open.delete(it.id);
    if (on && !body.firstChild) body.append(ciBody(it, reload, goto)); else if (!on) body.replaceChildren();
  }
  card.append(head, body); if (open) body.append(ciBody(it, reload, goto)); card.toggle = toggle;
  return card;
}

async function viewContext(rest) {
  const [path, query] = String(rest || '').split('?'); const first = path.split('/')[0];
  const key = CI_ORDER.includes(first) ? first : 'overview';
  return shell('context', async (pane) => {
    const sid = ciSession(query); CI.sid = sid; CI.q = '';
    const root = h('div', { class: 'ci' }); pane.append(root);
    const side = h('nav', { class: 'ci-side', 'aria-label': 'Context sections' }); const main = h('section', { class: 'ci-main', 'aria-live': 'polite' });
    const select = h('select', { class: 'ci-sel', 'aria-label': 'Context section', onchange: () => { location.hash = ciHash(select.value, sid); } }, ...CI_ORDER.map(k => h('option', { value: k, selected: k === key }, CI_LABEL[k])));
    root.append(h('header', { class: 'ci-top' }, h('div', null, h('h1', null, 'Context inspector'), h('p', { class: 'ci-sub' }, 'Everything the model receives with each request, in the order it counts against the window.')), h('a', { class: 'ci-btn', href: sid ? '#/chat/' + encodeURIComponent(sid) : '#/chat' }, 'Back to chat')), select, h('div', { class: 'ci-grid' }, side, main));
    let data = CI.cache[key] || null; let err = ''; let busy = false; let seq = 0;
    const sections = () => { const any = Object.values(CI.cache).find(d => d && d.sections); return any ? any.sections : null; };
    const drawSide = () => {
      const list = sections(); const win = (data && data.window) || (Object.values(CI.cache).find(d => d && d.window) || {}).window;
      side.replaceChildren(...CI_ORDER.map(k => {
        const s = (list || []).find(x => x.key === k) || (k === 'overview' ? { label: 'Overview' } : { label: CI_LABEL[k] });
        const on = k === key; const used = s.tokens != null && k !== 'overview';
        return h('a', { class: 'ci-sec' + (on ? ' on' : ''), href: ciHash(k, sid), 'aria-current': on ? 'page' : null, 'aria-label': (s.label || CI_LABEL[k]) + (s.tokens != null ? ', ' + ciN(s.tokens) + ' tokens' : '') },
          h('span', { class: 'ci-sq' + (k === 'free' ? ' free' : ''), style: 'background:' + CI_COLOR[k] }),
          h('span', { class: 'ci-sl' }, s.label || CI_LABEL[k], s.count != null && s.count > 0 ? h('em', null, s.count) : null),
          h('span', { class: 'ci-st num' }, k === 'overview' ? '' : s.tokens != null ? tok(s.tokens) : ''),
          used && win ? h('i', { class: 'ci-ub' }, h('b', { style: 'width:' + Math.max(s.tokens ? 2 : 0, Math.min(100, 100 * s.tokens / win)) + '%;background:' + (k === 'free' ? 'var(--line2)' : CI_COLOR[k]) })) : null);
      }));
    };
    const draw = () => {
      drawSide();
      if (!sid) { main.replaceChildren(h('div', { class: 'ci-state' }, h('strong', null, 'No chat to inspect'), h('p', null, 'The inspector reads the live conversation. Open a chat, send a message, then open the Context panel.'), h('a', { class: 'ci-btn primary', href: '#/chat' }, 'Open a chat'))); return; }
      if (err && !data) { main.replaceChildren(h('div', { class: 'ci-state bad', role: 'alert' }, h('strong', null, 'Could not read this section'), h('p', null, err), h('button', { class: 'ci-btn primary', type: 'button', onclick: () => load(true) }, 'Try again'))); return; }
      if (!data) { main.replaceChildren(h('div', { class: 'ci-skel', 'aria-busy': 'true', 'aria-label': 'Loading' }, h('i', { style: 'width:40%;height:22px' }), h('i', { style: 'width:80%' }), ...[0, 1, 2, 3, 4].map(() => h('i', { class: 'card' })))); return; }
      drawMain();
    };
    function drawMain() {
      const d = data; const items = d.items || []; const max = Math.max(1, ...items.map(i => i.tokens || 0));
      const shownItems = [];
      const reload = () => load(true);
      const goto = (it) => { const k = CI_ORDER.find(x => x === it.id || x === it.key) || CI_ORDER.find(x => (CI_LABEL[x] || '').toLowerCase() === String(it.title || '').toLowerCase()); return key === 'overview' && k && k !== 'overview' ? { label: 'Open ' + CI_LABEL[k], fn: () => { location.hash = ciHash(k, sid); } } : null; };
      const stat = h('div', { class: 'ci-stat' }, d.tokens != null ? h('b', { class: 'num' }, ciN(d.tokens)) : null, d.tokens != null ? h('span', null, ' tokens' + (d.pct != null ? ', ' + d.pct + '% of ' + tok(d.window || 0) : '') + (d.estimate ? ', estimated' : '')) : h('span', null, (d.items || []).length + ' entries'));
      const kids = [h('div', { class: 'ci-mh' }, h('div', { class: 'ci-mt' }, h('h2', null, d.title || CI_LABEL[key]), stat), h('p', { class: 'ci-intro' }, d.intro || ''))];
      if (key === 'overview' && d.window && (d.sections || []).length) {
        const segs = d.sections.filter(s => s.tokens && s.key !== 'free');
        kids.push(h('div', { class: 'ci-ov' }, h('div', { class: 'ci-stack', role: 'img', 'aria-label': 'How the context window is divided' }, ...segs.map(s => h('i', { style: 'width:' + Math.max(0.5, 100 * s.tokens / d.window) + '%;background:' + CI_COLOR[s.key], title: s.label + ': ' + ciN(s.tokens) + ' tokens' }))),
          h('div', { class: 'ci-leg' }, ...segs.map(s => h('a', { href: ciHash(s.key, sid) }, h('span', { class: 'ci-sq', style: 'background:' + CI_COLOR[s.key] }), s.label + ' ', h('b', { class: 'num' }, tok(s.tokens)))))));
      }
      const q1 = h('input', { type: 'search', class: 'ci-q', placeholder: 'Search titles and full text', 'aria-label': 'Filter items', value: CI.q, autocomplete: 'off' });
      const list = h('div', { class: 'ci-list' }); const count = h('span', { class: 'ci-count' });
      const cards = [];
      const fill = () => {
        const q = CI.q.trim(); cards.length = 0; list.replaceChildren(); const arr = shownItems; const lim = Math.min(arr.length, CI.shown); let grp = null; const frag = document.createDocumentFragment();
        const sums = {}; for (const i of arr) if (i.group) sums[i.group] = (sums[i.group] || 0) + (i.tokens || 0);
        arr.slice(0, lim).forEach(it => {
          if (it.group && it.group !== grp) { grp = it.group; frag.append(h('div', { class: 'ci-gh' }, h('b', null, grp), h('span', { class: 'ci-gc' }, (n => n + (n === 1 ? ' item' : ' items'))(arr.filter(x => x.group === grp).length)), h('span', { style: 'flex:1' }), sums[grp] ? h('span', { class: 'num ci-gt' }, tok(sums[grp]) + ' tokens') : null)); }
          const c = ciCard(it, max, reload, goto(it)); cards.push(c); frag.append(c);
        });
        if (!arr.length) frag.append(h('div', { class: 'ci-state' }, h('strong', null, q ? 'Nothing matches “' + CI.q + '”' : 'Nothing here'), h('p', null, q ? 'Search covers titles, groups and the full text of every item.' : (d.note || 'This section is empty right now. That is normal when the feature is not in use.'))));
        if (arr.length > lim) frag.append(h('button', { class: 'ci-more wide', type: 'button', onclick: () => { CI.shown += 150; fill(); } }, 'Show ' + Math.min(150, arr.length - lim) + ' more of ' + (arr.length - lim).toLocaleString() + ' remaining items'));
        list.append(frag);
        count.textContent = (q ? arr.length + ' of ' + items.length : items.length) + ' item' + (items.length === 1 ? '' : 's');
      };
      q1.addEventListener('input', () => { CI.q = q1.value; CI.shown = 150; drawMainList(); });
      q1.addEventListener('keydown', (e) => { if (e.key === 'Escape' && q1.value) { q1.value = ''; q1.dispatchEvent(new Event('input')); e.stopPropagation(); } });
      const drawMainList = () => { const qq = CI.q.trim().toLowerCase(); shownItems.length = 0; for (const i of items) { i._bm = false; if (!qq) { shownItems.push(i); continue; } const t = ((i.title || '') + ' ' + (i.subtitle || '') + ' ' + (i.group || '') + ' ' + (i.kind || '') + ' ' + (i.description || '') + ' ' + (i.explain || '') + ' ' + (i.meta || []).map(m => m[1]).join(' ')).toLowerCase(); if (t.includes(qq)) shownItems.push(i); else if (typeof i.body === 'string' && i.body.toLowerCase().includes(qq)) { i._bm = true; shownItems.push(i); } } fill(); };
      const expand = h('button', { class: 'ci-btn', type: 'button', onclick: () => { const all = cards.length && cards.every(c => c.classList.contains('open')); const cap = all ? cards : cards.slice(0, 40); cap.forEach(c => c.toggle(!all)); if (!all && cards.length > 40) toast('Opened the first 40 items. Open the rest one by one to keep the page fast.'); expand.textContent = all ? 'Expand all' : 'Collapse all'; } }, 'Expand all');
      const refresh = h('button', { class: 'ci-btn', type: 'button', onclick: () => load(true), 'aria-label': 'Refresh this section' }, busy ? 'Refreshing…' : 'Refresh');
      kids.push(h('div', { class: 'ci-tools' }, q1, count, h('span', { style: 'flex:1' }), expand, refresh));
      kids.push(list); if (d.note) kids.push(h('p', { class: 'ci-note' }, d.note));
      main.replaceChildren(...kids); main.scrollTop = 0; drawMainList();
    }
    async function load(force) {
      if (!sid) { draw(); return; }
      const mine = ++seq; busy = true; err = '';
      if (!data) draw();
      try { const d = await api('/api/insights/ctxinspect', { session: sid, section: key }); if (mine !== seq) return; CI.cache[key] = d; data = d; }
      catch (e) { if (mine !== seq) return; err = e.message || 'Request failed'; if (data) toast(err); }
      busy = false; if (mine === seq && root.isConnected) draw();
    }
    draw(); await load(false);
  }, { wide: true, hash: ciHash(key, ciSession(query)), title: 'Context' });
}
