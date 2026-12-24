
// ---------- the frame's chat list, view tabs and chat addresses (web-design/DESIGN.md) ----------
//   #/chats   #/chat/<id>[/changes|agents|files|context]
const AX = { rows: [], find: '', list: null, t: 0, panel: '' };
function axSide(logo) {
  AX.list = h('div', { class: 'ax-list' });
  const search = h('input', { type: 'search', class: 'search', placeholder: 'Search chats', 'aria-label': 'Search chats', oninput: () => { AX.find = search.value.trim().toLowerCase(); axDrawChats(); } });
  const links = NAV.filter(navOpen).filter(([id]) => id !== 'chat').map(([id, label]) => h('a', { href: '#/' + id, 'data-nav': id }, label));
  setTimeout(axChats, 0); setInterval(() => { if (!document.hidden) axChats(); }, 15000);
  return h('nav', { 'aria-label': 'Chats', class: 'side-nav ax-side' },
    h('div', { class: 'ax-brand' }, logo, h('b', null, 'Axon'), h('button', { class: 'btn', type: 'button', onclick: async () => { try { const st = await api('/api/chat/new', {}); location.hash = '#/chat/' + encodeURIComponent(st.session); } catch (e) { toast(e.message); } } }, 'New chat')),
    search, AX.list, h('div', { class: 'ax-foot' }, ...links));
}
async function axChats() {
  if (!AX.list || Date.now() - AX.t < 2000) return;
  AX.t = Date.now();
  try { AX.rows = (await api('/api/sessions?fresh=1')).sessions; } catch (e) { return; }   // offline: the list stays as it was
  axDrawChats();
}
function axState(id) {
  const t = UI.tabs.find(x => x.C && x.C.sid === id), st = t && t.C.st;
  if (st && st.asks && st.asks.length) return ['wait', 'Needs your answer'];
  if (st && st.busy) return ['run', 'Working'];
  return ['', ''];
}
function axDrawChats() {
  const hit = AX.rows.filter(r => r.title.toLowerCase().includes(AX.find));
  const had = document.activeElement && document.activeElement.getAttribute('data-chat');
  AX.list.replaceChildren(...(hit.length ? hit.slice(0, 200).map(r => { const [cls, word] = axState(r.id); return h('a', { class: 'ax-chat', href: '#/chat/' + encodeURIComponent(r.id), 'data-chat': r.id }, h('b', null, r.title || 'New chat'), h('small', { class: cls }, word || String(r.updated || '').slice(0, 10))); })
    : [h('p', { class: 'muted' }, AX.rows.length ? 'No chat has these words.' : 'No chats yet.')]));
  axSideMark();
  if (had) AX.list.querySelector('[data-chat="' + CSS.escape(had) + '"]')?.focus();
}
function axChatId() { const C = UI.active && UI.active.C; return (C && C.sid) || (UI.chat && UI.chat.sid) || ''; }
function axSideMark() {
  const id = axChatId(), chat = !!(UI.active && UI.active.route === 'chat');
  document.querySelectorAll('[data-chat]').forEach(a => { if (chat && a.dataset.chat === id) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  document.querySelectorAll('[data-view]').forEach(a => { if (a.dataset.view === AX.panel) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
}
function axViews() {
  const tab = (view, label, cls) => h('a', { href: '#/chat', 'data-view': view, class: cls || '', onclick: (e) => {
    e.preventDefault(); const id = axChatId(); if (!id) { toast('Send a first message, then this view has something to show.'); return; }
    const off = AX.panel === view && innerWidth > 759;
    location.hash = '#/chat/' + encodeURIComponent(id) + (view && !off ? '/' + view : '');
  } }, label);
  return h('nav', { class: 'ax-tabs', 'aria-label': 'Views of this chat' }, tab('', 'Chat', 'ax-narrow'), tab('changes', 'Changes'), tab('agents', 'Agents'), tab('files', 'Files'), tab('context', 'Context'));
}
function axOpenChat(parts) {
  const [sid = '', view = ''] = parts;
  const was = AX.panel; AX.panel = view;
  if (view === 'agents') return viewAgents(sid);
  if (view === 'context') return viewContext('?s=' + encodeURIComponent(sid));
  const done = viewChat(sid);
  if (view === 'changes' || view === 'files') { for (const id of wbOpenIds()) if (id !== view) wbClose(id); wbOpen(view); }
  else if (innerWidth <= 900) wbCloseAll();
  else if (was && wbIsOpen(was)) wbClose(was);                       // Back from a view closes it
  axSideMark();
  return done;
}
