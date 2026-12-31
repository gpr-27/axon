
// ---------- chat ----------
const EXPLAIN = {
  Bash: 'Runs a shell command on this computer, in the project folder.', Write: 'Creates a file or overwrites it completely.',
  Edit: 'Changes part of an existing file.', MultiEdit: 'Makes several changes to one file.', NotebookEdit: 'Changes a notebook cell.',
  WebFetch: 'Downloads a web page and reads it.', WebSearch: 'Searches the web.', Task: 'Starts a subagent that works on its own.',
  ExitPlanMode: 'Approves the plan, so the agent may start editing files and running commands.', KillShell: 'Stops a background shell.',
};
function toolSummary(name, inp) {
  for (const k of ['file_path', 'path', 'command', 'pattern', 'query', 'url', 'description', 'prompt', 'plan']) {
    const v = inp && inp[k]; if (typeof v === 'string' && v.trim()) return v.replace(/\s+/g, ' ').slice(0, 110);
  }
  return '';
}
function lineDiff(a, b) {
  if (/^$|\n$/.test(a) && /^$|\n$/.test(b)) { a = a.slice(0, -1); b = b.slice(0, -1); }      // the newline at the end is not a line of its own
  const A = a ? a.split('\n') : [], B = b ? b.split('\n') : []; const n = A.length, m = B.length;
  if (n * m > 400000) return A.map(x => '-' + x).concat(B.map(x => '+' + x));
  const L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = []; let i = 0, j = 0;
  while (i < n && j < m) { if (A[i] === B[j]) { out.push(' ' + A[i]); i++; j++; } else if (L[i + 1][j] >= L[i][j + 1]) out.push('-' + A[i++]); else out.push('+' + B[j++]); }
  while (i < n) out.push('-' + A[i++]); while (j < m) out.push('+' + B[j++]);
  return out;
}
function diffEl(lines, header) {
  const pre = h('pre', { class: 'diff nolink' });
  if (header) pre.append(h('span', { class: 'hdr' }, header));
  const shown = lines.length > 1500 ? lines.slice(0, 1500) : lines;
  for (const ln of shown) pre.append(h('span', { class: ln[0] === '+' ? 'add' : ln[0] === '-' ? 'del' : ln.startsWith('@@') ? 'hunk' : 'ctx' }, ln || ' '));
  if (lines.length > shown.length) pre.append(h('span', { class: 'ctx' }, '... ' + (lines.length - shown.length) + ' more lines'));
  return pre;
}
function pagedPre(text, cls) {
  const wrap = h('div', { class: 'paged' }); const pre = h('pre', { class: cls || 'out' }); wrap.append(pre);
  let shown = 0; const step = 200000;
  const more = h('button', { class: 'more', type: 'button' }, '');
  const fill = (n) => { pre.append(document.createTextNode(text.slice(shown, shown + n))); shown = Math.min(text.length, shown + n); more.hidden = shown >= text.length; more.textContent = 'Show more (' + (text.length - shown).toLocaleString() + ' characters left)'; if (shown >= text.length) more.remove(); };
  more.addEventListener('click', () => { fill(step); linkifyPaths(pre); });
  fill(20000); if (shown < text.length) wrap.append(h('div', { class: 'clipped' }, h('span', null, text.split('\n').length.toLocaleString() + ' lines, ' + text.length.toLocaleString() + ' characters.'), more));
  return wrap;
}
function inputBlock(name, inp) {
  if (typeof inp.old_string === 'string' && typeof inp.new_string === 'string') return diffEl(lineDiff(inp.old_string, inp.new_string), '--- ' + (inp.file_path || inp.path || 'file'));
  if (name === 'Bash' && typeof inp.command === 'string') return pagedPre(inp.command, 'out');
  if (name === 'Write' && typeof inp.content === 'string') return h('div', null, h('div', { class: 'lbl' }, inp.file_path || inp.path || 'file'), pagedPre(inp.content, 'out'));
  const lines = Object.entries(inp || {}).map(([k, v]) => k + ': ' + (typeof v === 'string' ? v : JSON.stringify(v)));
  return pagedPre(lines.join('\n') || '(no input)', 'out');
}
function changesBlock(changes) {
  const box = h('div', { class: 'changes' });
  for (const c of changes) {
    const head = h('summary', null, h('span', { class: 'tn' }, c.kind), h('span', { class: 'ta' }, c.path), h('span', { class: 'ts' }, (c.added != null ? '+' + c.added : '') + ' ' + (c.removed != null ? '-' + c.removed : '')));
    const d = h('details', { class: 'tool' }, head);
    if (c.new != null || c.old != null) d.append(diffEl(lineDiff(c.old || '', c.new || ''), c.path));
    else d.append(h('p', { class: 'muted' }, 'No text diff was recorded for this change.'));
    box.append(d);
  }
  return box;
}
function turnError(msg, C) {
  msg = String(msg || ''); const again = /\/retry\b/.test(msg);
  if (again) msg = msg.replace(/;? \/retry sends it again\./, '.').replace(/; type 'continue' or \/retry to resume\./, '.');      // the button does it
  const box = errorBox(''), acts = h('div', { class: 'acts' });
  box.append(...msg.split(/\n+/).filter(l => l.trim()).map(l => h('p', { html: mdInline(l) })));
  if (/401|403|unauthori[sz]ed|invalid[ _-]*(api)?[ _-]*key|incorrect api key|authentication|forbidden|api key|no api key/i.test(msg)) acts.append(h('a', { class: 'btn', href: '#/settings/providers' }, 'Check the provider and key'));
  if (again && C && C.sid) acts.append(h('button', { class: 'btn', type: 'button', onclick: async (e) => { const b = e.currentTarget; b.disabled = true; try { await runCmd(C, '/retry'); refreshState(C, true); } catch (x) { b.disabled = false; toast(x.message); } } }, 'Try again'));
  if (acts.firstChild) box.append(acts);
  return box;
}
function sendError(msg) { const box = errorBox(msg); box.classList.add('send-err'); return box; }      // goes away with the next try
function notice(text, cls, detail) {
  const n = h('div', { class: 'notice ' + (cls || '') }, text);
  if (detail) { const d = h('details', null, h('summary', null, 'Details')); d.append(pagedPre(detail, 'out')); n.append(d); }
  return n;
}

// The Progress panel follows the active tab: a tab that finishes loading in the background must not take it over.
function claimRail(C, tab) {
  if (!UI.chat || !UI.active || UI.active === tab) { UI.chat = C; return true; }
  return false;
}
// A turn bar that still spins although nothing is running (a turn replayed from the record, or whose end the page never saw).
function settleSpinners(C, busy) {
  if (!C.feed) return;
  if (!busy && C.cur && Date.now() - (C.lastEv || 0) < 3000) return;   // events are still arriving: the state read may be a moment behind
  const live = C.cur && C.cur.art;
  for (const art of C.feed.querySelectorAll('.entry.a')) {
    if (art === live && busy) continue;
    const sp = art.querySelector('.turnbar .spin'); if (!sp) continue;
    sp.remove(); const tl = art.querySelector('.turnbar .tl'); if (tl) tl.textContent = 'ended';
    if (typeof art.querySelectorAll === 'function') {
      art.querySelectorAll('.mk.run, .mk.wait').forEach(m => setMk(m, 'stop'));
      art.querySelectorAll('.fib i.run, .fib i.wait').forEach(i => { i.className = 'stop'; });
      art.querySelectorAll('[data-t0]').forEach(e => { e.removeAttribute('data-t0'); e.textContent = ''; });
      art.querySelectorAll('.approve').forEach(a => a.remove());
      const hd = art.querySelector('.turnbar .tel'); if (hd) hd.textContent = '';
    }
  }
  if (!busy && C.cur) C.cur = null;
}

// The terminal moved to another chat or folder (from here or by itself): the page goes with it.
function liveMoved(C, ev) {
  api('/api/ws').then(w => { state.ws = w; drawChip(); }).catch(() => { });
  if (!ev.session || ev.session === C.sid) return;
  const old = '#/chat/' + encodeURIComponent(C.sid), here = location.hash === old || location.hash === '#/chat' || !location.hash;
  if (C.es) { C.es.close(); C.es = null; } C.runtime = false; C.st = null;
  if (here) { if (C.tab) closeTab(C.tab); location.hash = '#/chat/' + encodeURIComponent(ev.session); }   // closing the last tab sets its own address, so this comes after
}
async function viewChat(sid) {
  // Attached to a terminal, opening a chat continues it there: one conversation, shown in both. If the terminal is busy, the chat opens to read.
  // A tab restored in the background after a reload neither moves the terminal nor takes the page from the tab being opened.
  if (sid && state.ws && state.ws.live && !UI.bg) { try { await api('/api/live/switch', { session: sid }); } catch (e) { /* busy, or no longer there */ } }
  // The plain chat address means the terminal's chat, or the one that is open here: go to that conversation, history included.
  // Without one the page is a new chat, and it stays one: it gets its own session with the first message (ensureChat).
  if (!sid && !UI.bg) { try { const st = await api('/api/chat/state?create=0'); if (st.session) { location.hash = '#/chat/' + encodeURIComponent(st.session); return; } } catch (e) { /* opens below */ } }
  const C = { sid: sid || '', st: null, es: null, seq: 0, cur: null, steps: [], subs: [], chips: {}, closed: false, lastIdx: -1, first: 0,
    cmds: null, runtime: false, meta: null, atBottom: true, hist: [], hpos: -1, files: [], shellMode: false };
  return shell('chat', async (main, tab) => {
    C.tab = tab; tab.C = C;
    onLeave(() => { C.closed = true; if (C.es) C.es.close(); });
    const feed = h('div', { class: 'feed t-' + state.trace, id: 'feed-' + (sid || 'new') });
    C.feed = feed;
    followWire(C, feed);
    const head = h('div', { class: 'chat-head' });
    C.head = head;
    C.dock = h('div', { class: 'ax-dock' }); C.queueEl = h('div', { class: 'ax-queue' });
    const composerEl = buildComposer(C);
    main.append(h('div', { class: 'chat' }, h('div', { class: 'chat-main' }, feed, composerEl)));
    await loadHistory(C);
    await refreshState(C);
    if (claimRail(C, tab)) setStatus(C.st);
    drawHead(C); drawRail(C);
    if (C.meta && C.meta.title) setTabTitle(tab, C.meta.title.slice(0, 26));
    if (C.missing && !C.runtime && !C.feed.children.length) {
      // a saved tab for a chat that was deleted: say so instead of opening an empty chat that would start a new one
      composerEl.hidden = true;
      feed.append(h('div', { class: 'empty-chat', 'data-missing': '1' }, h('h2', null, 'Chat not found'), h('p', { class: 'muted' }, 'This chat was deleted or never saved. Close this tab, or start a new chat.'),
        h('div', { class: 'formrow' }, h('button', { class: 'btn primary', type: 'button', onclick: () => newChat(C) }, 'New chat'), h('button', { class: 'btn', type: 'button', onclick: () => closeTab(tab) }, 'Close tab'))));
    }
    if (!C.feed.children.length) feed.append(emptyChat(C));
    followEnd(C);
    const poll = setInterval(() => { if (!C.closed && C.runtime && !document.hidden) refreshState(C, true); }, 4000);
    tab.cleanup.push(() => clearInterval(poll));      // not onLeave: another tab may be the newest by now
  }, { wide: true, persist: true, key: 'chat:' + (sid || 'new'), hash: '#/chat' + (sid ? '/' + encodeURIComponent(sid) : ''), title: sid ? 'Chat' : 'New chat' });
}

function emptyChat(C) {
  if (typeof welcomeEmptyChat === 'function') return welcomeEmptyChat(C);
  const ws = state.ws || {};
  return h('div', { class: 'empty-chat' }, h('h2', null, 'What should we do in ' + (ws.name || 'this project') + '?'),
    h('p', null, 'Axon works in ', h('b', null, ws.workspace || ''), '. It can read and change files here and run commands, asking you first.'),
    h('div', { class: 'hints' }, h('div', null, h('span', { class: 'kbd' }, '/'), ' commands  ', h('span', { class: 'kbd' }, '@'), ' files  ', h('span', { class: 'kbd' }, '!'), ' shell command'),
      h('div', null, 'Drop or paste files and images into the box. A large paste becomes an attachment.'),
      h('div', null, 'Type while Axon works to steer it; ', h('span', { class: 'kbd' }, 'Stop'), ' interrupts the turn.')));
}

