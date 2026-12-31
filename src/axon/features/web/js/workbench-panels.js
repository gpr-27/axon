
// ---------- panel: terminal (real PTY, several tabs) ----------
function wbTerminal(P) {
  const T = { tabs: [], cur: null, n: 0, ok: false, consent: false };
  const strip = h('div', { class: 'wtabs', role: 'tablist' }); const host = h('div', { class: 'wterms' });
  P.body.append(host);
  const plus = h('button', { class: 'wpb', type: 'button', title: 'New terminal', 'aria-label': 'New terminal', 'aria-haspopup': 'menu', onclick: (e) => wbMenu(e.currentTarget, [{ label: 'Shell on this computer', run: () => start('shell') }, { label: 'Axon in a terminal', run: () => start('axon') }]) }, wbIco('plus'));
  const full = h('button', { class: 'wpb', type: 'button', title: 'Move this terminal to a full tab', 'aria-label': 'Move to a full tab', onclick: () => { const t = T.tabs.find(x => x.id === T.cur); if (t) { location.hash = '#/terminal/' + encodeURIComponent(t.id); wbClose('terminal'); } } }, wbIco('pop'));
  const dots = h('button', { class: 'wpb', type: 'button', title: 'More', 'aria-label': 'More', 'aria-haspopup': 'menu', onclick: (e) => wbMenu(e.currentTarget, [{ label: 'Close this terminal', disabled: !T.cur, run: () => closeTerm(T.cur) }, { label: 'Close all terminals', disabled: !T.tabs.length, run: () => T.tabs.slice().forEach(t => closeTerm(t.id)) }], { alignRight: true }) }, wbIco('more'));
  const head = () => P.setHead([strip], [plus, dots, full]);
  const drawTabs = () => {
    strip.replaceChildren(...T.tabs.map(t => h('div', { class: 'wtab' + (t.id === T.cur ? ' on' : ''), role: 'tab', 'aria-selected': String(t.id === T.cur) },
      h('button', { type: 'button', class: 'wtl', onclick: () => select(t.id), title: t.title }, t.title), h('button', { type: 'button', class: 'wtx', 'aria-label': 'Close ' + t.title, onclick: () => closeTerm(t.id) }, '×'))));
    if (!T.tabs.length) strip.replaceChildren(h('span', { class: 'wt-none' }, 'Terminal'));
  };
  const select = (id) => { T.cur = id; for (const t of T.tabs) t.box.hidden = t.id !== id; drawTabs(); const t = T.tabs.find(x => x.id === id); if (t) setTimeout(() => { t.view.fit(); t.view.focus(); }, 30); };
  const closeTerm = async (id) => { const i = T.tabs.findIndex(t => t.id === id); if (i < 0) return; const t = T.tabs[i]; await api('/api/term/close', { id }).catch(() => { }); t.view.destroy(); t.box.remove(); T.tabs.splice(i, 1);
    if (T.cur === id) T.cur = T.tabs.length ? T.tabs[Math.max(0, i - 1)].id : null; if (T.cur) select(T.cur); else { drawTabs(); empty(); } };
  const start = async (kind) => {
    try {
      const s = await api('/api/term/start', { kind, cols: 90, rows: 28, initial: '', theme: curTheme() });
      const box = h('div', { class: 'wterm' }); host.querySelector('.wt-empty')?.remove(); host.append(box); const t = { id: s.id, title: (kind === 'axon' ? 'Axon ' : 'Terminal ') + (++T.n), box };
      t.view = termView(box, s.id, { bar: false, onTitle: (x) => { if (x && x.length < 28 && t.title !== x) { t.title = x; drawTabs(); } } }); T.tabs.push(t); select(s.id);
    } catch (e) { toast(e.message); }
  };
  const empty = () => {
    if (host.querySelector('.wt-empty')) return;
    if (!T.ok) {   // no PTY here (Windows, say): the line-based Shell runs inside this same panel
      if (!T.lineShell) { T.lineShell = true; host.append(h('p', { class: 'muted fp-note', title: T.why || '' }, 'A full terminal is not available on this system. This runs one command at a time.')); UI.building = { cleanup: [], pane: host, route: 'shell' }; mountShell(host); P.setHead(null, []); }
      return;
    }
    host.append(h('div', { class: 'wt-empty' }, h('strong', null, 'A shell on this computer'),
      h('p', { class: 'muted' }, 'This is a real shell in ', h('b', null, T.cwd || ''), '. What you type runs with your own permissions, with no shell guard and no approval step. Open one only if you want that.'),
      h('div', { class: 'formrow' }, h('button', { class: 'btn primary', onclick: () => start('shell') }, 'Open a shell'), h('button', { class: 'btn', onclick: () => start('axon') }, 'Axon in a terminal'))));
  };
  P.onShow = () => { const t = T.tabs.find(x => x.id === T.cur); if (t) setTimeout(() => { t.view.fit(); }, 30); };
  P.onClose = () => { /* shells keep running: the panel only hides; closing a tab ends its shell */ };
  head(); drawTabs();
  return api('/api/term/list').then(a => { T.ok = a.available; T.why = a.reason; T.cwd = a.cwd; empty(); }).catch(e => { P.body.append(errorBox(e.message)); });
}
// ---------- panel: files (the one place for the project tree) ----------
// Uses the virtual tree of dash_js_files (drag into the chat, multi-select, right-click menu, A key, git marks, huge folders).
function wbFiles(P) {
  const input = h('input', { type: 'search', class: 'fp-q', placeholder: 'Filter, or ? to search in files', 'aria-label': 'Filter files' });
  const colBtn = h('button', { class: 'wpb', type: 'button', title: 'Collapse all folders', 'aria-label': 'Collapse all', onclick: () => { TREE.open = new Set(); TREE.rows = treeFlatten(); treePaint(); } }, wbIco('collapse'));
  const modeBtn = h('button', { class: 'wpb', type: 'button', title: 'Show a flat list or the tree', 'aria-label': 'List or tree', 'aria-pressed': 'false', onclick: () => { TREE.list = !TREE.list; modeBtn.setAttribute('aria-pressed', String(TREE.list)); TREE.rows = treeFlatten(); treePaint(); } }, wbIco('list'));
  const vp = h('div', { class: 'vlist' }); const inner = h('div', { class: 'vinner' }); const win = h('div', { class: 'vwin' }); inner.append(win); vp.append(inner);
  Object.assign(TREE, { vp, win, inner });
  const res = h('div', { class: 'sres fp-res', hidden: true });
  const ctl = h('div', { class: 'fp-ctl' }, h('button', { class: 'btn', type: 'button', onclick: () => folderChooser() }, 'Change folder'), h('button', { class: 'btn', type: 'button', title: 'Reload the tree', onclick: () => P.refresh() }, 'Reload'),
    h('label', { class: 'muted fp-ign' }, h('input', { type: 'checkbox', checked: TREE.ignored, onchange: (e) => { TREE.ignored = e.target.checked; P.refresh(); } }), 'ignored files'));
  P.body.append(ctl, h('label', { class: 'fp-find' }, wbIco('search'), input), vp, res);
  vp.addEventListener('scroll', () => requestAnimationFrame(treePaint));
  new ResizeObserver(() => treePaint()).observe(vp);
  const showRes = (kids) => { res.replaceChildren(...kids); res.hidden = !kids.length; vp.hidden = !!kids.length; };
  const hit = (f) => h('a', Object.assign({ class: 'hit', href: '#/files/' + encodeURIComponent(f), draggable: 'true', title: 'Drag into the chat to attach' }, axDragProps([f])), h('b', null, f.split('/').pop()), h('span', { class: 'muted' }, f));
  let tm = 0;
  const grep = async () => {
    const q = input.value.trim().slice(1).trim(); if (q.length < 2) { showRes([]); return; }
    try { const d = await api('/api/files/grep?q=' + encodeURIComponent(q)); showRes(d.matches.length ? d.matches.slice(0, 200).map(m => h('a', Object.assign({ class: 'hit', href: '#/files/' + encodeURIComponent(m.path), draggable: 'true', title: m.path + ':' + m.line + '  (drag into the chat to attach the file)' }, axDragProps([m.path])), h('b', null, m.path.split('/').pop() + ':' + m.line), h('span', { class: 'muted' }, m.text))).concat(d.skipped_large ? [h('p', { class: 'muted fp-note' }, d.skipped_large + ' large file' + (d.skipped_large === 1 ? ' was' : 's were') + ' not searched.')] : []) : [h('p', { class: 'muted fp-note' }, d.skipped_large ? 'Nothing found. ' + d.skipped_large + ' large file' + (d.skipped_large === 1 ? ' was' : 's were') + ' not searched.' : 'Nothing found.')]); } catch (er) { toast(er.message); }
  };
  input.addEventListener('input', () => { clearTimeout(tm); const v = input.value; showRes([]); if (v.trim().startsWith('?')) { tm = setTimeout(grep, 350); return; } TREE.filter = v; TREE.rows = treeFlatten(); treePaint(); });
  input.addEventListener('keydown', async (e) => { const v = input.value.trim(); if (e.key !== 'Enter' || v.startsWith('?') || !v) return; try { const d = await api('/api/files/search?q=' + encodeURIComponent(v)); showRes(d.files.length ? d.files.slice(0, 200).map(hit) : [h('p', { class: 'muted fp-note' }, 'No file matches.')]); } catch (er) { toast(er.message); } });
  P.refresh = async () => { await treeReload(); };
  P.onShow = () => { if (!TREE.cache['']) P.refresh(); else { TREE.rows = treeFlatten(); treePaint(); } };
  P.setHead(null, [colBtn, modeBtn]);
  return P.refresh();
}
// ---------- panel: changes (working tree) ----------
const CH = { mode: 'working', base: '', files: [], open: new Set(), diffs: {}, q: '', data: null, err: '', loading: false, fixed: null, notes: new Map(), at: null };
const chKey = (path, r) => path + ':' + r.t + ':' + r.n;
// Every comment on the diff goes in one message, each with the line it is about.
function chMessage(notes) {
  return 'Please address these comments on the changes:\n' + [...notes].map(c =>
    '\n' + c.path + ':' + c.n + (c.t === 'add' ? ' (added line' : c.t === 'del' ? ' (removed line' : ' (line') + ': `' + c.line.trim().slice(0, 200) + '`)\n' + c.text).join('\n');
}
const CH_FILE_H = 30, CH_LINE_H = 19;
function wbLang(path) { const e = (path.split('.').pop() || '').toLowerCase(); return ({ py: 'python', js: 'js', mjs: 'js', ts: 'js', tsx: 'js', jsx: 'js', json: 'json', md: 'md', sh: 'sh', zsh: 'sh', yml: 'yaml', yaml: 'yaml', toml: 'toml', go: 'go', rs: 'rust', c: 'c', h: 'c', cpp: 'c', java: 'java', rb: 'ruby', sql: 'sql' })[e] || 'text'; }
function wbRows(d) {
  const rows = (d.rows || []).slice(0, 3000).map(r => ({ t: r.kind === 'meta' ? 'note' : r.kind, n: r.kind === 'del' ? r.old : (r.new != null ? r.new : r.old), text: r.text }));
  if ((d.rows || []).length > 3000 || d.truncated) rows.push({ t: 'note', text: 'Diff cut here. Open the file in the viewer to see the rest.' });
  return rows;
}
function wbChanges(P) {
  const search = h('input', { type: 'search', class: 'ch-q', placeholder: 'Filter files', 'aria-label': 'Filter changed files', hidden: true });
  const scroller = h('div', { class: 'ch-scroll' }); const inner = h('div', { class: 'ch-inner' }); scroller.append(inner);
  const sticky = h('div', { class: 'ch-sticky', hidden: true });
  const note = h('div', { class: 'ch-note', hidden: true });
  const bar = h('div', { class: 'ch-notes', hidden: true });
  P.body.append(search, note, axCheckpoints(P), h('div', { class: 'ch-wrap' }, sticky, scroller), bar);
  const drawNotes = () => {
    const at = CH.at, n = CH.notes.size; bar.hidden = !at && !n; bar.replaceChildren();
    if (at) {
      const had = CH.notes.get(chKey(at.path, at));
      const inp = h('input', { type: 'text', class: 'search', value: had ? had.text : '', placeholder: 'Comment on ' + at.path.split('/').pop() + ' line ' + at.n, 'aria-label': 'Comment on ' + at.path + ' line ' + at.n });
      const done = () => { CH.at = null; drawNotes(); paint(); };
      inp.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.stopPropagation(); done(); } });
      bar.append(h('form', { onsubmit: (e) => { e.preventDefault(); const text = inp.value.trim(); if (text) CH.notes.set(chKey(at.path, at), Object.assign({ text }, at)); else CH.notes.delete(chKey(at.path, at)); done(); } },
        inp, h('button', { class: 'mini', type: 'submit' }, had ? 'Save' : 'Add'), h('button', { class: 'mini', type: 'button', onclick: done }, 'Cancel')));
      setTimeout(() => inp.focus(), 0);
    }
    if (n) bar.append(h('div', { class: 'ch-send' }, h('span', { title: [...CH.notes.values()].map(c => c.path + ':' + c.n + '  ' + c.text).join('\n') }, axPlural(n, 'comment')),
      h('button', { class: 'mini', type: 'button', onclick: () => { CH.notes.clear(); CH.at = null; drawNotes(); paint(); } }, 'Clear'),
      h('button', { class: 'btn primary', type: 'button', onclick: send }, 'Send to chat')));
  };
  const send = () => {
    const text = chMessage(CH.notes.values()), t = axChatTab();
    if (!t || !t.C.sendBtn) { lsSet('axon-prefill', text); location.hash = '#/chat'; }
    else {
      if (UI.active !== t) location.hash = t.hash || '#/chat';
      const draft = t.C.ta.value.trim(); t.C.prefill((draft ? '\n\n' : '') + text);      // a half written message is not sent for you
      if (draft) toast('The comments are under what you had typed. Send it when ready.'); else t.C.sendBtn.click();
    }
    CH.notes.clear(); CH.at = null; drawNotes(); paint();
  };
  let flat = [], offs = [0], total = 0;
  const visible = () => { const q = CH.q.toLowerCase().trim(); return q ? CH.files.filter(f => f.path.toLowerCase().includes(q)) : CH.files; };
  const rebuild = () => {
    flat = []; for (const f of visible()) { flat.push({ k: 'file', f }); if (CH.open.has(f.path)) { const d = CH.diffs[f.path]; if (!d) flat.push({ k: 'wait', f }); else if (d.err) flat.push({ k: 'err', f, text: d.err }); else if (!d.rows.length) flat.push({ k: 'empty', f, text: d.note }); else for (const r of d.rows) flat.push({ k: 'line', f, r }); } }
    offs = [0]; for (const x of flat) offs.push(offs[offs.length - 1] + (x.k === 'file' ? CH_FILE_H : CH_LINE_H)); total = offs[offs.length - 1]; inner.style.height = total + 'px'; paint();
  };
  const fileRow = (f, st) => {
    const dir = f.path.includes('/') ? f.path.slice(0, f.path.lastIndexOf('/')) : ''; const name = f.path.split('/').pop(); const cls = f.code === 'U' || f.code === 'A' ? 'new' : f.code === 'D' ? 'del' : 'mod';
    const open = CH.open.has(f.path);
    const r = h('div', { class: 'ch-file ' + cls + (st ? ' stuck' : ''), role: 'button', tabindex: '0', 'aria-expanded': String(open), title: f.path + (f.staged ? ' (staged)' : '') },
      h('span', { class: 'fp-chev' + (open ? ' open' : '') }, wbIco('chev')), h('span', { class: 'ftm' }, (name.split('.').pop() || '').slice(0, 3)),
      h('span', { class: 'ch-name' }, name), dir ? h('span', { class: 'ch-dir' }, dir) : null, f.staged ? h('span', { class: 'ch-st', title: 'Staged' }, 'staged') : null, h('span', { style: 'flex:1' }),
      f.added ? h('span', { class: 'cadd' }, '+' + f.added) : null, f.removed ? h('span', { class: 'cdel' }, '−' + f.removed) : null,
      h('button', { class: 'wpb sm', type: 'button', title: 'Open in the viewer', 'aria-label': 'Open ' + name, onclick: (e) => { e.stopPropagation(); location.hash = '#/files/' + encodeURIComponent(f.path) + (f.code !== 'U' ? '?diff=1' : ''); } }, wbIco('external')),
      h('button', { class: 'wpb sm', type: 'button', title: 'More', 'aria-label': 'More for ' + name, 'aria-haspopup': 'menu', onclick: (e) => { e.stopPropagation(); chMenu(e.currentTarget, f); } }, wbIco('more')));
    r.addEventListener('click', () => toggle(f)); r.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(f); } });
    return r;
  };
  const chMenu = (anchor, f) => wbMenu(anchor, [
    f.staged ? { label: 'Unstage', run: () => act(f, 'unstage') } : { label: 'Stage', run: () => act(f, 'stage') },
    { label: 'Discard changes…', cls: 'danger', run: async () => { if (await wbConfirm('Discard changes to ' + f.path + '?', f.code === 'U' ? 'This file is new. Discarding deletes it from disk and cannot be undone.' : 'The file goes back to the last commit. Your edits are lost and this cannot be undone.', 'Discard', true)) act(f, 'discard', true); } },
    '-', { label: 'Copy path', run: () => axCopy(f.path) }, { label: 'Add to chat', run: () => axAddToChat([f.path]) }], { alignRight: true });
  const act = async (f, action, confirm) => { try { await api('/api/workbench/stage', { path: f.path, action, confirm: !!confirm, code: f.code }); delete CH.diffs[f.path]; GIT_CACHE.t = 0; await P.refresh(true); } catch (e) { toast(e.message); } };
  const toggle = async (f) => { if (CH.open.has(f.path)) { CH.open.delete(f.path); rebuild(); return; } CH.open.add(f.path); rebuild(); await loadDiff(f); };
  const loadDiff = async (f) => {
    try { const d = await api('/api/workbench/diff?path=' + encodeURIComponent(f.path) + '&mode=' + CH.mode + '&ref=' + encodeURIComponent(CH.base) + '&code=' + encodeURIComponent(f.code)); CH.diffs[f.path] = { rows: wbRows(d), trunc: d.truncated, lang: wbLang(f.path), note: d.note }; }
    catch (e) { CH.diffs[f.path] = { err: e.message, rows: [] }; }
    rebuild();
  };
  const lineRow = (x, top) => {
    const r = x.r; const el = h('div', { class: 'ch-line ' + r.t, style: 'top:' + top + 'px;height:' + CH_LINE_H + 'px' });
    if (r.t === 'hunk' || r.t === 'note') { el.append(h('span', { class: 'ln' }), h('span', { class: 'lt' }, r.text)); return el; }
    const key = chKey(x.f.path, r);
    if (CH.notes.has(key)) { el.classList.add('noted'); el.title = CH.notes.get(key).text; }
    el.append(h('button', { class: 'ln', type: 'button', title: 'Comment on this line', 'aria-label': 'Comment on line ' + r.n, onclick: () => { CH.at = { path: x.f.path, t: r.t, n: r.n, line: r.text }; drawNotes(); } }, String(r.n)), h('span', { class: 'lm' }, r.t === 'add' ? '+' : r.t === 'del' ? '−' : ' '), h('span', { class: 'lt' }, hlLine(r.text, (CH.diffs[x.f.path] || {}).lang || 'text')));
    return el;
  };
  const paint = () => {
    const top = scroller.scrollTop, hgt = scroller.clientHeight || 600;
    let lo = 0, hi = flat.length; while (lo < hi) { const m = (lo + hi) >> 1; if (offs[m + 1] <= top) lo = m + 1; else hi = m; }
    const from = Math.max(0, lo - 6); const els = [];
    for (let i = from; i < flat.length && offs[i] < top + hgt + 200; i++) {
      const x = flat[i]; let el;
      if (x.k === 'file') { el = fileRow(x.f); el.style.top = offs[i] + 'px'; el.style.height = CH_FILE_H + 'px'; }
      else if (x.k === 'line') el = lineRow(x, offs[i]);
      else { el = h('div', { class: 'ch-line note', style: 'top:' + offs[i] + 'px;height:' + CH_LINE_H + 'px' }, h('span', { class: 'ln' }), h('span', { class: 'lt' }, x.k === 'wait' ? 'Loading the diff…' : x.k === 'empty' ? (x.text || 'No textual changes (binary file, mode change or empty).') : x.text)); }
      els.push(el);
    }
    inner.replaceChildren(...els);
    // sticky header: the file whose open diff covers the top edge
    let owner = null; for (let i = Math.min(lo, flat.length - 1); i >= 0; i--) { if (flat[i].k === 'file') { owner = flat[i].f; if (offs[i] < top) break; owner = null; break; } }
    const f0 = flat[Math.min(lo, flat.length - 1)];
    if (owner && CH.open.has(owner.path) && f0 && f0.k !== 'file') { sticky.hidden = false; sticky.replaceChildren(fileRow(owner, true)); } else sticky.hidden = true;
  };
  let raf = 0; scroller.addEventListener('scroll', () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; paint(); }); });
  new ResizeObserver(() => paint()).observe(scroller);
  search.addEventListener('input', () => { CH.q = search.value; rebuild(); });
  const head = () => {
    const d = CH.data || {}; const label = d.label || 'working tree';
    const big = (d.added || 0) + (d.removed || 0) > 5000 || CH.files.length > 200;
    const cmp = h('button', { class: 'ch-cmp', type: 'button', 'aria-haspopup': 'menu', title: 'What to compare', onclick: async (e) => {
      const anchor = e.currentTarget; let br = []; try { br = (await api('/api/workbench/branches')).branches; } catch (er) { /* none */ }
      wbMenu(anchor, [{ head: 'Compare against' }, { label: 'Working tree (all changes)', on: CH.mode === 'working', run: () => setMode('working') }, { label: 'Staged changes', on: CH.mode === 'staged', run: () => setMode('staged') }, { label: 'Last commit', on: CH.mode === 'commit', run: () => setMode('commit') },
        ...(br.length ? ['-', { head: 'Branches' }, ...br.slice(0, 30).map(b => ({ label: b.name, on: CH.mode === 'branch' && CH.base === b.name, run: () => setMode('branch', b.name) }))] : [])]); } },
      h('span', null, label), wbIco('chevd'));
    const sb = h('button', { class: 'wpb', type: 'button', title: 'Filter files', 'aria-label': 'Filter files', onclick: () => { search.hidden = !search.hidden; if (!search.hidden) search.focus(); else { CH.q = ''; search.value = ''; rebuild(); } } }, wbIco('search'));
    const rf = h('button', { class: 'wpb', type: 'button', title: 'Refresh', 'aria-label': 'Refresh', onclick: () => P.refresh(true) }, wbIco('reload'));
    P.setHead([cmp, big ? h('span', { class: 'ch-chip', title: (d.added || 0) + ' lines added, ' + (d.removed || 0) + ' removed in ' + CH.files.length + ' files. Diffs load one file at a time.' }, 'Large diff') : null], [sb, rf]);
  };
  const setMode = (m, b) => { CH.mode = m; CH.base = b || ''; CH.diffs = {}; CH.open = new Set(); P.refresh(true); };
  P.refresh = async (force) => {
    if (CH.loading && !force) return; CH.loading = true;
    try {
      const d = await api('/api/workbench/changes?mode=' + CH.mode + '&ref=' + encodeURIComponent(CH.base)); CH.data = d; CH.files = d.files || []; CH.err = '';
      for (const p of [...CH.open]) { if (!CH.files.find(f => f.path === p)) { CH.open.delete(p); delete CH.diffs[p]; } else { delete CH.diffs[p]; } }
      note.hidden = true;
      if (!d.repo) { note.hidden = false; note.textContent = 'This folder is not a git repository, so there is nothing to compare. Axon’s own edits for this chat are listed in the Progress panel.'; }
      else if (!CH.files.length) { note.hidden = false; note.textContent = CH.mode === 'working' ? 'The working tree is clean: no changes since the last commit.' : 'No differences for this comparison.'; }
      head(); rebuild(); for (const p of [...CH.open]) { const f = CH.files.find(x => x.path === p); if (f) loadDiff(f); }
      wbChangesSummary(d); if (P.cpRefresh) P.cpRefresh();
    } catch (e) { note.hidden = false; note.textContent = e.message; }
    CH.loading = false;
  };
  P.onShow = () => { P.refresh(true); };
  head(); drawNotes();
  return P.refresh(true);
}
let WB_CHG = null;
function wbSyncGit(d) {   // keep the header chip's branch and count in step with the Changes figures
  const g = state.ws && state.ws.git; if (!g || !g.repo || !d || !d.repo || d.target !== 'working') return;
  const n = (d.files || []).length; if (g.changed !== n || (d.branch && g.branch !== d.branch)) { g.changed = n; if (d.branch) g.branch = d.branch; drawChip(); }
}
function wbChangesSummary(d) { WB_CHG = d; if (d.target === 'working') wbSyncGit(d); if (UI.chat) drawRail(UI.chat); }
function wbRefreshChanges(force) { const n = WB.nodes.changes; if (n && n.P.refresh && wbIsOpen('changes')) n.P.refresh(force); }
// ---------- panel: browser (preview of local dev servers) ----------
const BR = { url: '', frame: null, ports: [] };
function wbNormalizeUrl(raw) {
  let s = (raw || '').trim(); if (!s) return { err: 'Type an address, for example 3000 or localhost:5173.' };
  if (/\s/.test(s)) return { err: 'That is not a web address.' };   // Chrome's URL() accepts a space in a host and encodes it
  if (/^:?\d{2,5}$/.test(s)) s = 'http://localhost:' + s.replace(':', '');
  else if (/^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/.*)?$/i.test(s)) s = 'http://' + s;
  else if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = (/^[\w-]+(\.[\w-]+)+/.test(s) ? 'https:' + '//' : 'http:' + '//') + s;
  let u; try { u = new URL(s); } catch (e) { return { err: 'That is not a web address.' }; }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return { err: 'Only http and https addresses can be opened.' };
  const loop = u.protocol === 'http:' && (u.hostname === 'localhost' || u.hostname === '127.0.0.1') && u.port;
  const own = loop && u.port === String(location.port) && (u.hostname === location.hostname || u.hostname === 'localhost' || u.hostname === '127.0.0.1');
  return { url: u.href, frame: !!loop && !own, own: !!own };
}
function wbBrowser(P) {
  const input = h('input', { type: 'text', class: 'br-url', placeholder: 'localhost:3000', 'aria-label': 'Address', spellcheck: 'false', autocomplete: 'off' });
  const msg = h('div', { class: 'br-msg' }); const chips = h('div', { class: 'br-ports' });
  const stage = h('div', { class: 'br-stage' }, h('div', { class: 'wt-empty' }, h('strong', null, 'Preview a local app'), h('p', { class: 'muted' }, 'Type the address of a dev server running on this computer (localhost or 127.0.0.1 with a port). Any that Axon finds are listed above. It opens in a sandboxed frame.')));
  const reload = h('button', { class: 'wpb', type: 'button', title: 'Reload', 'aria-label': 'Reload', onclick: () => {
    if (!BR.frame) return; const u = new URL(BR.url); u.searchParams.set('reload', Date.now());      // the same address could come from the browser's cache, which keeps the page as it was before a change
    BR.frame.src = u.href; } }, wbIco('reload'));
  const ext = h('button', { class: 'wpb', type: 'button', title: 'Open in a new tab', 'aria-label': 'Open in a new tab', onclick: () => { if (BR.url) window.open(BR.url, '_blank', 'noopener,noreferrer'); } }, wbIco('external'));
  P.body.append(h('div', { class: 'br-bar' }, h('form', { class: 'br-form', onsubmit: (e) => { e.preventDefault(); go(input.value); } }, input), reload, ext), chips, msg, stage);
  const go = (raw) => {
    const r = wbNormalizeUrl(raw); msg.textContent = '';
    if (r.err) { msg.textContent = r.err; return; }
    if (r.own) { msg.textContent = 'That is this Axon page itself. It cannot be shown inside itself.'; return; }
    if (!r.frame) { input.value = r.url; BR.url = r.url; window.open(r.url, '_blank', 'noopener,noreferrer'); msg.textContent = 'Opened in a new tab. Most websites refuse to be shown inside another page, and only local dev servers (http on localhost or 127.0.0.1 with a port) are previewed here.'; return; }
    BR.url = r.url; input.value = r.url;
    const f = h('iframe', { class: 'br-frame', src: r.url, title: 'Preview of ' + r.url, sandbox: 'allow-scripts allow-forms allow-same-origin allow-popups allow-modals', referrerpolicy: 'no-referrer', loading: 'eager' });
    BR.frame = f; stage.replaceChildren(f); msg.textContent = 'If the frame stays blank, the app may refuse to be framed or is not running. Use Open in a new tab.';
  };
  const drawPorts = () => { chips.replaceChildren(...BR.ports.map(p => h('button', { class: 'br-chip', type: 'button', title: p.command + ' (pid ' + p.pid + ') is listening on port ' + p.port, onclick: () => go('localhost:' + p.port) }, ':' + p.port, h('span', { class: 'muted' }, p.command)))); chips.hidden = !BR.ports.length; };
  const poll = async () => { try { BR.ports = (await api('/api/workbench/ports')).ports; drawPorts(); } catch (e) { /* none */ } };
  poll(); const iv = setInterval(() => { if (wbIsOpen('browser') && !document.hidden) poll(); }, 7000);
  P.onClose = () => { /* keep the page loaded while hidden */ };
  P.setHead(null, []); if (BR.url) input.value = BR.url;
}
// ---------- small panels with real data ----------
function wbTasks(P) {
  // Scheduled tasks first (tasksMount), then what runs in the background of this chat.
  const bgNode = () => {
    const bg = ((UI.chat && UI.chat.st) || {}).background || [];
    return h('div', null, ...(bg.length ? bg.map(b => h('div', { class: 'row' }, h('span', { class: 'dot ' + (b.status === 'running' ? 'running' : 'finished') }), h('span', { class: 't', title: b.command || b.title }, b.title), h('span', { class: 'muted' }, b.status === 'running' ? b.doing || b.kind : b.state || b.status),
      b.status === 'running' ? h('button', { class: 'mini', onclick: async () => { try { await api('/api/shell/bg/kill', { id: b.id, session: UI.chat.sid }); toast('Stopped'); refreshState(UI.chat, true); } catch (e) { toast(e.message); } } }, 'Stop') : null)) : [h('p', { class: 'muted' }, 'Nothing is running in the background.')]));
  };
  const holder = h('div'); tasksMount(P, holder);
  const redrawBg = () => holder.replaceChildren(bgNode());
  const baseRedraw = P.redraw; P.redraw = () => { redrawBg(); if (baseRedraw) baseRedraw(); }; redrawBg();
}
function wbPlan(P) {
  const draw = () => {
    const todos = ((UI.chat && UI.chat.st) || {}).todos || [];
    P.body.replaceChildren(h('div', { class: 'wp-pad' }, ...(todos.length ? todos.map(t => h('div', { class: 'todo ' + (t.status === 'completed' ? 'done' : t.status === 'in_progress' ? 'now' : '') }, h('span', null, t.status === 'completed' ? '✓' : t.status === 'in_progress' ? '▶' : '○'), h('span', null, t.status === 'in_progress' && t.active ? t.active : t.content))) : [h('p', { class: 'muted' }, 'No plan yet. Axon writes one for multi-step work.')])));
  };
  P.onShow = draw; P.redraw = draw; draw();
}
function wbMemory(P) {
  const draw = () => {
    const files = (WB.ctx && WB.ctx.lists && WB.ctx.lists.memory_files) || [];
    P.body.replaceChildren(h('div', { class: 'wp-pad' }, ...(files.length ? files.map(f => h('div', { class: 'row' }, h('span', { class: 't', title: f.name }, f.name), h('span', { class: 'muted' }, f.scope), h('span', { class: 'num' }, '~' + tok(f.tokens)))) : [h('p', { class: 'muted' }, 'No memory files are loaded.')]),
      h('p', { class: 'muted' }, h('a', { href: '#/memory' }, 'Open the Memory page'), ' to edit them. Token counts are estimates.')));
  };
  P.onShow = draw; P.redraw = draw; draw();
}
function hooksView(list, problems) {
  const warn = (problems || []).map(t => h('div', { class: 'bad hk-warn' }, t));
  if (!list.length) return [...warn, h('p', { class: 'muted' }, 'No hooks are running.'), h('p', { class: 'muted' }, 'A hook is a command that runs on an event such as PreToolUse. Add one under "hooks" in .axon/settings.json, then reopen this panel.')];
  const by = {}; list.forEach(k => { (by[k.event] = by[k.event] || []).push(k); });
  const out = [...warn, h('p', { class: 'muted' }, list.length + (list.length === 1 ? ' hook' : ' hooks') + ' across ' + Object.keys(by).length + (Object.keys(by).length === 1 ? ' event' : ' events'))];
  Object.keys(by).forEach(ev => {
    out.push(h('div', { class: 'hk-ev' }, ev));
    by[ev].forEach(k => {
      const bits = [k.type, k.timeout ? k.timeout + 's timeout' : '', k.async ? 'async' : '', k.if ? 'if ' + k.if : '', k.source].filter(Boolean).join(' · ');
      out.push(h('div', { class: 'hk' }, h('b', null, k.matcher && k.matcher !== '*' ? 'matches ' + k.matcher : 'every call'), h('code', null, k.command), k.statusMessage ? h('span', { class: 'muted' }, '“' + k.statusMessage + '”') : null, h('span', { class: 'muted' }, bits)));
    });
  });
  return out;
}
async function wbHooks(P) {
  P.onShow = () => wbHooks(P);
  try { const d = await api('/api/workbench/hooks?session=' + encodeURIComponent((UI.chat && UI.chat.sid) || ''));
    P.body.replaceChildren(h('div', { class: 'wp-pad' }, ...hooksView(d.hooks || [], d.problems || []))); }
  catch (e) { P.body.replaceChildren(errorBox(e.message)); }
}
