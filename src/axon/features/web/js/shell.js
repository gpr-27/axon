
// ---------- the frame's chat list, view tabs and chat addresses (web-design/DESIGN.md) ----------
//   #/chats   #/chat/<id>[/changes|agents|files|context]
const AX = { rows: [], find: '', away: false, list: null, t: 0, full: 0, panel: '', sub: '' };
function axSide(logo) {
  AX.list = h('div', { class: 'ax-list' });
  const search = h('input', { type: 'search', class: 'search', placeholder: 'Search chats', 'aria-label': 'Search chats', oninput: () => { AX.find = search.value.trim().toLowerCase(); axDrawChats(); } });
  const links = NAV.filter(navOpen).filter(([id]) => id !== 'chat').map(([id, label]) => h('a', { href: '#/' + id, 'data-nav': id }, svgIcon(ICONS[id]), label));
  setTimeout(axChats, 0); setInterval(() => { if (!document.hidden) axChats(); }, 5000);
  return h('nav', { 'aria-label': 'Chats', class: 'side-nav ax-side' },
    h('div', { class: 'ax-brand' }, logo, h('b', null, 'Axon'), h('button', { class: 'btn', type: 'button', onclick: async () => { try { const st = await api('/api/chat/new', {}); location.hash = '#/chat/' + encodeURIComponent(st.session); } catch (e) { toast(e.message); } } }, wbIco('plus'), 'New chat')),
    search, AX.list, h('div', { class: 'ax-foot' }, ...links),
    h('a', { class: 'ax-tochats', href: '#/chats' }, '\u2039 Chats'), h('div', { class: 'ax-sects', id: 'ax-sects' }));
}
// While Settings is open the list holds its sections.
function axSettingsList(tab) {
  document.getElementById('ax-sects')?.replaceChildren(...settingsFor().map(([k, label, href]) => h('a', { href: href || '#/settings/' + k, 'aria-current': k === tab ? 'page' : null }, label)));
}
async function axChats() {
  if (!AX.list || Date.now() - AX.t < 2000) return;
  AX.t = Date.now();
  const here = axChatId(), full = AX.t - AX.full > 14000 || (!!here && !AX.rows.some(r => r.id === here)); if (full) AX.full = AX.t;       // states every time; the folder is read again less often
  try { AX.rows = (await api('/api/sessions' + (full ? '?fresh=1' : ''))).sessions; } catch (e) { return; }   // offline: the list stays as it was
  axDrawChats();
}
const AX_STATE = { wait: 'Needs your answer', run: 'Working' };
// The server knows every chat it runs; a chat this page follows live is newer than the last poll.
function axState(r) {
  const t = UI.tabs.find(x => x.C && x.C.sid === r.id && x.C.es), st = t && t.C.st;
  const s = st ? (st.asks && st.asks.length ? 'wait' : st.busy ? 'run' : '') : r.state || '';
  return [s, AX_STATE[s] || ''];
}
// After a rename or a delete the list is read again at once.
function axReload() { AX.t = 0; AX.full = 0; return axChats(); }
// The word of a chat changed: the list and the tab's title follow at once, not with the next poll.
function axStateSeen(C) { const w = axState({ id: C.sid })[0]; if (w === C.word) return; C.word = w; axDrawChats(); axTitle(); }
// The browser tab says it from afar: (!) a chat needs an answer, a dot while one works, a tick when one ended while you were away.
function axTitle() {
  if (!UI.active || !UI.active.title || AXN.flashT) return;
  const words = UI.tabs.filter(t => t.C).map(t => t.C.word);
  const t = (words.includes('wait') ? '(!) ' : words.includes('run') ? '\u25CF ' : AXN.done ? '\u2713 ' : '') + UI.active.title + ' \u00B7 Axon'; if (document.title !== t) document.title = t;
}
async function axPatch(r, patch, said) {
  if (!(await mgPatch(r.id, patch))) return;
  await axReload(); const k = Object.keys(patch)[0];
  if (said) mgNotice(said, { actions: [['Undo', () => axPatch(r, { [k]: !patch[k] })]] });
}
function axChatMenu(anchor, r) {
  wbMenu(anchor, [
    { label: 'Rename\u2026', need: 'chat', run: async () => { const title = await mgRename(r.id, r.title); if (!title) return; const t = UI.tabs.find(x => x.C && x.C.sid === r.id); if (t) { t.C.meta = Object.assign(t.C.meta || {}, { title }); setTabTitle(t, title.slice(0, 26)); wbTitleSync(); } axReload(); } },
    { label: r.starred ? 'Remove star' : 'Star', hint: r.starred ? '' : 'Keeps it at the top', need: 'chat', run: () => axPatch(r, { starred: !r.starred }) },
    { label: r.archived ? 'Move back to the list' : 'Archive', hint: r.archived ? '' : 'Out of the list, nothing deleted', need: 'chat', run: () => axPatch(r, { archived: !r.archived }, r.archived ? '' : 'Archived. It is under Archived, below the list.') },
    { label: 'Export or share\u2026', run: () => shareModal({ kind: 'session', id: r.id }) },
    { label: 'Delete', need: 'control', cls: 'danger', run: () => { const was = axChatId() === r.id; mgDelete([r.id], { after: (d, back) => { if (was) location.hash = back ? '#/chat/' + encodeURIComponent(r.id) : '#/chats'; axReload(); } }); } }]);
}
function axRow(r) {
  const [cls, word] = axState(r), name = realName(r.title) || 'New chat';
  return h('div', { class: 'ax-item' },
    h('a', { class: 'ax-chat', href: '#/chat/' + encodeURIComponent(r.id), 'data-chat': r.id, title: name }, h('b', null, r.starred ? h('span', { class: 'ax-star', role: 'img', 'aria-label': 'Starred' }, '\u2605 ') : null, name), h('small', { class: cls }, word || (r.updated ? age(r.updated) : ''))),
    h('button', { class: 'ax-more', type: 'button', 'data-more': r.id, 'aria-haspopup': 'menu', 'aria-label': 'Actions for ' + name, onclick: (e) => axChatMenu(e.currentTarget, r) }, wbIco('more')));
}
// What needs an answer first, then the starred, then the newest. A search also looks through the archive.
function axDrawChats() {
  if (!AX.list) return;
  const rank = (r) => axState(r)[0] === 'wait' ? 0 : r.starred ? 1 : 2, put = (r) => r.archived && !axState(r)[0], away = AX.rows.filter(put).length;
  if (!away) AX.away = false;
  const hit = AX.rows.filter(r => r.title.toLowerCase().includes(AX.find) && (AX.find || !!put(r) === AX.away)).sort((a, b) => rank(a) - rank(b));
  const held = document.activeElement, had = held && ['data-chat', 'data-more'].find(k => held.hasAttribute(k)), hadId = had && held.getAttribute(had);
  AX.list.replaceChildren(...(hit.length ? hit.slice(0, 200).map(axRow) : [h('p', { class: 'muted' }, AX.find ? 'No chat has these words in its name.' : 'No chats yet.')]),
    ...(hit.length > 200 ? [h('a', { class: 'ax-all', href: '#/sessions' }, 'All ' + hit.length.toLocaleString() + ' chats')] : []),
    ...(away && !AX.find ? [h('button', { class: 'ax-all', type: 'button', onclick: () => { AX.away = !AX.away; axDrawChats(); } }, AX.away ? '\u2039 Back to the chats' : 'Archived (' + away + ')')] : []));
  axSideMark();
  if (had) AX.list.querySelector('[' + had + '="' + CSS.escape(hadId) + '"]')?.focus();
}
function axChatId() { const C = UI.active && UI.active.C; return (C && C.sid) || (UI.chat && UI.chat.sid) || ''; }
function axSideMark() {
  const id = axChatId(), chat = !!(UI.active && UI.active.route === 'chat');
  document.querySelectorAll('[data-chat]').forEach(a => { if (chat && a.dataset.chat === id) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  document.querySelectorAll('[data-view]').forEach(a => { if (chat && a.dataset.view === AX.panel) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
}
function axViews() {
  const tab = (view, label, cls) => h('a', { href: '#/chat', 'data-view': view, class: cls || '', onclick: (e) => {
    e.preventDefault(); const id = axChatId();
    if (!id) {      // a new chat: the project's files and changes are there already
      if (!view) { wbCloseAll(); location.hash = '#/chat'; }
      else if (view !== 'files' && view !== 'changes') { toast('Send a first message, then this view has something to show.'); return; }
      else { wbToggle(view); AX.panel = wbIsOpen(view) ? view : ''; }
      axSideMark(); return;
    }
    const off = AX.panel === view && innerWidth > 759;
    location.hash = '#/chat/' + encodeURIComponent(id) + (view && !off ? '/' + view : '');
  } }, label);
  return h('nav', { class: 'ax-tabs', 'aria-label': 'Views of this chat' }, tab('', 'Chat', 'ax-narrow'), tab('changes', 'Changes'), tab('agents', 'Agents'), tab('files', 'Files'), tab('context', 'Context'));
}
function axOpenChat(parts) {
  const [sid = '', view = '', sub = ''] = parts;
  const was = AX.panel; AX.panel = view; AX.sub = sub;
  const done = viewChat(sid);
  if (view === 'changes' || view === 'files' || view === 'agents' || view === 'context') { for (const id of wbOpenIds()) if (id !== view) wbClose(id); wbOpen(view); }
  else if (innerWidth <= 900) wbCloseAll();
  else if (was && wbIsOpen(was)) wbClose(was);                       // Back from a view closes it
  axSideMark();
  return done;
}