// ----- what is saved, and where the live events go on -----
// A chat is drawn from its record, newest turns first, and the reply says which event number comes next. The stream starts
// there, so nothing is drawn twice and nothing is skipped. Live events that arrive while the record is read wait until it is drawn.
const sessPath = (C, rest) => '/api/session/' + encodeURIComponent(C.sid) + rest;
async function loadHistory(C, redraw) {
  if (!C.sid) return;
  const held = C.loading = [];
  try { await drawSaved(C, redraw); }
  finally { if (C.loading === held) { C.loading = null; for (const [id, ev] of held) liveEvent(C, id, ev); } }
}
// A chat without an answer yet has only a stand-in name with the time in it: the page says "New chat", or the first message.
const realName = (t) => /^New Session \(/.test(t || '') ? '' : t || '';
const chatMeta = (m) => Object.assign(m || {}, { title: realName(m && m.title) });
async function drawSaved(C, redraw) {
  let log = null, page = null, fail = null;
  try { log = await api(sessPath(C, '/events?tail=1')); } catch (e) { if (redraw && !e.status) throw e; }   // no record yet; without a server a page keeps what it shows
  const evs = (log && log.events) || [];
  const old = !!(log && log.has_before);           // the record itself goes further back: the transcript before it comes later
  try { page = await api(sessPath(C, '?limit=' + (old ? 1 : 30) + (evs.length ? '&before_ts=' + (old ? evs[0].ts : log.first_ts) : ''))); } catch (e) { fail = e; if (redraw && !e.status) throw e; }
  if (redraw) clearFeed(C);
  if (log) { C.epoch = log.epoch || ''; C.lastSeq = log.seq || 0; C.streamed = true; }
  C.logFrom = old ? evs[0].seq : 0; C.logTs = evs.length ? log.first_ts : null;
  if (page) {
    C.meta = chatMeta(page.meta);
    if (old || page.has_before) C.feed.append(h('button', { class: 'btn earlier', onclick: (e) => loadEarlier(C, e.target) }, 'Load earlier messages'));
    if (old) C.first = nextIndex(page);
    else { C.first = page.first; C.feed.append(...historyNodes(page.entries, C)); }
    if (page.entries.length) C.lastIdx = page.entries[page.entries.length - 1].i;
    wireHistory(C);
  } else if (/not found/i.test(fail.message)) C.missing = true; else C.feed.append(errorBox(fail.message));
  if (evs.length) {
    replayLog(C, evs);
    if (C.cur) C.cur.art.classList.add('live');      // still running: no Regenerate yet, and its steps stay open
    // the transcript entries of these turns are on the page already: later reads start after them
    try { const t = await api(sessPath(C, '?limit=1')); C.lastIdx = t.total - 1; } catch (e) { /* the next read starts a little earlier */ }
  }
}
function clearFeed(C) { C.feed.replaceChildren(); Object.assign(C, { first: 0, lastIdx: -1, cur: null, steps: [], uses: {}, aps: {}, subBoard: {}, subLive: {} }); }
const nextIndex = (page) => page.entries.length ? page.entries[page.entries.length - 1].i + 1 : 0;   // C.first: the oldest transcript entry on the page
// Older messages: first the rest of the record, then the transcript from before the record began.
async function loadEarlier(C, btn) {
  if (btn.disabled) return; btn.disabled = true;
  try {
    let nodes = [];
    if (C.logFrom) {
      const r = await api(sessPath(C, '/events?before=' + C.logFrom)), evs = r.events;
      const page = await api(sessPath(C, '?limit=1&before_ts=' + (r.has_before && evs.length ? evs[0].ts : r.first_ts)));
      const F = { sid: C.sid, feed: h('div'), replaying: true, steps: [], uses: {}, touched: C.touched || {}, cur: null };
      replayLog(F, evs); settleSpinners(F, false); nodes = [...F.feed.childNodes]; F.feed = C.feed;
      C.logFrom = r.has_before && evs.length ? evs[0].seq : 0; C.first = nextIndex(page); btn.hidden = !C.logFrom && !page.entries.length;
    } else {
      const p = await api(sessPath(C, '?limit=30&before=' + C.first + (C.logTs != null ? '&before_ts=' + C.logTs : '')));
      nodes = historyNodes(p.entries, C); C.first = p.first; btn.hidden = !p.has_before;
    }
    btn.after(...nodes);
  } catch (e) { toast(e.message); } finally { btn.disabled = false; }
}
// Draw the chat again from its record and go on from there: after a restart of the server, or when events were missed.
// The feed is only replaced once the record is here, and the message box is not touched.
async function resync(C) {
  if (C.resyncing || C.closed) return; C.resyncing = true;
  const bottom = C.atBottom;
  try {
    if (C.es) { C.es.close(); C.es = null; }
    await loadHistory(C, true);
    if (!C.feed.children.length) C.feed.append(emptyChat(C));
    if (bottom) followEnd(C);
  } catch (e) { console.warn('resync', e); } finally { C.resyncing = false; }      // no answer: the state poll finds out again
  await refreshState(C, true);
}
function replayLog(C, events) {
  C.replaying = true;
  try {
    for (const rec of events) {
      const d = Object.assign({}, rec.data, { type: rec.type, ts: rec.ts, seq: rec.seq, parent: rec.parent });
      for (const k of Object.keys(d)) { const v = d[k]; if (v && typeof v === 'object' && v.$blob) { d[k] = v.head; d['blob_' + k] = { id: v.$blob, len: v.len }; } }
      try { applyEvent(C, d); } catch (e) { console.warn('replay', rec.type, e); }
    }
  } finally {
    try { if (typeof saReplayDone === 'function') saReplayDone(C); } catch (e) { console.warn('subagent lanes', e); }
    C.replaying = false; if (!(C.cur && C.cur.running)) C.cur = null; C.steps = [];
  }
}
function historyEntry(e) {
  const art = h('article', { class: 'entry ' + (e.kind === 'user' ? 'u' : e.kind === 'assistant' ? 'a' : 'n'), 'data-i': e.i, html: String(e.html || '').replace(/\[Response interrupted by user\]/g, 'Stopped') });
  if (e.kind === 'user') nameMarks(art);
  decorate(art);
  return art;
}
// A stored turn is the saved model calls of one turn. They are turned back into the events the live view receives and
// drawn by the very same code (applyEvent), so a stored turn and a live one cannot look different.
function storedEvents(entries) {
  const S = { synthetic: true }; const evs = [Object.assign({ type: 'turn_start' }, S)];
  let calls = 0, nTools = 0, cost = 0, costOk = true, dur = 0, durOk = true, stop = '';
  for (const e of entries) {
    const d = e.data; if (!d) continue; const u = d.usage || {}; calls++;
    evs.push(Object.assign({ type: 'llm_call_start', iteration: calls, model: d.model, tokens_in: u.input || 0, entry: e.i }, S));
    if (d.thinking) evs.push(Object.assign({ type: 'thinking_delta', text: d.thinking }, S));
    if (d.text) evs.push(Object.assign({ type: 'text_delta', text: d.text, clipped: d.text_total > d.text.length ? { total: d.text_total } : null }, S));
    const tl = d.tools || [];
    if (tl.length > 1) evs.push(Object.assign({ type: 'tool_batch', count: tl.length, tools: [] }, S));
    tl.forEach((t, n) => {
      const id = t.id || ('stored-' + e.i + '-' + n); nTools++;
      evs.push(Object.assign({ type: 'tool_use', id, name: t.name, input: t.input || {}, rationale: '' }, S));
      if (t.permission) evs.push(Object.assign({ type: 'permission', id, tool: t.name }, t.permission, S));
      if (t.result != null) {
        evs.push(Object.assign({ type: 'tool_result', tool_use_id: id, name: t.name, content: t.result, is_error: !!t.is_error, changes: [],
          more: t.result_total > t.result.length ? { entry: e.i, field: 't' + n + '.out', total: t.result_total } : null }, S));
        if (t.duration != null) evs.push(Object.assign({ type: 'tool_timing', id, name: t.name, duration_s: t.duration }, S));
      }
      if (t.duration != null) dur += t.duration; else if (t.result != null) durOk = false;
    });
    if (d.cost != null) cost += d.cost; else costOk = false;
    if (d.duration != null) dur += d.duration; else durOk = false;
    stop = d.stop || (tl.length ? 'tool_use' : 'end_turn');
    evs.push(Object.assign({ type: 'llm_call_end', iteration: calls, model: d.model, usage: { input_tokens: u.input || 0, output_tokens: u.output || 0, cache_read_tokens: u.cache_read || 0, cache_write_tokens: u.cache_write || 0, reasoning_tokens: u.reasoning || 0, _stored: true },
      cost: d.cost, duration_s: d.duration, stop_reason: d.stop || (tl.length ? 'tool_use' : 'end_turn') }, S));
  }
  evs.push(Object.assign({ type: 'turn_end', stop_reason: stop === 'tool_use' ? 'end_turn' : stop, cost_usd: costOk ? cost : null, duration_s: durOk ? dur : null, iterations: calls, tool_calls: nTools }, S));
  return evs;
}
function storedTurn(grp, C) {
  const F = { sid: C ? C.sid : '', feed: h('div'), replaying: true, steps: [], uses: {}, touched: {}, cur: null, stored: true };
  for (const ev of storedEvents(grp)) { try { applyEvent(F, ev); } catch (x) { console.warn('stored turn', ev.type, x); } }
  const art = F.feed.querySelector('article.entry.a'); if (!art) return h('div');
  art.dataset.i = grp[0].i; art.classList.remove('replayed'); art.classList.add('stored');
  return art;
}
// Pages of the saved transcript -> DOM nodes: consecutive model calls form one turn.
function historyNodes(entries, C) {
  const out = []; let grp = [];
  const flush = () => { if (grp.length) { out.push(storedTurn(grp, C)); grp = []; } };
  for (const e of entries) { if (e.kind === 'assistant' && e.data) grp.push(e); else { flush(); out.push(historyEntry(e)); } }
  flush(); return out;
}
function wireHistory(C) {
  if (C.wired) return; C.wired = true;
  C.feed.addEventListener('click', async (ev) => {
    const b = ev.target.closest('button.more[data-entry]'); if (!b) return;
    b.disabled = true;
    try {
      const off = Number(b.dataset.offset);
      const r = await api('/api/session/' + encodeURIComponent(C.sid) + '/text?entry=' + b.dataset.entry + '&field=' + encodeURIComponent(b.dataset.field) + '&offset=' + off + '&limit=400000');
      const wrap = b.closest('.clip'); let pre = wrap.querySelector('pre.plain-full');
      if (!pre) { pre = h('pre', { class: 'out plain-full' }); wrap.querySelector('.cbody').replaceChildren(pre); }
      pre.append(document.createTextNode(r.text)); b.dataset.offset = r.next;
      if (r.done) b.parentElement.remove(); else { b.disabled = false; b.textContent = 'Show more (' + (r.total - r.next).toLocaleString() + ' characters left)'; }
    } catch (e) { b.disabled = false; toast(e.message); }
  });
}

const MAX_STREAMS = 4;
function openStreamCount(except) { return (UI.tabs || []).filter(t => t.C && t.C !== except && t.C.es && t.C.es.readyState !== 2).length; }
async function refreshState(C, quiet) {
  if (C.resyncing || !C.sid) return;                   // a new chat has no state; asking for "the current one" would show another chat's
  try {
    const st = await api('/api/chat/state?session=' + encodeURIComponent(C.sid) + '&create=0');
    setUnsent(C, st.unsent);
    if (st.none) { C.runtime = false; C.st = null; syncAsks(C, { asks: [], seq: Infinity }); settleSpinners(C, false); return; }
    if (C.epoch && st.epoch && st.epoch !== C.epoch) { resync(C); return; }      // another server process (or a reopened chat) counts anew
    C.epoch = st.epoch || C.epoch; C.st = st; const first = !C.runtime; drawQueue(C);
    C.runtime = true;
    settleSpinners(C, !!st.busy);
    for (const o of st.output || []) liveOutput(C, o);      // a page opened meanwhile has not seen the events
    // A browser keeps about six connections per site, and every open stream takes one: with a handful of chat tabs open,
    // every other request (even Send) waits forever. A tab that is hidden and idle lets its stream go; it is picked up
    // again when the tab is shown or starts working (this poll runs every few seconds).
    const hiddenTab = !!(C.feed && C.feed.isConnected && C.feed.offsetParent === null);
    if (!st.busy && hiddenTab) { if (C.es) { C.es.close(); C.es = null; } }
    // Several chats working at once: a hidden one past the fourth stream lets go too, so two connections stay free for Send and Stop.
    // It picks up again from its last event number when it is shown or when a stream frees up (this poll runs every few seconds).
    else if (hiddenTab && openStreamCount(C) >= MAX_STREAMS) { if (C.es) { C.es.close(); C.es = null; } }
    else if (first || !C.es) connectEvents(C, st);
    if (!quiet) { drawHead(C); }
    syncAsks(C, st);
    drawRail(C); drawHeadStatus(C); if (UI.chat === C || !UI.chat) { UI.chat = C; setStatus(st); }
  } catch (e) { if (!quiet) toast(e.message); }
}

function liveEvent(C, id, ev) {
  if (id && id <= C.lastSeq) return;
  if (id) { C.lastSeq = id; ev.seq = id; }
  try { if (ev.type === 'session_changed') liveMoved(C, ev); else applyEvent(C, ev); } catch (e) { console.warn('bad event', e); }
}
function connectEvents(C, st) {
  if (C.closed) return;
  if (C.es) C.es.close();
  // The record was drawn up to event C.lastSeq: go on after it. Without a record it starts from now, or with the running turn.
  const since = C.streamed ? (C.lastSeq || 0) : (st && st.busy ? 0 : (st ? st.seq : 0));
  C.streamed = true;
  C.lastSeq = Math.max(C.lastSeq || 0, since);        // the newest event applied: a reconnect resumes after it, never replays it
  const es = new EventSource('/api/events?session=' + encodeURIComponent(C.sid) + '&since=' + C.lastSeq + '&epoch=' + encodeURIComponent(C.epoch || (st && st.epoch) || ''));
  C.es = es;
  es.onmessage = (m) => {
    if (C.es !== es) return;
    try { const id = Number(m.lastEventId) || 0, ev = JSON.parse(m.data); if (C.loading) C.loading.push([id, ev]); else liveEvent(C, id, ev); } catch (e) { console.warn('bad event', e); }
  };
  es.addEventListener('gap', () => { if (C.es === es) resync(C); });
  es.onerror = () => {
    if (C.closed) return;
    if (es.readyState === 2 && C.es === es) setTimeout(async () => {   // the browser gave up: resume from the last event id
      if (C.closed || C.es !== es) return;
      // the server may have restarted and forgotten this chat: stop asking (each try is a logged 404) until a message wakes it
      try { const s = await api('/api/chat/state?session=' + encodeURIComponent(C.sid) + '&create=0'); if (s.none) { C.es = null; C.runtime = false; C.st = null; C.epoch = ''; drawHeadStatus(C); resync(C); return; } } catch (e) { /* server down: keep trying */ }
      if (!C.closed && C.es === es) connectEvents(C, C.st || { busy: false, seq: C.lastSeq });
    }, 1500);
    netState(false);      // asks the server; without an answer a bar over the page says so
  };
  es.onopen = () => { netState(true); };   // missed events arrive by number; only a 'gap' reads the record again
}

function drawHeadStatus(C) {
  const el = C.head && C.head.querySelector('.chat-status'); if (!el) return;
  const st = C.st || {};
  el.replaceChildren();
  if (st.busy) {
    const quiet = C.lastEv ? Date.now() - C.lastEv : 0;
    const ask = C.dock && C.dock.querySelector('.approve');
    if (ask) {
      // the request itself sits above the message box: nothing to say twice
    } else if (quiet > 12000) {
      const run = C.cur && Object.values(C.cur.tools || {}).filter(c => c.dataset.state === 'run' || c.dataset.state === 'wait');
      const what = run && run.length ? 'Running ' + run.map(c => c.axName).slice(0, 3).join(', ') : 'Waiting for the model';
      el.append(h('span', { class: 'pill wait-pill', role: 'status', title: 'No new activity from the turn. It is still running; press Stop to end it.' }, h('span', { class: 'spin' }), ' ' + what + ' \u00B7 quiet for ' + Math.round(quiet / 1000) + 's'));
    }
    if (!C.stallTimer) C.stallTimer = setInterval(() => { if (C.closed || !(C.st && C.st.busy)) { clearInterval(C.stallTimer); C.stallTimer = 0; drawHeadStatus(C); return; } drawHeadStatus(C); }, 3000);
  }
  if (st.external) el.append(h('span', { class: 'term-note', title: 'Events from the terminal session this page is attached to' }, 'Terminal'));
  const stop = C.head.querySelector('.stop-btn'); if (stop) stop.hidden = !st.busy;
  C.head.classList.add('slim'); C.head.classList.toggle('idle', !st.busy && !st.external);
  if (UI.chat === C) setStatus(st);
  axStateSeen(C);
}

function drawHead(C) {
  // No header strip any more: the title and its menu live in the top bar (wbTitleMenu). What stays here shows only while it matters.
  const st = C.st || {};
  C.head.replaceChildren(h('span', { class: 'chat-status', style: 'display:contents' }), h('span', { class: 'sp', style: 'flex:1' }),
    h('button', { class: 'btn steps-all', type: 'button', title: 'Hide or show the steps (thinking, tool calls, notes) of every answer. Remembered in this browser.', onclick: toggleAllSteps }, stepsHidden() ? 'Expand steps' : 'Collapse steps'),
    h('button', { class: 'btn danger stop-btn', hidden: !st.busy, disabled: !!C.stopping, onclick: () => stopTurn(C) }, C.stopping ? 'Stopping' : 'Stop'));
  drawHeadStatus(C);
  if (UI.chat === C) wbTitleSync();
  if (C.meta && C.meta.held_by) lockNote(C);
}
function lockNote(C) {
  if (document.getElementById('lock-note')) return;
  const hb = C.meta.held_by;
  const note = h('div', { class: 'lock-note', id: 'lock-note' }, h('b', null, 'Read-only. '),
    'This session is open in another terminal (' + (hb.owner || 'terminal') + ', pid ' + hb.pid + ', started ' + age(hb.started) + '). The page never writes to a session someone else holds. ',
    h('button', { class: 'btn primary', onclick: async () => { try { const st = await api('/api/chat/fork', { session: C.sid }); location.hash = '#/chat/' + encodeURIComponent(st.session); } catch (e) { toast(e.message); } } }, 'Fork into a new session'));
  C.feed.before(note); C.locked = true;
  const ta = document.getElementById('msg'); if (ta) { ta.disabled = true; ta.placeholder = 'Read-only: held by another terminal'; }
}
// The session of this page. A new chat gets its own the first time something needs it: a message, a command or a file.
function ensureChat(C) {
  if (C.sid) return Promise.resolve(C.sid);
  return C.making = C.making || api('/api/chat/new', {}).then((st) => {
    lsDel('axon-draft:new:' + ((state.ws || {}).workspace || ''));      // from here on what is typed belongs to this chat
    C.sid = st.session; C.st = st; C.runtime = true; C.epoch = st.epoch || ''; C.lastSeq = st.seq || 0; C.streamed = true;
    const hash = '#/chat/' + encodeURIComponent(C.sid), here = !location.hash || /^#\/chat\/?$/.test(location.hash);
    if (C.tab) { C.tab.hash = hash; C.tab.key = 'chat:' + C.sid; }
    if (here) history.replaceState(null, '', hash);
    savePrefs(); connectEvents(C, st); drawHead(C);
    return C.sid;
  }).finally(() => { C.making = null; });
}
async function runCmd(C, line) {
  await ensureChat(C);
  const r = await api('/api/commands/run', { session: C.sid, line });
  if (r.state) { C.st = r.state; C.runtime = true; if (!C.es) connectEvents(C, r.state); drawHead(C); drawRail(C); }
  return r;
}
function modelPicker(C) {
  const sel = h('select', { 'aria-label': 'Model', onchange: async () => {
    if (sel.value === '__providers') { sel.value = sel.dataset.cur || ''; location.hash = '#/settings/providers'; return; }
    try { await runCmd(C, '/model ' + sel.value); sel.dataset.cur = sel.value; toast('Model: ' + sel.value); } catch (e) { toast(e.message); }
  } });
  const cur = (C.st && C.st.model) || '';
  sel.dataset.cur = cur;
  sel.append(h('option', { value: cur }, cur || 'model...'));
  // Only the provider in use is listed; every other provider sits behind one link, so the list stays short.
  api('/api/models?session=' + encodeURIComponent(C.sid)).then(d => {
    const cm = d.current || cur; sel.dataset.cur = cm;
    const opt = (m) => h('option', { value: m, selected: m === cm }, m);
    const active = (d.groups || []).find(g => g.active);
    const names = active && (active.models || []).length ? [...new Set([cm, ...active.models].filter(Boolean))] : [cm].filter(Boolean);
    const kids = [];
    if (active && names.length) kids.push(h('optgroup', { label: active.name }, ...names.map(opt))); else kids.push(...names.map(opt));
    kids.push(h('option', { value: '__providers' }, 'Set up another provider...'));
    sel.replaceChildren(...kids);
  }).catch(() => { });
  return h('span', { class: 'pill' }, 'model ', sel);
}
function modePicker(C) {
  const cur = (C.st && C.st.mode) || 'default';
  const labels = { default: 'Ask before edits and commands', acceptEdits: 'Allow file edits, ask for commands', plan: 'Plan only (read-only)', auto: 'Auto: a classifier decides', bypass: 'Run everything without asking' };
  const sel = h('select', { 'aria-label': 'Permission mode', title: 'What the agent may do without asking', onchange: async () => { try { if (!(await confirmBypass(C, sel.value))) { sel.value = (C.st && C.st.mode) || 'default'; return; } await runCmd(C, '/mode ' + sel.value); toast('Mode: ' + labels[sel.value]); } catch (e) { toast(e.message); } } },
    Object.entries(labels).map(([v, l]) => h('option', { value: v, selected: v === cur }, l)));
  return h('span', { class: 'pill' }, 'mode ', sel);
}
function tracePicker(C) {
  const sel = h('select', { 'aria-label': 'Trace detail', title: 'How much of each step to show', onchange: () => { state.trace = sel.value; lsSet('axon-trace2', sel.value); C.feed.className = 'feed t-' + sel.value; } },
    [['compact', 'Compact'], ['normal', 'Normal'], ['detailed', 'Detailed'], ['debug', 'Debug (raw events)']].map(([v, l]) => h('option', { value: v, selected: v === state.trace }, l)));
  return h('span', { class: 'pill' }, 'trace ', sel);
}
async function newChat(C) {
  try { const st = await api('/api/chat/new', {}); location.hash = '#/chat/' + encodeURIComponent(st.session); if (C.closed === false && location.hash === '#/chat/' + encodeURIComponent(st.session)) route(); } catch (e) { toast(e.message); }
}
// Stop interrupts the turn only. Messages waiting in the queue are taken out of it first, so the server does not start
// them by itself; they wait in the "Waiting" list above the box, with Send now and Remove.
async function stopTurn(C, opts) {
  const keep = opts && opts.keep;
  C.stopping = true; drawHead(C);
  try {
    for (const q of ((C.st && C.st.queue) || [])) {
      if (keep != null && q.id === keep) continue;
      try { const r = await api('/api/chat/queue/remove', { session: C.sid, id: q.id }); if (r && r.ok === false) continue; (C.held = C.held || []).push({ id: q.id, text: (C.qtext && C.qtext[q.id]) || q.text, steer: !!q.steer }); } catch (e) { /* it already started */ }
    }
    drawHeld(C);
    await api('/api/chat/stop', { session: C.sid });
  } catch (e) { C.stopping = false; drawHead(C); toast(e.message); }
}
// Every message has an id that a retry sends again: the server answers a repeat with its first answer and runs nothing twice.
// When the server cannot be reached, nobody knows whether it got the message, so the id is kept for the same text sent by hand.
async function sendChat(C, body) {
  const what = JSON.stringify([body.session, body.text, body.input]);
  const id = C.unsure && C.unsure.what === what ? C.unsure.id : Array.from(crypto.getRandomValues(new Uint8Array(12)), b => b.toString(16).padStart(2, '0')).join('');
  for (let i = 0; ; i++) {
    try { const r = await api('/api/chat/send', Object.assign({ client_id: id }, body)); C.unsure = null; return r; }
    catch (e) {
      C.unsure = e.status === 0 ? { what, id } : null;
      if (e.status !== 0 || i === 3) throw e;
      await new Promise(go => setTimeout(go, 400 * 2 ** i));
    }
  }
}
// Messages that wait behind the running turn. The server sends at most 400 characters of each: Edit and Undo need the whole text.
function drawQueue(C) {
  const box = C.queueEl; if (!box) return;
  const list = (C.st && C.st.queue) || [], auto = (C.st && C.st.queue_auto) || 0;
  if (C.qedit && !list.some(q => q.id === C.qedit)) C.qedit = 0;
  if (C.qedit && box.querySelector('input')) return;           // a re-read must not throw away what is being typed
  const full = (q) => (C.qtext && C.qtext[q.id]) || (q.text.length < 400 ? q.text : '');
  const call = async (op, body) => {
    try { const r = await api('/api/chat/queue/' + op, Object.assign({ session: C.sid }, body)); if (r && r.ok === false) { toast(r.message || 'Axon has already started it'); return false; } return true; }
    catch (e) { toast(e.message); return false; }
    finally { refreshState(C, true); }
  };
  const btn = (label, run, extra) => h('button', Object.assign({ class: 'mini', type: 'button', onclick: run }, extra || {}), label);
  const row = (q, i) => {
    if (C.qedit === q.id) {
      const input = h('input', { type: 'text', class: 'search', value: full(q), 'aria-label': 'Edit the waiting message' });
      return h('form', { class: 'held', onsubmit: async (e) => { e.preventDefault(); const text = input.value.trim(); if (!text) return; C.qedit = 0; input.remove(); if (await call('edit', { id: q.id, text })) (C.qtext = C.qtext || {})[q.id] = text; } },
        input, h('button', { class: 'mini', type: 'submit' }, 'Save'), btn('Cancel', () => { C.qedit = 0; drawQueue(C); }));
    }
    return h('div', { class: 'held' }, h('span', { class: 't', title: q.text }, q.held ? 'Held: ' + q.text : q.text),
      q.held ? btn('Send', () => call('send', { id: q.id })) : btn('Interrupt now', () => call('now', { id: q.id })),
      full(q) ? btn('Edit', () => { C.qedit = q.id; drawQueue(C); box.querySelector('input')?.focus(); }) : null,
      i > 0 ? btn('\u2191', () => call('up', { id: q.id }), { 'aria-label': 'Move earlier' }) : null,
      i < list.length - 1 ? btn('\u2193', () => call('down', { id: q.id }), { 'aria-label': 'Move later' }) : null,
      btn('Remove', async () => { const text = full(q); if (await call('remove', { id: q.id })) { C.undo = text; drawQueue(C); } }));
  };
  const gone = C.undo;
  box.replaceChildren(...list.map(row),
    ...(auto > 0 ? [h('div', { class: 'held muted' }, axPlural(auto, 'message') + ' from Axon and its agents also wait.')] : []),
    ...(gone ? [h('div', { class: 'held' }, h('span', { class: 't' }, 'Removed: ' + gone), btn('Undo', async () => { C.undo = ''; try { await sendChat(C, { session: C.sid, text: gone }); } catch (e) { toast(e.message); } refreshState(C, true); }))] : []));
}
// Messages that Axon had not started when it stopped. The person sends or removes them; nothing runs by itself.
function setUnsent(C, list) {
  list = list || [];
  if (JSON.stringify(list) !== JSON.stringify(C.unsent || [])) { C.unsent = list; drawHeld(C); }
}
function unsentRows(C) {
  const act = async (path, m) => { try { await (path ? api(path, { session: C.sid, input: m.input }) : sendChat(C, { session: C.sid, input: m.input })); } catch (e) { toast(e.message); } refreshState(C, true); };
  const list = C.unsent || [];
  return [...(list.length ? [h('div', { class: 'lbl' }, 'Waiting (not sent). Axon stopped before these ran.')] : []), ...list.map(m => h('div', { class: 'held' }, h('span', { class: 't', title: m.text }, m.text),
    h('button', { class: 'mini', type: 'button', onclick: () => act('', m) }, 'Send now'), h('button', { class: 'mini', type: 'button', onclick: () => act('/api/chat/queue/remove', m) }, 'Remove')))];
}
function drawHeld(C) {
  const box = C.heldEl; if (!box) return;
  const list = C.held || [], left = unsentRows(C);
  box.hidden = !list.length && !left.length;
  box.replaceChildren(...left, ...(list.length ? [h('div', { class: 'lbl' }, 'Waiting (not sent). The turn was stopped, so these did not run.')] : []), ...list.map(m => h('div', { class: 'held' }, h('span', { class: 't', title: m.text }, m.text),
    h('button', { class: 'mini', type: 'button', onclick: async () => { C.held = C.held.filter(x => x !== m); drawHeld(C); try { await sendChat(C, { session: C.sid, text: m.text, steer: false }); refreshState(C, true); } catch (e) { C.held.push(m); drawHeld(C); toast(e.message); } } }, 'Send now'),
    h('button', { class: 'mini', type: 'button', onclick: () => { C.held = C.held.filter(x => x !== m); drawHeld(C); } }, 'Remove'))));
}

// ----- live events: a turn is one header, then steps (one per model call) with rows, then the answer -----
function stick(C) { followStick(C); }
// Times: every number on a row comes from an event (server clock). Nothing known -> nothing shown.
function nowS(C) { return Date.now() / 1000 - (C.skew || 0); }
function evT(C, ev) { if (ev.synthetic) return null; return typeof ev.ts === 'number' ? ev.ts : (C.replaying ? null : nowS(C)); }
const MK_TITLE = { run: 'Running', ok: 'Done', bad: 'Failed', wait: 'Waiting for your permission', stop: 'Stopped' };
function setMk(m, state) { m.className = 'mk ' + state; m.dataset.s = state; m.title = MK_TITLE[state] || ''; m.replaceChildren(); if (state === 'run') m.append(h('span', { class: 'spin' })); }
function mkEl(state) { const m = h('span', { class: 'mk' }); setMk(m, state); return m; }
function startTick(C) {
  if (C.tickId) return;
  C.tickId = setInterval(() => { if (C.closed) { clearInterval(C.tickId); C.tickId = 0; return; } tickAll(C); }, 250);
}
function tickAll(C) {
  const now = nowS(C); let any = false;
  for (const el of C.feed.querySelectorAll('[data-t0]')) {
    any = true; if (el.dataset.paused) continue;
    el.textContent = axDur(Math.max(0, now - (+el.dataset.t0) - (+el.dataset.sub || 0)));
  }
  const cur = C.cur;
  if (cur && cur.running && cur.t0 != null) { any = true; cur.el.textContent = axDur(Math.max(0, (cur.waitStart || now) - cur.t0 - cur.waited)); }
  if (!any && !C.cur) { clearInterval(C.tickId); C.tickId = 0; }
}
function headMeta(cur, done) {
  const m = cur.meta; m.replaceChildren(); const bits = [];
  if (!done) { if (cur.stepText) bits.push(cur.stepText); }
  else { if (cur.nTools) bits.push(axPlural(cur.nTools, 'tool call')); if (cur.endNote) bits.push(cur.endNote); }
  bits.forEach((b, i) => m.append(h('span', { class: 'mi' }, b)));
  if (cur.nFail) m.append(h('span', { class: 'mi bad' }, cur.nFail + ' failed'));
}
// One label per kind of step, so Thinking, a Tool call, Narration between calls and the final Answer differ at a glance.
const KIND_ICON = { think: 'M9 18h6M10 21h4M12 3a6 6 0 00-4 10.5V16h8v-2.5A6 6 0 0012 3z', tool: 'M5 7l5 5-5 5M12 17h7', note: 'M5 7h14M5 12h10M5 17h12', answer: 'M4 5h16v11H9l-5 4z' };
function kindLabel(kind, text) { return h('span', { class: 'kind k-' + kind }, svgIcon(KIND_ICON[kind]), h('span', { class: 'kt' }, text)); }
function toggleSteps(art) {
  const sh = art.querySelector('.tsteps'); const shown = sh && getComputedStyle(sh).display !== 'none';
  art.dataset.steps = shown ? 'closed' : 'open'; const b = art.querySelector('.thead'); if (b) b.setAttribute('aria-expanded', String(!shown));
}
// The turn's fibre: one node per tool call on a hairline, in the turn header, so a folded turn still shows what happened.
function fibAdd(cur, card) { if (!cur.fib) return; const i = h('i', { class: 'run' }); card.axFib = i; cur.fib.append(i); }
// A finished turn keeps every step on screen above its answer. Only the viewer's own "Collapse steps" choice (or the head's chevron) hides them.
function foldSteps(art) { art.classList.remove('live'); syncFold(art); }
// Collapse or expand the steps of every turn at once; the choice is remembered in this browser.
function stepsHidden() { return lsGet('axon-steps-hidden') === '1'; }
function applyStepsView() {
  const hid = stepsHidden(); document.documentElement.dataset.stepsView = hid ? 'hidden' : 'shown';
  document.querySelectorAll('.entry.a').forEach(a => { delete a.dataset.steps; syncFold(a); });
  document.querySelectorAll('.steps-all').forEach(b => { b.textContent = hid ? 'Expand steps' : 'Collapse steps'; b.setAttribute('aria-pressed', String(hid)); });
}
function toggleAllSteps() { lsSet('axon-steps-hidden', stepsHidden() ? '0' : '1'); applyStepsView(); }
function syncFold(art) { const sh = art.querySelector('.tsteps'), b = art.querySelector('.thead'); if (b && sh) b.setAttribute('aria-expanded', String(getComputedStyle(sh).display !== 'none')); }
function ensureTurn(C, ts) {
  if (C.cur) return C.cur;
  C.feed.querySelector('.empty-chat')?.remove();
  const art = h('article', { class: 'entry a ' + (C.replaying ? 'replayed' : 'live fresh') });
  const mk = mkEl('run'), title = h('span', { class: 'tl' }, 'Working'), el = h('span', { class: 'tel' }), meta = h('span', { class: 'tmeta' }), fib = h('span', { class: 'fib', 'aria-hidden': 'true' });
  const head = h('button', { type: 'button', class: 'turnbar thead', 'aria-expanded': 'true', title: 'Show or hide the steps of this turn', onclick: () => toggleSteps(art) }, mk, title, el, fib, meta, h('span', { class: 'chev', 'aria-hidden': 'true' }));
  const steps = h('div', { class: 'tsteps' }), answer = h('div', { class: 'tanswer' });
  art.append(h('div', { class: 'who' }, 'axon'), head, steps, answer);
  C.feed.append(art);
  const t0 = ts != null ? ts : (C.replaying ? null : nowS(C));
  C.cur = { art, head, mk, title, el, meta, fib, body: steps, answer, t0, prose: null, proseText: '', think: null, thinkText: '', tools: {}, step: null, group: null,
    nSteps: 0, n: 0, nTools: 0, nFail: 0, cost: 0, waited: 0, waitStart: 0, stepText: '', running: true };
  headMeta(C.cur, false); startTick(C);
  return C.cur;
}
function hostOf(C) { const cur = ensureTurn(C); return cur.step ? cur.step.body : cur.body; }
// "[File #1: report.pdf]" tells the model which file is meant. A person sees its name.
function nameMarks(root) {
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), found = [];
  while (walk.nextNode()) if (/\[(File|Image|Pasted text) #\d/.test(walk.currentNode.data)) found.push(walk.currentNode);
  for (const t of found) t.replaceWith(...t.data.split(/(\[(?:File|Image|Pasted text) #\d+[^\]\n]*\])/).filter(Boolean).map((s) => {
    const m = s.match(/^\[(File|Image|Pasted text) #(\d+):? ?(.*)\]$/); if (!m) return s;
    return h('span', { class: 'mref', title: s }, m[1] === 'File' && m[3] ? m[3].replace(/, [\d.]+ KB, saved at .*/, '') : m[1] + ' ' + m[2] + (m[3] ? ', ' + m[3].replace(/^\+/, '') : '')); }));
}
function userEntry(C, text, chars) {
  C.feed.querySelector('.empty-chat')?.remove();
  const md = h('div', { class: 'md' }); md.append(pagedPre(text, 'out')); nameMarks(md);
  const art = h('article', { class: 'entry u ' + (C.replaying ? 'replayed' : 'fresh') }, h('div', { class: 'who' }, 'you'), md);
  C.feed.append(art); decorate(art); stick(C);
}
function raw(C, ev) { if (!C.cur) return; hostOf(C).append(h('details', { class: 'rawev' }, h('summary', null, ev.type), h('pre', { class: 'out nolink' }, JSON.stringify(ev, null, 1).slice(0, 6000)))); }

// ----- steps -----
function newStep(C, cur, ev, ts) {
  const n = ev.iteration || cur.nSteps + 1;
  const mk = mkEl('run'), time = h('span', { class: 'stime' }), cost = h('span', { class: 'scost' }), sub = h('span', { class: 'ssub' });
  const hd = h('div', { class: 'shead' }, mk, h('span', { class: 'stitle' }, 'Step ' + n), sub, time, cost);
  const sent = h('div', { class: 'sline s-sent' }), got = h('div', { class: 'sline s-got' });
  const detail = h('div', { class: 'sdetail' }, sent, got), body = h('div', { class: 'sbody' });
  const el = h('section', { class: 'step', 'data-n': n }, hd, body);   // the Sent/Got/stats rows were removed: one usage summary closes the turn
  if (ev.entry != null) el.dataset.i = ev.entry;
  cur.body.append(el);
  if (ts != null) time.dataset.t0 = ts;
  const st = { n, el, hd, mk, time, cost, sub, detail, sent, got, model: ev.model || '', body, t0: ts, ended: false, expect: false, open: 0, tools: 0, modelDur: null, standalone: [], groups: [], bad: false, waiting: 0 };
  if (ev.model || ev.tokens_in) sent.append(h('b', null, 'Sent'), ev.model ? h('span', null, ev.model) : null, ev.synthetic || !ev.tokens_in ? null : h('span', { title: 'Estimated size of the whole request: conversation, system prompt and tool descriptions' }, '~' + tok(ev.tokens_in) + ' tokens'));
  const fb = ev.fed_back || []; if (fb.length) sent.append(h('span', { title: fb.map(f => f.name + (f.tokens ? ' (' + tok(f.tokens) + ' tokens)' : '')).join(', ') }, axPlural(fb.length, 'tool result') + ' fed back'));
  st.sd = { n, model: ev.model || '', msgs: ev.message_count != null ? ev.message_count : null, tin: ev.tokens_in || null }; st.stats = null;
  cur.step = st; cur.nSteps++; cur.n = cur.nSteps; cur.stepText = 'Step ' + n + ': thinking'; cur.group = null; headMeta(cur, false);
  return st;
}
function groupTotal(g) {
  const ts = g.cards.map(c => c.axT).filter(Boolean); if (ts.length < g.cards.length || !ts.length) return null;
  if (ts.every(t => t.par)) { const s = Math.min(...ts.map(t => t.s)), e = Math.max(...ts.map(t => t.e)); return Math.max(0, e - s); }
  return ts.reduce((a, t) => a + t.d, 0);
}
function stepToolTime(st) {
  let sum = 0;
  for (const c of st.standalone) if (c.axT) sum += c.axT.d;
  for (const g of st.groups) { const v = groupTotal(g); if (v != null) sum += v; }
  return sum;
}
function updateStepTime(st) {
  if (st.waiting) return;
  if (!st.ended || st.open > 0) return;
  delete st.time.dataset.t0; st.time.removeAttribute('data-sub');
  st.time.textContent = st.modelDur == null ? '' : axDur(st.modelDur + stepToolTime(st));
}
function maybeFinishStep(cur, st) {
  if (!st || !st.ended || st.open > 0 || (st.expect && st.tools === 0)) return;
  setMk(st.mk, st.bad ? 'bad' : 'ok'); updateStepTime(st);
  if (cur.step === st && !st.tools) cur.stepText = '';
}
function groupHead(g) {
  const ts = g.cards.map(c => c.axT).filter(Boolean); const all = ts.length === g.n;
  const par = all && ts.every(t => t.par), seq = all && ts.every(t => t.par === false);
  const bad = g.cards.filter(c => c.dataset.state === 'bad').length;
  g.title.textContent = !g.finished ? (g.n - g.done) + ' of ' + g.n + ' calls running in parallel' : par ? g.n + ' calls ran in parallel' : seq ? g.n + ' calls ran one after another' : g.n + ' calls';
  g.el.dataset.state = !g.finished ? 'run' : bad ? 'bad' : 'ok'; setMk(g.gmk, !g.finished ? 'run' : bad ? 'bad' : 'ok');
  g.bar.firstChild.style.width = Math.round(100 * g.done / Math.max(1, g.n)) + '%';
  const v = g.finished ? groupTotal(g) : null;
  if (g.finished) { delete g.time.dataset.t0; g.time.textContent = v == null ? '' : axDur(v); }
}

// ----- prose: the last text of a turn is the answer; text before a tool call is narration inside its step -----
function flushProse(cur) { if (cur.live && cur.prose) { liveFlush(null, cur); return; } if (cur.mdTimer) { clearTimeout(cur.mdTimer); cur.mdTimer = 0; } if (cur.prose && cur.proseText.length <= 300000) cur.prose.innerHTML = mdLite(cur.proseText); }
function moveProse(cur) {
  if (!cur.prose) return;
  flushProse(cur); const p = cur.prose; p.classList.remove('stream'); p.classList.add('narr'); p.prepend(kindLabel('note', 'Narration')); cur.answer.querySelector(':scope > .kind')?.remove();
  (cur.step ? cur.step.body : cur.body).append(p); decorate(p); cur.prose = null; cur.proseText = '';
}
// ----- thinking -----
function thinkStart(C, cur, ts) {
  const pre = h('pre', { class: 'out nolink' }); const mk = mkEl('run');
  const sum = h('summary', { class: 'xrow' }, mk, kindLabel('think', 'Thinking'), h('span', { class: 'ta think-t' }, ''), h('span', { class: 'td' }));
  if (ts != null) sum.querySelector('.td').dataset.t0 = ts;
  const d = h('details', { class: 'tool think kd-think', open: true }, sum, h('div', { class: 'tdet' }, pre));
  if (!cur.step) newStep(C, cur, { iteration: cur.nSteps + 1 }, ts);
  cur.step.body.append(d);
  cur.think = d; cur.thinkPre = pre; cur.thinkMk = mk; cur.thinkT0 = ts; cur.thinkText = '';
  cur.stepText = 'Step ' + cur.step.n + ': thinking'; headMeta(cur, false);
}
function finishThink(C, cur, ts) {
  if (!cur || !cur.think) return;
  const d = cur.think; const dsec = ts != null && cur.thinkT0 != null ? ts - cur.thinkT0 : null;
  const td = d.querySelector('.td'); td.removeAttribute('data-t0'); td.textContent = '';
  d.querySelector('.think-t').textContent = dsec != null && dsec >= 0.1 ? axDur(dsec) : '';
  setMk(cur.thinkMk, 'ok'); cur.think = null;
}

function applyEvent(C, ev) {
  const t = ev.type; const ts = evT(C, ev);
  if (!C.replaying) { C.lastEv = Date.now(); if (C.skew == null && typeof ev.ts === 'number') C.skew = Date.now() / 1000 - ev.ts; }
  if (typeof axOnEvent === 'function') axOnEvent(C, ev);
  if (C.cur && C.cur.live && t !== 'text_delta' && t !== 'thinking_delta') liveFlush(C, C.cur);   // show every word before the next card, the end or Stop
  if (state.trace === 'debug' && C.cur && !['text_delta', 'thinking_delta'].includes(t)) raw(C, ev);
  switch (t) {
    case 'user': userEntry(C, ev.text, ev.chars); C.cur = null; C.steps = []; liveTitle(C, ev.text); drawRail(C); break;
    case 'turn_start': ensureTurn(C, ts); break;
    case 'llm_call_start': { const cur = ensureTurn(C, ts); finishThink(C, cur, ts); moveProse(cur); newStep(C, cur, ev, ts); break; }
    case 'thinking_delta': { const cur = ensureTurn(C, ts);
      if (!cur.think) thinkStart(C, cur, ts);
      cur.thinkText += ev.text; cur.thinkPre.textContent = cur.thinkText; stick(C); break; }
    case 'text_delta': { const cur = ensureTurn(C, ts); finishThink(C, cur, ts);
      if (!cur.prose) { cur.proseText = ''; cur.live = null; cur.mdst = null; cur.prose = h('div', { class: 'md stream' }); if (!cur.answer.querySelector('.kind')) cur.answer.append(kindLabel('answer', 'Answer')); cur.answer.append(cur.prose); }
      cur.proseText += ev.text;
      liveText(C, cur);
      if (ev.clipped) cur.answer.append(h('div', { class: 'muted' }, 'Showing the first ' + ev.text.length.toLocaleString() + ' of ' + ev.clipped.total.toLocaleString() + ' characters.'));
      break; }
    case 'tool_write': liveWrite(C, ev); break;
    case 'tool_output': liveOutput(C, ev); break;
    case 'tool_use': (C.uses = C.uses || {})[ev.id] = ev; toolStart(C, ev, ts); break;
    case 'tool_result': trackTouched(C, ev); toolDone(C, ev, ts); liveFiles(C, ev); break;
    case 'tool_timing': toolTiming(C, ev); break;
    case 'permission': { const cur = C.cur; const card = cur && cur.tools[ev.id]; if (card) permInfo(card, ev); break; }
    case 'approval_request': approvalCard(C, ev, ts); break;
    case 'approval_resolved': approvalDone(C, ev, ts); break;
    case 'question_request': if (askCard(C, ev)) break; askSeen(C, ev, ts); if (C.replaying) { hostOf(C).append(notice('Asked: ' + ev.question)); break; } questionCard(C, ev); break;
    case 'elicit_request': if (askCard(C, ev)) break; askSeen(C, ev, ts); if (C.replaying) { hostOf(C).append(notice('MCP server ' + ev.server + ' asked: ' + ev.message)); break; } elicitCard(C, ev); break;
    case 'elicit_resolved': askDone(C, ev); askSaid(C, 'el-' + ev.id, ASK_ENDED[ev.by] || 'Answered the MCP request: ' + ev.action, ev.action === 'accept' ? 'ok' : ''); break;
    case 'question_resolved': askDone(C, ev); askSaid(C, 'q-' + ev.id, ASK_ENDED[ev.by] || 'Answered: ' + (ev.labels ? ev.labels.join(', ') : 'skipped'), ASK_ENDED[ev.by] ? '' : 'ok'); break;
    case 'llm_call_end': { const cur = ensureTurn(C, ts); finishThink(C, cur, ts); const u = ev.usage || {};
      const st = cur.step || newStep(C, cur, { iteration: ev.iteration, model: ev.model }, ts);
      st.ended = true; st.expect = ev.stop_reason === 'tool_use'; st.modelDur = ev.duration_s != null ? ev.duration_s : null;
      cur.cost += ev.cost || 0; axStepEnd(cur, st, ev);
      if (ev.cost && COST_ON) st.cost.textContent = usd(ev.cost);
      st.got.append(h('b', null, 'Got'), h('span', null, tok(u.input_tokens || 0) + ' in / ' + tok(u.output_tokens || 0) + ' out'), u.cache_read_tokens ? h('span', null, tok(u.cache_read_tokens) + ' cached') : null, u.cache_write_tokens ? h('span', null, tok(u.cache_write_tokens) + ' written to cache') : null, u.reasoning_tokens ? h('span', null, tok(u.reasoning_tokens) + ' reasoning') : null, ev.stop_reason ? h('span', null, 'stop: ' + ev.stop_reason) : null);
      if (!st.sent.firstChild && ev.model) st.sent.append(h('b', null, 'Sent'), h('span', null, ev.model));
      st.hd.title = [ev.model || st.model, tok(u.input_tokens || 0) + ' in / ' + tok(u.output_tokens || 0) + ' out tokens', u.cache_read_tokens ? tok(u.cache_read_tokens) + ' cached' : ''].filter(Boolean).join(' · ');
      if (ev.outcome === 'steered') st.sub.textContent = 'started again with your message';
      else if (ev.outcome && ev.outcome !== 'ok') { st.bad = true; st.got.append(h('span', { class: 'bad', title: ev.error || '' }, ev.outcome + (ev.error ? ': ' + String(ev.error).slice(0, 160) : ''))); st.sub.textContent = ev.outcome; st.sub.classList.add('bad'); }
      const sd = Object.assign({ n: ev.iteration, model: ev.model, tin: u.input_tokens || 0 }, { dur: ev.duration_s || 0, cost: ev.cost || 0, tout: u.output_tokens || 0, cread: u.cache_read_tokens || 0, stop: ev.stop_reason, miss: ev.cache_miss_cause || '', detail: ev.cache_miss_detail || '' });
      C.steps.push(sd); (cur.stepData = cur.stepData || []).push(sd); maybeFinishStep(cur, st); headMeta(cur, false); drawRail(C); break; }
    case 'cache_status': axCacheStatus(C, ev); { const last = C.steps[C.steps.length - 1]; if (last && ev.miss) { last.miss = ev.cause || 'cache miss'; } const cst = C.cur && C.cur.step; if (cst && !cst.cacheEl && (ev.miss || ev.cached_tokens)) { cst.cacheEl = ev.miss ? h('span', { class: 'miss' }, 'cache miss: ' + (ev.cause || 'unknown') + (ev.resent_tokens ? ' (' + tok(ev.resent_tokens) + ' re-sent)' : '')) : h('span', { class: 'chit', title: tok(ev.cached_tokens) + ' of ' + tok(ev.input_tokens || 0) + ' input tokens were read from the prompt cache' }, 'cache hit ' + Math.round(ev.hit_pct || 0) + '%'); cst.got.append(cst.cacheEl); } break; }
    case 'context_edit': (C.cur ? hostOf(C) : C.feed).append(notice(ev.message || 'cleared old tool results', '')); break;
    case 'subagent_step': subagentStep(C, ev); break;
    case 'subagent': subagentEvent(C, ev); if (ev.phase !== 'start') liveFiles(C, { changes: [1] }); break;
    case 'compaction': if (ev.phase) { (C.cur ? hostOf(C) : C.feed).append(notice(ev.phase === 'start' ? 'compacting in the background…' : ev.phase === 'cancelled' ? 'background compaction cancelled' : 'background compaction ' + ev.phase, 'warn')); break; }
      C.cur ? hostOf(C).append(notice('Context compacted (' + ev.trigger + '): ' + ev.messages_before + ' → ' + ev.messages_after + ' messages, ' + tok(ev.tokens_before) + ' → ' + tok(ev.tokens_after) + ' tokens' + (ev.cost && COST_ON ? ', ' + usd(ev.cost) : '') + (ev.fallback ? '. No model summary, facts kept by Axon' : ''), 'warn', ev.summary)) : C.feed.append(notice('Context compacted', 'warn', ev.summary)); break;
    case 'large_input': hostOf(C).append(notice((ev.spilled ? 'Large input: only its start and end were sent. ' : 'Large input sent whole. ') + ev.lines.toLocaleString() + ' lines, ~' + tok(ev.tokens_full) + ' tokens' + (ev.spilled ? ' (sent ~' + tok(ev.tokens_sent) + ')' : '') + (ev.path ? '. Full text saved at ' + ev.path : '') + (ev.cost_full && COST_ON ? '. ~' + usd(ev.cost_full) : ''), ev.spilled ? 'warn' : '')); break;
    case 'notify': budgetNotify(C, ev); break;      // dash_js_budget.py
    case 'budget': if (ev.action === 'paused') { budgetPaused(C, ev); break; } hostOf(C).append(notice(ev.message || ('Budget ' + ev.scope + ': ' + ev.action + ' at ' + usd(ev.spent_usd) + ' of ' + usd(ev.limit_usd)), ev.action === 'notice' ? (ev.percent >= 100 ? 'warn' : '') : 'warn')); break;
    case 'retry': axRetry(C, ev); hostOf(C).append(notice(String(ev.error).startsWith('usage limit') ? 'Waiting: ' + ev.error : 'Retrying the model request (' + ev.attempt + '/' + ev.max_attempts + ') in ' + (Math.round(Number(ev.delay_s || 0) * 10) / 10) + 's: ' + ev.error, 'warn')); break;
    case 'thinking_boost': hostOf(C).append(notice('"' + (ev.keyword || 'think') + '" raised the effort from ' + (ev.previous_effort || '?') + ' to ' + (ev.effort || '?') + (ev.thinking ? ' and turned thinking on' : '') + ' for this turn.', 'ok')); break;
    case 'goal_check': goalCheckEvent(C, ev); break;      // dash_js_goal.py
    case 'advisor': break;   // the consult_advisor tool card already shows the question and the advice; its cost is in the turn's usage table
    case 'auto_permission': if (ev.outcome === 'allow' && ev.source !== 'classifier') break; hostOf(C).append(h('div', { class: 'steprow' }, h('b', null, 'Auto mode'), h('span', null, (ev.tool || '') + ': ' + (ev.outcome || '')), ev.reason ? h('span', null, ev.reason) : null)); break;
    case 'steer': {
      const auto = t => t.startsWith('[Background '), texts = ev.texts || [], mine = texts.filter(t => !auto(t));
      texts.filter(auto).forEach(t => hostOf(C).append(notice(t.split(String.fromCharCode(10))[0].slice(1).replace(']', ''), 'ok')));
      if (mine.length || !texts.length) hostOf(C).append(notice(ev.shown === true ? "Included in the model's next step" : 'Your message was delivered to the running turn: ' + mine.join(' | '), 'ok'));
      break;
    }
    case 'queued': if (C.replaying) break; C.feed.append(notice(ev.steer ? '› you: ' + ev.text.slice(0, 200) + (ev.state_text ? ' · ' + ev.state_text : '') : 'Queued for after the turn: ' + ev.text.slice(0, 200), 'ok')); if (C.st) { refreshState(C, true); } break;
    case 'memory_loaded': if (ev.reason === 'saved') { (C.cur ? hostOf(C) : C.feed).append(h('div', { class: 'steprow' }, h('b', null, 'Memory saved'), h('span', null, ev.message || ''))); break; } (C.cur ? hostOf(C) : C.feed).append(h('div', { class: 'steprow' }, h('b', null, 'Memory loaded'), h('span', null, relPath(ev.path)), h('span', null, ev.reason + (ev.trigger ? ' (' + ev.trigger + ')' : '')), ev.tokens ? h('span', null, tok(ev.tokens) + ' tokens') : null)); break;
    case 'hook': hookRow(C, ev); break;
    case 'tool_rationale': break;
    case 'tool_batch': if (ev.count > 1) { const cur = ensureTurn(C, ts); finishThink(C, cur, ts); moveProse(cur); if (!cur.step) newStep(C, cur, { iteration: cur.nSteps + 1 }, ts); toolGroup(C, cur, ev, ts); } break;
    case 'llm_request': axRequest(C, ev); if (C.cur && C.cur.step) { const sl = C.cur.step.sent; if (!sl.firstChild) sl.append(h('b', null, 'Sent'), h('span', null, ev.model || ''));
      sl.append(h('span', { title: 'Tokens in the request, by part' }, 'conversation ' + tok(ev.conversation_tokens || 0) + ' + system ' + tok(ev.system_tokens || 0) + ' + tools ' + tok(ev.tool_schema_tokens || 0)),
        h('span', null, axPlural(ev.message_count || 0, 'message')), h('span', null, axPlural(ev.tool_count || 0, 'tool') + ' offered' + (ev.prompt_tools ? ' (described in the prompt)' : '')),
        ev.effort ? h('span', null, 'effort ' + (typeof effortWord === 'function' ? effortWord(ev.effort) : ev.effort)) : null, h('span', null, ev.thinking ? 'thinking on' : 'thinking off')); } break;
    case 'turn_end': finishTurn(C, ev, ts); break;
    case 'interrupted': if (C.cur) hostOf(C).append(notice(ev.by === 'restart' ? ev.message : 'Stopped', '')); if (C.cur && ev.verification) hostOf(C).append(notice(ev.verification.text, '')); finishTurn(C, null, ts); break;
    case 'error': (C.cur ? C.cur.answer : C.feed).append(turnError(ev.message, C)); finishTurn(C, null, ts, 'error'); break;
    case 'idle': if (!C.replaying) refreshState(C, true); break;
    case 'stop_requested': break;
    case 'note': C.feed.append(notice(ev.message)); break;
    case 'auto_continue': hostOf(C).append(notice(ev.total_steps + ' steps done; continuing on its own for up to ' + ev.steps + ' more (' + ev.round + ' of ' + ev.max_rounds + '). Stop ends it.')); break;
    case 'shell_command': { const cur = ensureTurn(C, ts); const card = mkTool('Shell', { command: ev.command }); const failed = !!(ev.refused || ev.code);
      card.querySelector('.ta').textContent = '$ ' + ev.command; card.axPanes.in.append(inputBlock('Bash', { command: ev.command })); setToolState(card, failed ? 'bad' : 'ok');
      const chips = card.querySelector('.chips'); if (ev.refused) chips.append(h('span', { class: 'chip2 del' }, 'refused')); else if (ev.code) chips.append(h('span', { class: 'chip2 del' }, 'exit ' + ev.code));
      card.querySelector('.td').textContent = ev.refused ? '' : axDur(ev.duration);
      const out = ev.refused ? h('div', { class: 'refused' }, ev.refused) : pagedPre(ev.output || '(no output)', 'out'); card.axPanes.out.replaceChildren(out); card.axText = ev.output || '';
      card.axPanes.why.append(h('p', { class: 'why' }, 'You ran this yourself from the message box.'));
      hostOf(C).append(card); decorate(card); if (failed) cur.nFail++; headMeta(cur, false); liveFiles(C, { changes: [1] }); break; }
    default: if (C.cur) hostOf(C).append(h('details', { class: 'rawev dtl' }, h('summary', null, 'event: ' + t), h('pre', { class: 'out nolink' }, JSON.stringify(ev, null, 1).slice(0, 4000))));
  }
  if (!C.replaying && ['turn_start', 'tool_result', 'llm_call_end', 'compaction', 'approval_request', 'question_request', 'elicit_request'].includes(t)) refreshState(C, true);
  if (!C.replaying) stick(C);
}

// The tab takes its name from the first message as soon as it is sent; the saved title replaces it once there is one.
function liveTitle(C, text) {
  if (C.replaying || (C.meta && C.meta.title) || C.liveName || !C.tab) return;
  const line = String(text || '').trim().split('\n')[0].replace(/\s+/g, ' '); if (!line) return;
  C.liveName = line; setTabTitle(C.tab, line.slice(0, 26)); if (typeof wbTitleSync === 'function') wbTitleSync();
}
// A tool that may have changed files updates the Files panel, the git marks and the Changes panel while the turn runs, not after it.
const READ_ONLY_TOOLS = ['Read', 'Ls', 'Glob', 'Grep', 'WebFetch', 'WebSearch', 'TodoWrite', 'TaskCreate', 'TaskUpdate', 'TaskGet', 'TaskList', 'ToolSearch', 'AskUserQuestion'];
let LIVE_FILES_T = 0;
function liveFiles(C, ev) {
  if (C.replaying) return;
  const name = ev.name || ((C.uses || {})[ev.tool_use_id] || {}).name || '';
  if (!(ev.changes && ev.changes.length) && (ev.is_error || !name || READ_ONLY_TOOLS.includes(name))) return;
  clearTimeout(LIVE_FILES_T);
  LIVE_FILES_T = setTimeout(() => {
    GIT_CACHE.t = 0; gitFiles();
    if (typeof treeReload === 'function' && TREE.cache['']) treeReload().catch(() => { /* the next change or Reload tries again */ });
    if (typeof wbRefreshChanges === 'function') wbRefreshChanges(true);
    if (typeof WB_BUSY !== 'undefined' && WB_BUSY.chg) { WB_BUSY.chg.t = 0; renderRightSoon(); }
  }, 250);
}
// What Axon itself changed in this chat, from its own tool calls: it does not depend on the folder being a git repository.
const EDIT_NAMES = ['Write', 'Edit', 'MultiEdit', 'Patch', 'NotebookEdit', 'Notebook'];
function relPath(p) { const ws = (state.ws || {}).workspace || ''; p = String(p || ''); return ws && p.startsWith(ws + '/') ? p.slice(ws.length + 1) : p; }
function trackTouched(C, ev) {
  if (ev.is_error) return;
  const T = C.touched = C.touched || {}; const use = (C.uses || {})[ev.tool_use_id];
  const code = (k) => /creat|new|add/i.test(k || '') ? 'A' : /delet|remov/i.test(k || '') ? 'D' : 'M';
  if (ev.changes && ev.changes.length) { for (const c of ev.changes) if (c.path) { const p = relPath(c.path); T[p] = T[p] === 'A' && code(c.kind) === 'M' ? 'A' : code(c.kind); } return; }
  if (use && EDIT_NAMES.includes(use.name)) { const inp = use.input || {}; const p0 = inp.file_path || inp.path || inp.notebook_path; if (p0) { const p = relPath(p0); T[p] = T[p] || (use.name === 'Write' ? 'A' : 'M'); } }
}
// ----- tool rows: marker | name | one plain sentence | chips | duration; Input / Output / Why open underneath -----
function setToolState(card, state) { card.dataset.state = state; axToolStat(card); setMk(card.axMk, state); card.classList.toggle('err', state === 'bad'); if (card.axFib) card.axFib.className = state; }
function selectTab(card, k) {
  card.axTab = k;
  card.querySelectorAll('.tab2').forEach(b => b.setAttribute('aria-selected', String(b.dataset.k === k)));
  for (const [kk, p] of Object.entries(card.axPanes)) p.hidden = kk !== k;
}
async function copyTab(card, btn, key) {
  const text = ({ in: card.axInText, out: card.axText, why: card.axWhyText })[key || card.axTab || 'out'] || '';
  try { await navigator.clipboard.writeText(text); }
  catch (e) { const ta = h('textarea', { style: 'position:fixed;opacity:0', 'aria-hidden': 'true' }); ta.value = text; document.body.append(ta); ta.select(); try { document.execCommand('copy'); } catch (x) { /* blocked */ } ta.remove(); }
  btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = 'Copy'; }, 1200);
}
function mkTool(name, input) {
  const mk = mkEl('run');
  const sum = h('summary', { class: 'xrow' }, mk, kindLabel('tool', 'Tool call'), h('span', { class: 'tn', title: name }, name), h('span', { class: 'ta' }), h('span', { class: 'chips' }), h('span', { class: 'route' }), h('span', { class: 'td' }), h('span', { class: 'pnote', hidden: true }));
  const panes = { in: h('div', { class: 'tpane p-in', hidden: true }), out: h('div', { class: 'tpane p-out', hidden: true }, h('span', { class: 'muted' }, 'Waiting for the result...')), why: h('div', { class: 'tpane p-why', hidden: true }) };
  const card = h('details', { class: 'tool live-tool kd-tool both', open: axCardsOpen(), 'data-state': 'run' }, sum);
  sum.addEventListener('click', () => { axCardsRemember(!card.open); });   // the click runs before the details toggles, so the new state is the opposite
  const doing = h('div', { class: 'pdoing' });
  const sec = (k, label, extra) => h('div', { class: 'psec', 'data-k': k }, h('b', null, label), extra || null, h('button', { type: 'button', class: 'copy', title: 'Copy ' + label.toLowerCase(), onclick: (e) => copyTab(card, e.currentTarget, k) }, 'Copy'));
  const stat = h('span', { class: 'pstat' });
  card.append(h('div', { class: 'tdet' }, sec('in', 'Input'), panes.in, sec('out', 'Output', stat), panes.out, panes.why));
  card.axDoing = doing; card.axStat = stat;
  card.addEventListener('toggle', () => { if (card.open && !card.axTab) selectTab(card, 'out'); });
  card.axMk = mk; card.axPanes = panes; card.axName = name; card.axIn = input || {}; card.axInText = '';
  const mcp = mcpOf(name);
  if (mcp) { const tn = sum.querySelector('.tn'); tn.textContent = mcp.tool; toolChip(card, 'mcp', 'MCP ' + mcp.server, 'Sent to the MCP server "' + mcp.server + '" as ' + mcp.tool + ' (full name ' + name + ')'); }
  return card;
}
function inputText(name, inp) { return JSON.stringify(inp || {}, null, 2); }
function toolGroup(C, cur, ev, ts) {
  const title = h('span', { class: 'ptitle' }, ev.count + ' calls running in parallel'), time = h('span', { class: 'ptime' });
  if (ts != null) time.dataset.t0 = ts;
  const rows = h('div', { class: 'prows' }); const gmk = mkEl('run'); const bar = h('i', { class: 'pbar', 'aria-hidden': 'true' }, h('b'));
  const el = h('div', { class: 'pgroup', 'data-state': 'run' }, h('div', { class: 'phead' }, gmk, title, bar, time), rows);
  cur.step.body.append(el);
  const g = { el, rows, title, time, gmk, bar, n: ev.count, added: 0, done: 0, cards: [], finished: false, order: (ev.tools || []).map(t => t.id) };
  cur.step.groups.push(g); cur.group = g; return g;
}
const RUNNING_WORD = (name, inp) => { let s = ''; try { s = axRunning(name, inp); } catch (e) { s = ''; } return s; };
// A file being written streams in (fine-grained tool streaming): one quiet row per call, updated in place with the
// path, the lines so far and the tail of the text; the real tool card replaces it when the call is complete.
function liveWrite(C, ev) {
  if (C.replaying) return;
  const cur = ensureTurn(C); if (!cur.step) newStep(C, cur, { iteration: cur.nSteps + 1 });
  cur.lw = cur.lw || {};
  let row = cur.lw[ev.id];
  if (!row) {
    row = h('div', { class: 'steprow livewrite' }, h('b', null, ev.verb || 'writing'), h('span', { class: 'lwp' }), h('span', { class: 'lwn muted' }),
      h('pre', { class: 'out nolink lwt', style: 'max-height:7.5em;overflow:hidden;margin:.25em 0 0;font-size:.85em;opacity:.85;white-space:pre-wrap' }));
    cur.step.body.append(row); cur.lw[ev.id] = row;
  }
  row.querySelector('.lwp').textContent = ev.path;
  row.querySelector('.lwn').textContent = ev.lines + (ev.lines === 1 ? ' line' : ' lines') + ' so far';
  row.querySelector('.lwt').textContent = ev.tail || '';
}
// What a command has printed so far: its last lines, in the card the result will take over.
function liveOutput(C, ev) {
  const card = C.cur && C.cur.tools[ev.id]; if (!card || card.axText != null || !ev.text) return;
  if (!card.axLive) { card.axLive = h('pre', { class: 'out nolink livetail' }); card.axPanes.out.replaceChildren(card.axLive, h('div', { class: 'muted' })); }
  if (card.axLive.textContent !== ev.text) card.axLive.textContent = ev.text;
  card.axLive.scrollTop = card.axLive.scrollHeight;
  card.axLive.nextSibling.textContent = 'Still running. ' + (ev.lines > 12 ? 'The last of ' + ev.lines.toLocaleString() + ' lines so far.' : '');
}
function liveWriteDone(cur, id) {
  if (!cur || !cur.lw) return;
  if (id == null) { for (const r of Object.values(cur.lw)) r.remove(); cur.lw = {}; return; }
  if (cur.lw[id]) { cur.lw[id].remove(); delete cur.lw[id]; }
}
function toolStart(C, ev, ts) {
  const cur = ensureTurn(C, ts); finishThink(C, cur, ts); moveProse(cur);
  if (!cur.step) newStep(C, cur, { iteration: cur.nSteps + 1 }, ts);
  liveWriteDone(cur, ev.id);
  const st = cur.step, inp = ev.input || {};
  const card = mkTool(ev.name, inp);
  axHandReset(st);
  card.querySelector('.ta').textContent = RUNNING_WORD(ev.name, inp) || toolSummary(ev.name, inp);
  card.querySelector('.ta').title = toolSummary(ev.name, inp);
  card.axInText = inputText(ev.name, inp); card.axPanes.in.append(axInputView(ev.name, inp, card.axInText));
  const why = card.axPanes.why;
  const g = cur.group && cur.group.added < cur.group.n ? cur.group : null;
  // One batch of parallel calls shares one labeled reason (written once, on the batch); a lone call shows its own.
  why.append(h('p', { class: 'perm muted' }));   // the model's reason is its thinking and narration, already drawn above; only the permission decision lives here
  if (ev.parse_error) why.append(h('div', { class: 'bad' }, ev.parse_error));
  // tools of one batch start on separate threads, so their events can arrive in any order: the rows keep the order the model asked in
  const ord = g ? g.order.indexOf(ev.id) : -1; card.axOrd = ord < 0 ? 1e9 : ord;
  const later = g ? g.cards.find(c => c.axOrd > card.axOrd && c.parentNode === g.rows) : null;
  if (later) g.rows.insertBefore(card, later); else (g ? g.rows : st.body).append(card);
  if (g) { g.added++; g.cards.push(card); card.axGroup = g; } else st.standalone.push(card);
  cur.tools[ev.id] = card; card.axStep = st; card.axT0 = ts; card.axId = ev.id;
  if (ts != null) card.querySelector('.td').dataset.t0 = ts;
  st.open++; st.tools++; cur.nTools++; fibAdd(cur, card);
  cur.stepText = 'Step ' + st.n + ': ' + (RUNNING_WORD(ev.name, inp) || ev.name).slice(0, 60); headMeta(cur, false);
  st.sub.textContent = axPlural(st.tools, 'tool');
  decorate(card);
  if (ev.name === 'Task') { card.dataset.task = '1'; card.axPanes.why.append(h('div', { class: 'next' }, h('a', { href: '#/agents/' + encodeURIComponent(C.sid), class: 'plink' }, 'View subagents'))); }
}
// A hook run is a step like any other: one row saying which event, for which tool, how many ran and what they decided.
function hookRow(C, ev) {
  const card = C.cur && ev.tool_use_id ? C.cur.tools[ev.tool_use_id] : null;
  const bits = [h('b', null, 'Hook'), h('span', null, ev.event + (ev.tool_name ? ' · ' + ev.tool_name : '')), h('span', null, ev.ran + ' ran')];
  if (ev.blocked) bits.push(h('span', { class: 'bad' }, 'blocked'));
  if (ev.permission_decision) bits.push(h('span', null, 'decided: ' + ev.permission_decision));
  if (ev.additional_context) bits.push(h('span', { title: ev.additional_context }, 'added context for the model'));
  if (ev.message) bits.push(h('span', { title: ev.message }, String(ev.message).slice(0, 200)));
  for (const w of ev.warnings || []) bits.push(h('span', { class: 'bad', title: w }, String(w).slice(0, 200)));
  const row = h('div', { class: 'steprow hookrow' }, ...bits);
  if (card && card.isConnected) { const tail = card.axHookTail || card; tail.after(row); card.axHookTail = row; toolChip(card, 'hook', 'hook ' + ev.event, ev.blocked ? 'A hook blocked this call' : 'A hook ran for this call'); }
  else (C.cur ? hostOf(C) : C.feed).append(row);
}
// Chips that say where a call went and who let it through. They sit beside the result chips and survive the result being drawn.
function toolChip(card, key, text, title, bad) {
  const box = card.querySelector('.route'); if (!box) return;
  let c = box.querySelector('[data-k="' + key + '"]');
  if (!c) { c = h('span', { class: 'chip2 rt', 'data-k': key }); box.append(c); }
  c.textContent = text; c.title = title || ''; c.classList.toggle('bad', !!bad);
}
function mcpOf(name) { const m = /^mcp__(.+?)__(.+)$/.exec(String(name || '')); return m ? { server: m[1], tool: m[2] } : null; }
function permNote(card, text, bad) { const n = card.querySelector('.pnote'); n.hidden = !text; n.textContent = text || ''; n.classList.toggle('bad', !!bad); }
const CHOICE_NOTE = { once: 'You allowed this once', always: 'You allowed this kind of call in this chat', rule: 'You allowed this and saved a rule', deny: 'You denied this' };
const PERM_SRC = { rule: 'a saved rule', mode: 'the current mode', hook: 'a hook', user: 'you', invariant: 'a built-in safety rule', 'no-approver': 'no approver available', delegation: 'delegation' };
function permInfo(card, ev) {
  const src = PERM_SRC[ev.source] || ev.source || '';
  // your own answer is not the reason: the reason is why it asked (the terminal says "approved by you (once)")
  const line = ev.source === 'user' ? (ev.outcome === 'deny' ? 'Declined by you' : 'Approved by you' + (ev.approval ? ' (' + ev.approval + ')' : '')) + (ev.reason ? '. Why it asked: ' + ev.reason : '')
    : (ev.outcome === 'deny' ? 'Denied' : 'Allowed') + (src ? ' because ' + src : '') + (ev.reason ? ': ' + ev.reason : '') + (ev.approval ? ' (you chose: ' + ev.approval + ')' : '');
  const p = card.axPanes.why.querySelector('.perm'); if (p) p.textContent = line;
  card.axWhyText = (card.axWhyText ? card.axWhyText + '\n' : '') + line;
  // who decided, on the row itself: the rule that matched, the mode in force, a hook, or you
  const by = ev.source === 'rule' ? 'rule' + (ev.rule ? ' ' + ev.rule : '') : ev.source === 'mode' ? (ev.mode ? ev.mode + ' mode' : 'mode') : ev.source === 'user' ? 'you' : (PERM_SRC[ev.source] || ev.source || '');
  if (ev.outcome && by && ev.source !== 'user') toolChip(card, 'perm', (ev.outcome === 'deny' ? 'denied by ' : ev.outcome === 'ask' ? 'asked: ' : 'allowed by ') + by, line, ev.outcome === 'deny');
  if (ev.outcome === 'deny') { card.classList.add('denied'); setToolState(card, 'bad'); permNote(card, ev.source === 'user' ? CHOICE_NOTE.deny : 'Blocked' + (src ? ' by ' + src : '') + (ev.reason ? ': ' + ev.reason : ''), true); }
  else if (ev.source === 'user' && !card.axApproved) permNote(card, CHOICE_NOTE[ev.approval] || 'You allowed this');
}
function toolTiming(C, ev) {
  const cur = C.cur; const card = cur && cur.tools[ev.id || ev.tool_use_id]; if (!card) return;
  let s = ev.started_at, e = ev.ended_at, d = ev.duration_s;
  if (d == null) return;
  // The clock includes the time the tool waited for your permission; the work itself began when you answered.
  if (card.axApproved != null && e != null) { s = Math.max(s != null ? s : 0, card.axApproved); d = Math.max(0, e - s); }
  card.axT = { s: s != null ? s : 0, e: e != null ? e : (s || 0) + d, d, par: ev.parallel === undefined ? undefined : !!ev.parallel };
  const td = card.querySelector('.td'); td.removeAttribute('data-t0'); td.textContent = axDur(d); axToolStat(card);
  const st = card.axStep; if (st) updateStepTime(st);
  const g = card.axGroup; if (g && g.finished) groupHead(g);
}
// A shell command that exited non-zero failed, though the tool call itself worked: the same rule as the terminal (tool_cards.is_failed).
const BASH_TOOLS = new Set(['Bash', 'bash', 'run_command']);
const BASH_EXIT_RE = /^\s*Command exited with non-zero code -?\d+/;
function toolDone(C, ev, ts) {
  const cur = C.cur; const card = cur && cur.tools[ev.tool_use_id]; if (!card) return;
  const failed = !!ev.is_error || (BASH_TOOLS.has(ev.name) && BASH_EXIT_RE.test(String(ev.content || '')));
  setToolState(card, failed ? 'bad' : 'ok'); card.classList.toggle('denied', card.classList.contains('denied'));
  const td = card.querySelector('.td'); td.removeAttribute('data-t0'); if (!card.axT) td.textContent = '';
  const o = card.axPanes.out; o.replaceChildren();
  let text = ev.content || '';
  if (ev.blob_content) text += '\n[showing the start; the full output (' + ev.blob_content.len.toLocaleString() + ' characters) is kept in the session record]';
  if (ev.truncated_from) text += '\n[showing the first ' + text.length.toLocaleString() + ' of ' + ev.truncated_from.toLocaleString() + ' characters; the full output is in the transcript]';
  card.axText = text;
  o.append(/^(@@ -|diff --git |--- \S)/m.test(text.slice(0, 4000)) ? diffEl(text.split('\n')) : axOutView(text));
  if (ev.more) o.append(h('div', { class: 'clipped' }, h('span', null, 'Showing the first ' + text.length.toLocaleString() + ' of ' + ev.more.total.toLocaleString() + ' characters. '),
    h('button', { class: 'more', type: 'button', onclick: async (e) => { const b = e.currentTarget; b.disabled = true; try { let off = 0, all = ''; for (;;) { const r = await api('/api/session/' + encodeURIComponent(C.sid) + '/text?entry=' + ev.more.entry + '&field=' + encodeURIComponent(ev.more.field) + '&offset=' + off + '&limit=400000'); all += r.text; off = r.next; if (r.done) break; } card.axText = all; o.replaceChildren(axOutView(all)); decorate(o); } catch (x) { b.disabled = false; toast(x.message); } } }, 'Show all')));
  if (ev.changes && ev.changes.length) o.append(changesBlock(ev.changes));
  if (typeof axCard === 'function') { try { axCard(card, ev, text); } catch (e) { console.warn('card', e); } }
  decorate(card);
  if (card.axTab) selectTab(card, card.axTab);
  const st = card.axStep, g = card.axGroup;
  if (failed) { cur.nFail++; }
  if (st) { st.open--; st.hp = false; axHandoff(cur, st, card); maybeFinishStep(cur, st); }
  if (g) { g.done++; if (g.done >= g.n) g.finished = true; groupHead(g); }
  if (cur.step === st && st && st.open === 0) cur.stepText = 'Step ' + st.n + ': thinking';
  headMeta(cur, false);
  if (!C.replaying && (ev.name === 'TodoWrite' || ev.name === 'TaskCreate' || ev.name === 'TaskUpdate' || ev.name === 'Task')) refreshState(C, true);
}

// What an allow rule covers, in words. The rule itself comes with the request.
function ruleCovers(rule) {
  const m = /^([\w-]+)(?:\(([^]*)\))?$/.exec(rule || ''); if (!m) return '';
  const [, tool, what = ''] = m, start = what.endsWith(':*') ? what.slice(0, -2) : '';
  if (!what) return tool === 'Edit' ? 'every file change in this project' : 'every use of ' + tool.replace(/^mcp__(.+?)__/, '$1 \u203a ');
  if (tool === 'Bash') return start ? 'commands that start with \u201c' + start + '\u201d' : 'exactly this command';
  if (tool === 'Git') return 'every git ' + (start || what);
  if (what.startsWith('domain:')) return 'every address on ' + what.slice(7);
  return (tool === 'Edit' ? 'changes to ' : tool === 'Read' ? 'reading ' : tool + ' on ') + what.replace(/^\.?\/(?!\/)/, '').replace(/^\/\//, '/');
}
// Requests that wait for an answer: a permission, a question, an MCP server's form. C.aps knows every one this page has drawn.
const ASK_ID = { approval_request: 'ap-', question_request: 'q-', elicit_request: 'el-' };
function askCard(C, ev) { return C.dock && C.dock.querySelector('#' + (ASK_ID[ev.type] || 'ap-') + CSS.escape(ev.id)); }
function askSeen(C, ev, ts) { (C.aps = C.aps || {})[ev.id] = { row: null, ev, ts }; }
// What waits is what the server says waits. A card for anything else goes away, and a request without a card gets one.
// The state may be older than the newest event: a card that came after it (a higher number) is left alone.
function syncAsks(C, st) {
  const open = new Map((st.asks || []).map(a => [a.id, a]));
  for (const [id, ap] of Object.entries(C.aps || {})) {
    if (open.has(id) || ap.done || (ap.ev.seq || 0) > st.seq) continue;
    ap.done = true; const c = askCard(C, ap.ev); if (c) c.remove();
    if (ap.row && ap.row.dataset.state === 'wait') { ap.row.classList.remove('hp'); setToolState(ap.row, 'stop'); permNote(ap.row, 'Not answered', true); ap.row.querySelector('.ta').textContent = axNotRun(ap.row.axName, ap.row.axIn); }
  }
  for (const a of open.values()) {
    const known = C.aps && C.aps[a.id];
    if ((known && known.done) || askCard(C, a) || !(known || a.seq <= (C.lastSeq || 0))) continue;   // its event is still on its way
    try {
      if (a.type === 'approval_request') { if (known) buildApproval(C, a, known.row); else approvalCard(C, a, a.ts); }
      else (a.type === 'question_request' ? questionCard : elicitCard)(C, a);
    } catch (e) { console.warn('request card', e); }
  }
}
async function answerAsk(C, card, path, body) {
  const off = (v) => card.querySelectorAll('button').forEach(b => { b.disabled = v; });
  if (card.contains(document.activeElement) && !TOUCH_KEYS) C.ta.focus({ preventScroll: true });      // the card goes away: what is typed next is a message, not a shortcut
  off(true);
  try { await api(path, Object.assign({ session: C.sid }, body)); }
  catch (e) { toast(e.message); if (e.status === 409 || e.status === 404) refreshState(C, true); else off(false); }   // 409: answered somewhere else
}
function askDone(C, ev) { const ap = C.aps && C.aps[ev.id]; if (ap) ap.done = true; }
// The card sits above the message box, which the end of the turn empties: what was answered belongs in the chat.
function askSaid(C, id, text, cls) { const card = document.getElementById(id); if (!card) return; card.remove(); (C.cur ? hostOf(C) : C.feed).append(notice(text, cls)); }
const ASK_ENDED = { stop: 'Stopped before an answer', timeout: 'No answer in time, so it was refused', rule: 'Allowed by a rule that was just added', restart: 'Axon was restarted, so it did not run' };
// Permission: a request waits on its own tool row (pending ones stay prominent); the decision becomes a small note on that row.
function waitingRow(cur, tool) { return Object.values(cur.tools).reverse().find(c => c.axName === tool && c.axWaitAt == null && c.dataset.state === 'run'); }
function approvalCard(C, ev, ts) {
  const cur = ensureTurn(C, ts);
  if (askCard(C, ev)) return;
  const row = waitingRow(cur, ev.tool);
  (C.aps = C.aps || {})[ev.id] = { row: row || null, ev, ts };
  if (row) {
    row.axWaitAt = ts != null ? ts : 0; setToolState(row, 'wait'); row.querySelector('.ta').textContent = axRunning(ev.tool, row.axIn, true); row.classList.add('hp');
    const td = row.querySelector('.td'); td.removeAttribute('data-t0'); td.textContent = '';
    const st = row.axStep; if (st) { st.waiting++; st.hp = true; st.el.classList.add('hp'); st.time.dataset.paused = '1'; }
  }
  cur.waitStart = ts != null ? ts : 0; cur.title.textContent = 'Waiting for you';
  if (!C.replaying) buildApproval(C, ev, row);
}
// What the call would do, in full and never as raw JSON: the command, the change, or every argument by name.
const ASK_CAP = 20000;                // ARG_CAP in dash_runtime.py: a longer text arrives cut
function askWhat(ev) {
  const a = ev.args || {}, own = !/^mcp__/.test(ev.tool);
  const cut = Object.values(a).concat((ev.rows || []).map(r => r[1])).some(v => typeof v === 'string' && v.length >= ASK_CAP);
  const note = cut ? [h('div', { class: 'why' }, 'This is long: only the first 20,000 characters of a text are shown here.')] : [];
  if (own && (a.old_string != null || a.new_string != null)) return [h('div', { class: 'lbl' }, relPath(a.file_path)), diffEl(lineDiff(String(a.old_string || ''), String(a.new_string || ''))), ...note];
  if (own && a.command) return [pagedPre(String(a.command), 'out'), ...note];
  if (own && a.file_path && a.content != null) return [h('div', { class: 'lbl' }, relPath(a.file_path)), pagedPre(String(a.content), 'out'), ...note];
  if (!(ev.rows || []).length) return [pagedPre(ev.input, 'out')];
  return [h('div', { class: 'axmain asked' }, ...ev.rows.map(([k, v]) => k ? h('div', { class: 'kv1' }, h('span', { class: 'k' }, k), h('span', null, v)) : h('div', { class: 'said' }, v))), ...note];
}
function buildApproval(C, ev, row) {
  const a = ev.args || {};
  const body = [];
  if (ev.tool === 'ExitPlanMode' && a.plan) { const pm = h('div', { class: 'md' }); pm.append(pagedPre(String(a.plan), 'out')); body.push(h('div', { class: 'lbl' }, 'Plan'), pm); }
  else body.push(...askWhat(ev));
  const card = h('div', { class: 'approve', id: 'ap-' + ev.id, role: 'alertdialog', 'aria-label': 'Permission needed' },
    ev.tool === 'ExitPlanMode' ? h('h4', null, 'Axon\u2019s plan is ready') : ev.tool === 'Task' ? h('h4', null, 'Axon wants to start a subagent') : h('h4', null, 'Axon wants to use ', h('code', null, ev.name || ev.tool)), h('div', { class: 'why' }, (EXPLAIN[ev.tool] || 'This tool is not covered by your current permission rules.') + (ev.reason ? ' ' + ev.reason : '')), ...body);
  const decide = (choice) => answerAsk(C, card, '/api/chat/approval', { id: ev.id, choice, args_hash: ev.args_hash });
  const covers = ev.hard || ev.tool === 'ExitPlanMode' || onPhone() ? '' : ruleCovers(ev.rule), chat = covers && ruleCovers(ev.chat_rule);
  const about = covers && h('div', { class: 'why' }, chat === covers ? '\u201cAllow in this chat\u201d and \u201cAlways allow\u201d cover ' + covers + '.' : '\u201cAllow in this chat\u201d covers ' + chat + '. \u201cAlways allow\u201d covers ' + covers + '.');
  card.append(h('div', { class: 'acts' },
    h('button', { class: 'btn primary', onclick: () => decide('once') }, ev.tool === 'ExitPlanMode' ? 'Approve plan' : 'Allow once'),
    covers ? h('button', { class: 'btn', title: 'Until this chat is closed: ' + ev.chat_rule, onclick: () => decide('always') }, 'Allow in this chat') : null,
    covers ? h('button', { class: 'btn', title: 'Saved in the project file .axon/settings.local.json: ' + ev.rule, onclick: () => decide('rule') }, 'Always allow') : null,
    h('button', { class: 'btn danger', onclick: () => decide('deny') }, 'Deny'), about || null));
  C.dock.append(card); decorate(card);
}
function approvalDone(C, ev, ts) {
  const cur = C.cur; const ap = C.aps && C.aps[ev.id]; const row = ap && ap.row;
  document.getElementById('ap-' + ev.id)?.remove(); if (ap) { if (ap.done) return; ap.done = true; }
  if (cur && cur.waitStart && ts != null) { cur.waited += Math.max(0, ts - cur.waitStart); }
  if (cur) { cur.waitStart = 0; if (cur.running) cur.title.textContent = 'Working'; }
  if (!row) { if (!ap) (cur ? hostOf(C) : C.feed).append(notice(ASK_ENDED[ev.by] || (ev.choice === 'deny' ? 'Denied ' : 'Allowed ') + ev.tool + ' (' + ev.choice + ')', ev.choice === 'deny' ? 'bad' : 'ok')); return; }
  row.classList.remove('hp'); row.axApproved = ts;
  const st = row.axStep; if (st) { st.waiting = Math.max(0, st.waiting - 1); if (!st.waiting) { st.hp = false; st.el.classList.remove('hp'); delete st.time.dataset.paused; if (ts != null && ap.ts != null) st.time.dataset.sub = String((+st.time.dataset.sub || 0) + Math.max(0, ts - ap.ts)); } }
  permNote(row, ASK_ENDED[ev.by] || (CHOICE_NOTE[ev.choice] || 'You answered') + (String(ev.by || '').startsWith('a phone') ? ' on ' + ev.by : ''), ev.choice === 'deny');
  if (ev.choice === 'deny') { row.classList.add('denied'); setToolState(row, 'bad'); row.querySelector('.ta').textContent = axNotRun(row.axName, row.axIn); }
  else { setToolState(row, 'run'); row.querySelector('.ta').textContent = RUNNING_WORD(row.axName, row.axIn); if (ts != null) row.querySelector('.td').dataset.t0 = ts; }
}
function elicitCard(C, ev) {
  ensureTurn(C);
  const inputs = {};
  const rows = (ev.fields || []).map((f) => {
    let inp;
    if (f.enum && f.enum.length) inp = h('select', { 'aria-label': f.label }, ...(f.required ? [] : [h('option', { value: '' }, '(none)')]), ...f.enum.map(e => h('option', { value: e, selected: String(f.default) === e }, e)));
    else if (f.type === 'boolean') inp = h('input', { type: 'checkbox', checked: !!f.default, 'aria-label': f.label });
    else inp = h('input', { type: f.type === 'integer' || f.type === 'number' ? 'number' : 'text', value: f.default == null ? '' : String(f.default), 'aria-label': f.label, placeholder: f.description || '' });
    inputs[f.key] = [f, inp];
    return h('div', { class: 'formrow' }, h('label', null, f.label + (f.required ? ' *' : '')), inp, f.description ? h('span', { class: 'muted' }, f.description) : null);
  });
  const read = () => {
    const out = {};
    for (const [k, [f, inp]] of Object.entries(inputs)) {
      if (f.type === 'boolean' && !(f.enum && f.enum.length)) { out[k] = inp.checked; continue; }
      const v = inp.value.trim(); if (v === '') { if (f.required) throw new Error(f.label + ' is required'); continue; }
      out[k] = f.type === 'integer' ? parseInt(v, 10) : f.type === 'number' ? parseFloat(v) : f.type === 'array' ? v.split(',').map(x => x.trim()).filter(Boolean) : v;
    }
    return out;
  };
  const send = (action, content) => answerAsk(C, card, '/api/chat/elicit', { id: ev.id, action, content });
  const msg = h('p', null, ev.message || 'The server needs more information.');
  const link = ev.url ? h('p', null, h('a', { href: ev.url, target: '_blank', rel: 'noopener noreferrer' }, ev.url)) : null;
  const card = h('div', { class: 'approve question', id: 'el-' + ev.id, role: 'alertdialog', 'aria-label': 'An MCP server asks for input' }, h('h4', null, 'MCP server ' + ev.server + ' asks for input'), msg, link, ...rows,
    h('div', { class: 'acts' },
      h('button', { class: 'btn primary', onclick: () => { try { send('accept', ev.fields && ev.fields.length ? read() : undefined); } catch (e) { toast(e.message); } } }, ev.mode === 'url' ? 'I opened it' : 'Submit'),
      h('button', { class: 'btn', onclick: () => send('decline') }, 'Decline'), h('button', { class: 'btn', onclick: () => send('cancel') }, 'Cancel')));
  C.dock.append(card);
}
function questionCard(C, ev) {
  const cur = ensureTurn(C); const picked = new Set();
  const opts = (ev.options || []).map((o, i) => { const inp = h('input', { type: ev.multi ? 'checkbox' : 'radio', name: 'q' + ev.id, onchange: () => { if (!ev.multi) picked.clear(); inp.checked ? picked.add(o.label) : picked.delete(o.label); } }); return h('label', null, inp, h('span', null, h('b', null, o.label), o.description ? h('div', { class: 'muted' }, o.description) : null)); });
  const send = (labels) => answerAsk(C, card, '/api/chat/answer', { id: ev.id, labels });
  // your own words: always available, and the only choice when the question has no options
  const own = h('input', { type: 'text', class: 'q-own', placeholder: (ev.options || []).length ? 'Or type your own answer…' : 'Type your answer…', 'aria-label': 'Your answer', style: 'width:100%;margin:8px 0;padding:8px 10px;border-radius:8px;border:1px solid var(--line,#444);background:var(--panel2,transparent);color:inherit' });
  const answer = () => { const t = own.value.trim(); const labels = [...picked]; if (t) labels.push(t); if (!labels.length) { own.focus(); return; } send(labels); };
  own.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); answer(); } });
  const card = h('div', { class: 'approve question', id: 'q-' + ev.id, role: 'alertdialog', 'aria-label': 'Axon has a question' }, h('h4', null, (ev.header ? ev.header + ': ' : '') + ev.question), ...opts, own,
    h('div', { class: 'acts' }, h('button', { class: 'btn primary', onclick: answer }, 'Answer'), h('button', { class: 'btn', onclick: () => send(null) }, 'Skip')));
  C.dock.append(card);
}

function subagentEvent(C, ev) {
  const cur = C.cur; if (C.replaying) { (cur ? cur.body : C.feed).append(notice((ev.phase === 'start' ? 'Subagent started: ' : 'Subagent ' + ev.status + ': ') + ev.agent_type + ' ' + ev.title)); return; }
  const line = (ev.phase === 'start' ? 'Subagent started: ' : 'Subagent ' + ev.status + ': ') + ev.agent_type + ' · ' + ev.title + (ev.phase === 'end' ? (COST_ON ? ' · ' + usd(ev.cost) : '') + ' · ' + tok((ev.input_tokens || 0) + (ev.output_tokens || 0)) + ' tokens · ' + dur(ev.duration_s) : '');
  const n = notice('', ev.status === 'error' ? 'bad' : '');
  n.append(h('a', { class: 'plink', href: '#/agents/' + encodeURIComponent(C.sid) }, line));
  (cur ? cur.body : C.feed).append(n);
  refreshSubs(C);
}
async function refreshSubs(C) {
  if (!C.sid) return;
  try { const d = await api('/api/subagents?session=' + encodeURIComponent(C.sid)); C.subs = d.subagents; C.subNotes = d.notes; drawRail(C); } catch (e) { /* none yet */ }
}
async function tailHistory(C, adopt) {
  if (!C.sid) return;
  try {
    const p = await api('/api/session/' + encodeURIComponent(C.sid) + '?after=' + C.lastIdx + '&limit=200');
    if (p.meta) { C.meta = chatMeta(p.meta); if (C.meta.title && C.tab) setTabTitle(C.tab, C.meta.title.slice(0, 26)); if (typeof wbTitleSync === 'function') wbTitleSync(); }   // the chat's name, once it has one
    if (p.entries.length) { if (adopt) { C.lastIdx = p.entries[p.entries.length - 1].i; } else { historyNodes(p.entries, C).forEach(n => C.feed.append(n)); C.lastIdx = p.entries[p.entries.length - 1].i; } }
    return p.entries.length;
  } catch (e) { return 0; }
}
async function finishTurn(C, ev, ts, how) {
  const cur = C.cur;
  if (cur) {
    liveWriteDone(cur); finishThink(C, cur, ts); flushProse(cur);
    cur.running = false; cur.stepText = ''; cur.waitStart = 0; axHandReset(cur.step);      // no step comes after the last one
    const secs = ev && ev.duration_s != null ? Math.max(0, ev.duration_s - cur.waited) : (ts != null && cur.t0 != null ? Math.max(0, ts - cur.t0 - cur.waited) : null);
    if (ev) { cur.cost = ev.cost_usd != null ? ev.cost_usd : cur.cost; cur.costKnown = ev.cost_usd != null || cur.cost > 0; }
    const word = ev ? turnWord(ev.stop_reason) : '';
    const stopped = ev ? ev.stop_reason === 'interrupted' : how !== 'error';   // the user pressed Stop: not a failure, and not an error box
    cur.endNote = ev && !['Done'].includes(word) && !ev.is_error ? word : '';
    cur.title.textContent = ev && !ev.is_error ? (secs != null ? 'Worked for ' + axDur(secs) : 'Worked') : (!stopped && (how === 'error' || (ev && ev.is_error)) ? 'Failed' : 'Stopped') + (secs != null ? ' after ' + axDur(secs) : '');
    cur.el.textContent = ''; cur.el.removeAttribute('data-t0');
    setMk(cur.mk, ev && !ev.is_error ? 'ok' : stopped ? 'stop' : 'bad');
    cur.art.querySelectorAll('[data-t0]').forEach(e => { e.removeAttribute('data-t0'); e.textContent = ''; });
    cur.art.querySelectorAll('.step .mk.run, .step .mk.wait, .tool .mk.run, .tool .mk.wait').forEach(m => setMk(m, 'stop'));
    cur.art.querySelectorAll('.fib i.run, .fib i.wait').forEach(i => { i.className = 'stop'; });
    cur.art.querySelectorAll('.approve').forEach(a => a.remove()); C.dock?.replaceChildren();
    for (const c of Object.values(cur.tools)) if (c.axText == null) {
      c.axPanes.out.replaceChildren(h('span', { class: 'muted' }, 'No result: the turn ended first.'));
      if (c.dataset.state === 'wait') c.querySelector('.ta').textContent = axNotRun(c.axName, c.axIn);
      if (c.dataset.state === 'wait' || c.dataset.state === 'run') setToolState(c, 'stop');
    }
    cur.art.querySelectorAll('.hp').forEach(a => a.classList.remove('hp'));
    cur.art.querySelectorAll('.pgroup .ptitle').forEach(g => { g.textContent = g.textContent.replace(/^\d+ of (\d+) calls running in parallel$/, '$1 calls').replace(/^(\d+) calls running in parallel$/, '$1 calls'); });
    cur.art.querySelectorAll('.pgroup[data-state=run]').forEach(g => { g.dataset.state = 'stop'; });
    headMeta(cur, true);
    try { const u = typeof axTurnUsage === 'function' ? axTurnUsage(cur) : null; if (u && !cur.art.querySelector('.tusage')) cur.art.insertBefore(u, cur.art.querySelector(':scope > .mxa')); } catch (e) { console.warn('usage', e); }
    cur.art.dataset.done = '1';
    foldSteps(cur.art);   // the reply is finished: its steps stay, and its hover actions (Copy, Regenerate, Bookmark...) may show
    if (stopped && ev) cur.answer.append(notice('Stopped', ''));
    else if (ev && ev.is_error) cur.answer.append(turnError(ev.result || ev.error || 'The turn failed.', C));
    if (ev && ev.verification) cur.answer.append(notice(ev.verification.text, ''));     // what checked the changes (agent/evidence.py)
  }
  C.cur = null;
  settleSpinners(C, false);
  if (C.replaying) return;
  if (C.stopping) { C.stopping = false; drawHead(C); }
  if (C.st) { C.st.busy = false; drawHeadStatus(C); }   // the composer goes back to Send at once; the state read below confirms it
  refreshState(C, true); refreshSubs(C); setTimeout(() => { if (!C.closed) refreshState(C, true); }, 900);
  AX.t = 0; axChats();
  GIT_CACHE.t = 0; if (typeof treeReload === 'function' && TREE.cache['']) treeReload();
  // The turn is already drawn by the same code that draws a stored one: keep it, and only move the stored position forward.
  if (ev && C.sid) await tailHistory(C, true);
  stick(C);
}

// ----- right panel (live progress) -----
let GIT_CACHE = { t: 0, files: {} };
async function gitFiles() { if (Date.now() - GIT_CACHE.t > 6000) { GIT_CACHE.t = Date.now(); try { GIT_CACHE.files = (await api('/api/git/status')).files; renderRightSoon(); } catch (e) { /* no git */ } } return GIT_CACHE.files; }
let rrT = 0; function renderRightSoon() { clearTimeout(rrT); rrT = setTimeout(renderRight, 150); }
// The Progress panel is built by wbRail (dash_js_workbench.py): Environment, Context, Usage, Plan, Connectors and Changes.
function drawRail(C) {
  if (UI.chat !== C) return;
  wbRail(C);
  gitFiles();
  if (!C.subLoaded && C.sid) { C.subLoaded = true; refreshSubs(C); }
}

// ----- composer -----
function buildComposer(C) {
  const ta = h('textarea', { id: 'msg', rows: 1, placeholder: matchMedia('(max-width:600px)').matches ? 'Message Axon' : 'Message Axon   (/ commands, @ files, ! shell, drop files here)', 'aria-label': 'Message' });
  const chips = h('div', { class: 'chips' });
  const pop = h('div', { class: 'pop', hidden: true });
  const send = h('button', { class: 'btn primary', id: 'send-btn', type: 'button' }, 'Send');
  const queueBtn = h('button', { class: 'btn', type: 'button', hidden: true, title: 'Wait until the current turn ends, then send' }, 'Send after this turn');
  const sendNow = h('button', { class: 'btn', type: 'button', hidden: true, title: 'Stop the current turn and send this message now' }, 'Stop and send now');
  const status = h('span', { class: 'muted', id: 'cstatus' }, SEND_HINT);
  const banner = h('div', { class: 'notice warn provider-banner', hidden: true });
  const heldEl = h('div', { class: 'heldbox', hidden: true });
  const root = h('div', { class: 'composer' }, banner, heldEl, chips, h('div', { class: 'box' }, pop, ta), status, h('div', { class: 'cbar' }, wbPlus(C, ta), wbFooter(C), h('span', { class: 'sp' }), C.head, wbMic(C, ta), h('span', { class: 'csend' }, queueBtn, sendNow, send)));
  if (typeof axGhost === 'function') axGhost(C, ta);
  C.heldEl = heldEl; C.ta = ta; C.pop = pop; C.chipsEl = chips; C.sendBtn = send;
  const checkReady = async () => {
    try {
      const r = await api('/api/provider/ready?session=' + encodeURIComponent(C.sid)); banner.hidden = r.ready;
      // a new chat has no state of its own: its footer follows the model chosen in Settings
      if (!C.st && r.current && r.current.model) { for (const o of [state.info, UI.status]) if (o) o.model = r.current.model; wbFooterDraw(C); }
      if (!r.ready) banner.replaceChildren(h('span', null, h('b', null, 'Chat is not set up yet. '), r.reason), h('a', { class: 'btn primary', href: '#/settings/providers' }, 'Open Providers'));
    } catch (e) { /* the status pill shows connection problems */ }
  };
  C.checkReady = checkReady; checkReady();
  const rdy = setInterval(() => { if (!C.closed && !document.hidden) checkReady(); }, 6000); onLeave(() => clearInterval(rdy));
  const histKey = 'axon-prompts';
  try { C.hist = JSON.parse(lsGet(histKey) || '[]'); } catch (e) { C.hist = []; }
  // After every change of the text, typed or set by a script: the height follows it (the style sheet holds the maximum), and so does shell mode.
  const auto = () => {
    const top = C.feed && C.feed.scrollTop;      // measuring shrinks the box for a moment, which would pull the chat up for good
    ta.style.height = 'auto'; ta.style.height = ta.scrollHeight + 'px';
    if (C.feed) C.feed.scrollTop = top;
    C.shellMode = ta.value.startsWith('!'); ta.classList.toggle('shellmode', C.shellMode); status.classList.toggle('on', C.shellMode);
    status.textContent = C.shellMode ? 'Shell mode: runs the command in the project folder, then Axon sees the output.' : SEND_HINT;
  };
  // What is typed and not sent stays with its chat: through a reload, another tab, a closed window.
  const draftKey = () => 'axon-draft:' + (C.sid || 'new:' + ((state.ws || {}).workspace || ''));
  let draftT = 0; const keepDraft = () => { clearTimeout(draftT); draftT = 0; if (ta.value.trim()) lsSet(draftKey(), ta.value.slice(0, 100000)); else lsDel(draftKey()); };
  const leaving = () => { if (draftT) keepDraft(); };
  addEventListener('pagehide', leaving); onLeave(() => { leaving(); removeEventListener('pagehide', leaving); });
  ta.addEventListener('input', () => { clearTimeout(draftT); draftT = setTimeout(keepDraft, 400); });
  let width = 0; new ResizeObserver(() => { if (root.clientWidth !== width) { width = root.clientWidth; auto(); } }).observe(root);      // a turned phone or a side panel wraps the lines anew
  const redrawChips = () => {
    chips.replaceChildren();
    for (const [chip, meta] of Object.entries(C.chips)) {
      if (!ta.value.includes(chip)) { delete C.chips[chip]; continue; }
      chips.append(axChipEl(chip, meta, () => { ta.value = ta.value.replace(chip, '').replace(/ {2,}/g, ' '); delete C.chips[chip]; redrawChips(); auto(); }));
    }
  };
  const addChip = (meta) => { const sep = ta.value && !/\s$/.test(ta.value) ? ' ' : ''; ta.value += sep + meta.chip + ' '; C.chips[meta.chip] = meta; redrawChips(); auto(); ta.focus(); if (meta.secrets && meta.secrets.length) toast((meta.name || meta.chip) + ' looks like it holds a secret (' + meta.secrets.slice(0, 3).join(', ') + '). It will be sent to the model unless you remove it with the x on its chip.'); };
  async function upload(file) {
    const tag = h('span', { class: 'chip' }, h('span', { class: 'spin' }), file.name); chips.append(tag);
    try {
      if (file.size > 64 * 1024 * 1024) throw new Error(file.name + ' is over 64 MB; reference it by path instead');
      await ensureChat(C);
      const r = await fetch('/api/attach?name=' + encodeURIComponent(file.name || 'pasted') + '&session=' + encodeURIComponent(C.sid), { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/octet-stream' }, body: file });
      const j = await r.json(); if (!r.ok) throw new Error(j.error || 'upload failed');
      tag.remove(); addChip(j);
    } catch (e) { tag.remove(); toast(e.message); }
  }
  async function pasteText(text) {
    const tag = h('span', { class: 'chip txt' }, h('span', { class: 'spin' }), 'saving pasted text (' + text.split('\n').length.toLocaleString() + ' lines)'); chips.append(tag);
    try { await ensureChat(C); const j = await api('/api/attach/text', { session: C.sid, text }); tag.remove(); addChip(j); toast('Pasted text kept as an attachment: ~' + tok(j.tokens) + ' tokens' + (j.limit_tokens && j.tokens > j.limit_tokens ? '. Axon will send its start and end and read the rest from the saved file.' : '.')); }
    catch (e) { tag.remove(); toast(e.message); }
  }
  ta.addEventListener('paste', (e) => {
    const cd = e.clipboardData; if (!cd) return;
    const files = axClipboardFiles(cd);
    if (files.length) { e.preventDefault(); files.forEach(C.uploadFile); return; }
    const text = cd.getData('text'); if (text && (text.length > 20000 || text.split('\n').length > 200)) { e.preventDefault(); pasteText(text); }
  });
  axComposerDrop(C, { addChip, upload, chips, ta });     // dropping is handled once for the whole chat view (dash_js_files.py)

  // popups: / commands and @ files
  let items = [], sel = 0, mode = '';
  const closePop = () => { pop.hidden = true; items = []; mode = ''; };
  const showPop = (list, kind) => { items = list; sel = 0; mode = kind; pop.replaceChildren(...cmdPopNodes(list, accept)); pop.hidden = !list.length; };
  const accept = (i) => {
    const it = items[i]; if (!it) return;
    const v = ta.value, pos = ta.selectionStart;
    if (mode === 'prompt') { closePop(); axPromptUse(C, ta, it.prompt); return; }
    if (mode === 'cmd') { ta.value = it.value + ' ' + v.slice(pos).replace(/^\S*/, '').trimStart(); }
    else { const before = v.slice(0, pos).replace(/@[^\s]*$/, '@' + it.value + ' '); ta.value = before + v.slice(pos); }
    closePop(); auto(); ta.focus();
  };
  async function suggest() {
    const v = ta.value, pos = ta.selectionStart;
    if (C.shellMode) { closePop(); return; }
    const first = v.split('\n')[0];
    if (/^\/\S*$/.test(first) && pos <= first.length) {
      if (!C.cmds) { try { C.cmds = (await api('/api/commands?session=' + encodeURIComponent(C.sid))).commands; } catch (e) { C.cmds = []; } }
      if (ta.value.split('\n')[0] !== first) return;                     // the box changed (or was sent) while the list loaded
      showPop(cmdSuggest(C.cmds, first, C.hist), 'cmd'); return;       // fuzzy, grouped, recent first (dash_js_cmdcards.py)
    }
    if (/^#[^\s#]*$/.test(first) && pos <= first.length) {            // # lists the saved prompts (dash_js_library.py)
      let l = []; try { l = await axPromptItems(C, first.slice(1)); } catch (e) { /* no list */ }
      if (ta.value.split('\n')[0] !== first) return;
      showPop(l, 'prompt'); return;
    }
    const m = v.slice(0, pos).match(/@([^\s@]*)$/);
    if (m) {
      const q = m[1]; clearTimeout(C.ft);
      C.ft = setTimeout(async () => { try { const d = await api('/api/files/search?q=' + encodeURIComponent(q || '.')); showPop(d.files.slice(0, 12).map(f => ({ label: f.split('/').pop(), value: f, hint: f.includes('/') ? f : '' })), 'file'); } catch (e) { closePop(); } }, 120);
      return;
    }
    closePop();
  }
  ta.addEventListener('input', () => { auto(); suggest(); });
  ta.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;      // Enter or an arrow that picks a word in an input method (Safari says so only with 229)
    if (!pop.hidden && items.length) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); sel = (sel + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length; cmdPopSelect(pop, sel); return; }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey && (mode === 'file' || mode === 'prompt'))) { e.preventDefault(); accept(sel); return; }
      if (e.key === 'Enter' && !e.shiftKey && mode === 'cmd' && ta.value.trim() !== items[sel].value) { e.preventDefault(); accept(sel); return; }
      if (e.key === 'Escape') { closePop(); return; }
    }
    if (e.key === 'ArrowUp' && !ta.value && C.hist.length) { e.preventDefault(); C.hpos = Math.min(C.hist.length - 1, C.hpos + 1); ta.value = C.hist[C.hist.length - 1 - C.hpos]; auto(); return; }
    if (e.key === 'ArrowDown' && C.hpos >= 0) { e.preventDefault(); C.hpos--; ta.value = C.hpos >= 0 ? C.hist[C.hist.length - 1 - C.hpos] : ''; auto(); return; }
    if (isSendKey(e)) { e.preventDefault(); go(true); }
  });
  // A file typed as @name (not picked as a chip) is sent like any other: warn before it goes if it looks like it holds a secret.
  async function typedFilesAreSafe(text) {
    const typed = [...new Set([...text.matchAll(/(?:^|\s)@([^\s@]+)/g)].map(m => m[1]).filter(n => !C.chips['@' + n]))].slice(0, 8);
    if (!typed.length) return true;
    let items; try { items = (await api('/api/attach/paths', { session: C.sid, paths: typed })).items; } catch (e) { return true; }
    const risky = items.filter(i => i.secrets && i.secrets.length);
    if (!risky.length) return true;
    return wbConfirm('Send a file that may hold a secret?', [
      ...risky.map(i => h('p', null, h('b', null, i.name), ' looks like it holds a secret (' + i.secrets.slice(0, 3).join(', ') + ').')),
      'It will be sent to the model with your message. Cancel to edit the message first.'], 'Send anyway', true);
  }
  async function go(steer) {
    const text = ta.value.trim(); if (!text || C.locked) return;
    if (axPromptSlash(C, ta, text)) return;                  // a bare /prompt opens the saved prompts
    C.hist.push(text); C.hist = C.hist.slice(-80); lsSet(histKey, JSON.stringify(C.hist)); C.hpos = -1;
    if (text.startsWith('!') && text.length > 1) { ta.value = ''; auto(); closePop(); keepDraft(); return shellFromChat(C, text.slice(1).trim()); }
    if (!(await typedFilesAreSafe(text))) { C.hist.pop(); return; }
    ta.value = ''; auto(); closePop(); redrawChips(); keepDraft();
    C.atBottom = true;                       // sending is a reason to look at the newest reply
    C.feed.querySelectorAll('.send-err').forEach(x => x.remove());
    send.disabled = true;
    try {
      await ensureChat(C);
      const r = await sendChat(C, { session: C.sid, text, steer, cards: true });
      if (r.queued) { (C.qtext = C.qtext || {})[r.id] = text; C.lastQueued = r.id; }
      if (r.command) { commandResultCard(C, text, r); if (r.state) { C.st = r.state; C.runtime = true; if (!C.es) connectEvents(C, r.state); drawHead(C); drawRail(C); } }
      else {
        if (!C.runtime) { C.runtime = true; await refreshState(C); if (!C.es) connectEvents(C, { busy: true, seq: 0 }); }
        if (r.session && (!location.hash || location.hash === '#/chat' || location.hash === '#/chat/')) { history.replaceState(null, '', '#/chat/' + encodeURIComponent(r.session)); if (C.tab) C.tab.hash = '#/chat/' + encodeURIComponent(r.session); savePrefs(); }
      }
    } catch (e) {
      if (!ta.value.trim()) { ta.value = text; auto(); keepDraft(); }      // not over something typed meanwhile
      if (e.status === 423 || /another terminal/i.test(e.message)) { C.meta = Object.assign(C.meta || {}, { held_by: { pid: '?', owner: 'terminal', started: Date.now() / 1000 } }); lockNote(C); }
      else if (e.status === 412) { checkReady(); C.feed.append(sendError(e.message)); }
      else if (e.status !== 401) C.feed.append(sendError('Could not send this message, it is still in the message box. ' + e.message));
      stick(C);
    } finally { send.disabled = false; const ae = document.activeElement; if (!ae || ae === document.body || root.contains(ae)) ta.focus(); }   // not out of a card or a dialog opened meanwhile
  }
  send.addEventListener('click', () => go(true));
  queueBtn.addEventListener('click', () => go(false));
  sendNow.addEventListener('click', async () => { C.lastQueued = null; await go(false); await stopTurn(C, { keep: C.lastQueued }); });
  // While Axon works the box offers Stop; once there is text, also the three ways of sending it.
  const sync = setInterval(() => { const busy = !!(C.st && C.st.busy), typed = !!ta.value.trim(); const set = (el, k, v) => { if (el[k] !== v) el[k] = v; };      // a write that changes nothing still wakes everything that watches the page
    set(queueBtn, 'hidden', !(busy && typed)); set(sendNow, 'hidden', !(busy && typed)); set(send, 'hidden', busy && !typed); set(send, 'textContent', busy ? 'Add to this turn' : 'Send'); }, 150);
  onLeave(() => clearInterval(sync));
  setTimeout(() => { const pre = lsGet('axon-prefill'); if (pre) lsSet('axon-prefill', ''); const text = pre || lsGet(draftKey()); if (text && !ta.value) { ta.value = text; auto(); } ta.focus(); }, 50);
  C.upload = upload;
  return h('div', { class: 'composer-wrap' }, C.dock, C.queueEl, root, (typeof cfForecastLine === 'function' ? cfForecastLine(C, ta) : null));
}
function commandResultCard(C, line, r) {
  if (r.open) { location.hash = r.open; return; }
  if (cmdCardShow(C, line, r)) return;                // neat card (dash_js_cmdcards.py); falls through for pickers that need the terminal
  const card = h('div', { class: 'cmd-card' }, h('div', { class: 'steprow' }, h('b', null, line), h('span', null, r.done ? (r.ms || 0) + ' ms' : 'still running...'), r.ok === false ? h('span', { class: 'bad' }, 'failed') : null));
  if (r.message) card.append(notice(r.message, r.ok === false ? 'warn' : ''));
  const out = h('div', { class: 'cmd-out', html: r.html || '' }); if (r.html) { card.append(out); termHint(card, r); }
  C.feed.querySelector('.empty-chat')?.remove(); C.feed.append(card); decorate(card); stick(C);
  if (!r.done) { const poll = setInterval(async () => { try { const j = await api('/api/command/job?id=' + r.id); if (j.done) { clearInterval(poll); out.innerHTML = j.html || ''; card.append(out); decorate(card); } } catch (e) { clearInterval(poll); } }, 1000); onLeave(() => clearInterval(poll)); }
}
async function shellFromChat(C, cmd) {
  const stop = h('button', { class: 'mini danger', type: 'button', title: 'Stop this command' }, 'Stop');
  const card = h('div', { class: 'cmd-card' }, h('div', { class: 'steprow' }, h('b', { class: 'sh-cmd' }, '$ ' + cmd), h('span', { class: 'sh-state' }, 'running...'), stop));
  const out = h('pre', { class: 'cmd-out nolink', style: 'max-height:40vh' }); card.append(out);
  C.feed.querySelector('.empty-chat')?.remove(); C.feed.append(card); stick(C);
  let job; try { job = await api('/api/shell/run', { command: cmd }); } catch (e) { out.textContent = e.message; stop.remove(); return; }
  stop.addEventListener('click', () => { stop.disabled = true; api('/api/shell/kill', { id: job.id }).catch(e => toast(e.message)); });
  const plain = []; let q = [], timer = 0, shown = 0, trimmed = false;
  // Batched like the Shell page: one layout per 60 ms, and only the newest 300 KB is kept on screen.
  const flush = () => {
    timer = 0; const batch = q; q = []; if (!batch.length) return;
    for (const ev of batch) { const s = document.createElement('span'); s.innerHTML = ev.html; out.append(s); const t = s.textContent; plain.push(t); shown += t.length; }
    while (shown > 300000 && out.firstChild && out.childNodes.length > 1) { shown -= (out.firstChild.textContent || '').length; out.removeChild(out.firstChild); trimmed = true; }
    if (trimmed && !out.dataset.cut) { out.dataset.cut = '1'; card.querySelector('.sh-state').textContent += ' (older output trimmed here; Axon still gets the end of it)'; }
    stick(C);
  };
  const es = new EventSource('/api/shell/stream?id=' + job.id + '&since=0');
  es.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    if (ev.type === 'out') { q.push(ev); if (!timer) timer = setTimeout(flush, 60); }
    else if (ev.type === 'refused') { out.append(h('div', { class: 'refused' }, ev.message)); stop.remove(); }
    else if (ev.type === 'exit') { es.close(); clearTimeout(timer); flush(); stop.remove(); const st = card.querySelector('.sh-state'); st.textContent = ev.refused ? 'not run' : (ev.killed ? 'stopped' : 'exit ' + ev.code) + ' · ' + dur(ev.duration || 0);
      if (!ev.refused) { let tail = plain.join('').slice(-20000); const text = 'I ran `' + cmd + '` (' + (ev.killed ? 'stopped by the user' : 'exit code ' + ev.code) + '). Output:\n```\n' + tail + '\n```'; sendChat(C, { session: C.sid, text, steer: true }).then(r => { if (!C.runtime) refreshState(C); }).catch(() => { }); } }
  };
  es.onerror = () => es.close();
}
