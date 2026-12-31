
// ---------- Progress panel: Environment, Context, Usage, Plan, Connectors, Changes ----------
const WB_CTX_COLORS = { messages: 'var(--c-msg)', system_tools: 'var(--c-sys)', mcp_tools: 'var(--c-mcp)', skills: 'var(--c-skill)', system_prompt: 'var(--c-prompt)', mcp_instructions: 'var(--c-minst)', custom_agents: 'var(--c-agent)', memory_files: 'var(--c-mem)', autocompact: 'var(--c-buf)', free: 'transparent' };
const WB_CTX_HELP = {
  messages: 'Everything said so far: your messages, the replies and every tool result. This is the part that grows. Expand it to drop or pin the largest results.',
  system_tools: 'The definitions of Axon’s own tools (read, edit, shell, search and so on) that are sent with every request.',
  mcp_tools: 'Tool definitions from connected MCP servers that are loaded into every request. Tools behind ToolSearch are listed as deferred and cost nothing until fetched.',
  skills: 'The names and one-line descriptions of installed skills. A skill’s full text is loaded only when it is used.',
  system_prompt: 'Axon’s own instructions, the environment, git status and the repo map.',
  mcp_instructions: 'Usage notes that connected MCP servers ask to be included in the prompt.',
  custom_agents: 'The list of custom sub-agents Axon can start with the Task tool.',
  memory_files: 'Your AXON.md style instruction files and saved memories that were loaded at the start.',
  autocompact: 'Room held back so a long reply fits and Axon can compact the conversation before the window is full.',
  free: 'What is left before the conversation has to be compacted.',
};
const WB_EXP = new Set(); const WB_BUSY = {};
function wbPctTxt(v) { return (v || 0).toFixed(1) + '%'; }
function wbTok(n) { return n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, '') + 'M' : n >= 1e3 ? (n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(/\.0$/, '') + 'k' : String(Math.round(n || 0)); }
async function wbFetch(key, url, ttl, set, C) {
  const now = Date.now(); const rec = WB_BUSY[key] || (WB_BUSY[key] = { t: 0, on: false });
  if (rec.on || now - rec.t < ttl) return; rec.on = true; rec.t = now;
  try { set(await api(url)); } catch (e) { /* the section stays as it was */ } rec.on = false; renderRightSoon();
}
function wbRailData(C) {
  const st = C.st || {}; const busy = !!st.busy; const sig = (C.steps || []).length + ':' + busy + ':' + ((st.context || {}).used || 0);
  const sidq = encodeURIComponent(C.sid || '');
  const other = WB.ctxSid !== C.sid; if (other) { WB.ctxSid = C.sid; WB.ctx = null; WB.ctxNone = false; }      // never the numbers of the chat shown before
  if (C.sid) { const force = other || C.wbSig !== sig; C.wbSig = sig; if (force) { WB_BUSY.ctx = Object.assign(WB_BUSY.ctx || { on: false }, { t: 0 }); WB_BUSY.usage = Object.assign(WB_BUSY.usage || { on: false }, { t: 0 }); }   // a turn starting or ending also refreshes the spending
    wbFetch('ctx', '/api/workbench/context?session=' + sidq, busy ? 2500 : 20000, (d) => { if (WB.ctxSid !== C.sid) { WB_BUSY.ctx.t = 0; return; } WB.ctx = d.none ? null : d; WB.ctxNone = !!d.none; const n = WB.nodes.memory; if (n && n.P.redraw) n.P.redraw(); }, C);
    wbFetch('usage', '/api/workbench/usage?session=' + sidq, 45000, (d) => { WB.lim = d; }, C); }
  const starts = busy && WB.conn && WB.conn.servers.some(s => /connecting|not connected/.test(s.status));      // they connect with the first message
  wbFetch('conn', '/api/workbench/connectors', starts ? 2000 : 20000, (d) => { WB.conn = d; }, C);
  wbFetch('chg', '/api/workbench/changes', busy ? 5000 : 15000, (d) => { WB_CHG = d; wbSyncGit(d); }, C);
  if (C.wbChgSig !== sig) { C.wbChgSig = sig; clearTimeout(C.wbT); C.wbT = setTimeout(() => wbRefreshChanges(true), 1200); for (const id of ['tasks', 'plan']) { const n = WB.nodes[id]; if (n && n.P.redraw && wbIsOpen(id)) n.P.redraw(); } }
}
function wbRail(C) {
  const r = document.getElementById('rpbody'); if (!r) return;
  wbRailData(C); wbFooterDraw(C);
  const st = C.st || {};
  const sec = (title, kids, right, cls) => h('section', { class: 'rs ' + (cls || '') }, h('h3', { class: 'rh' }, h('span', null, title, typeof helpTip === 'function' ? helpTip('progress:' + title) : null), right || null), ...[].concat(kids).filter(Boolean));
  const row = (icon, left, right, fn, title, cls) => { const e = h(fn ? 'button' : 'div', { class: 'rrow ' + (cls || ''), type: fn ? 'button' : null, title: title || '', onclick: fn || null }, icon ? wbIco(icon) : null, left, h('span', { style: 'flex:1' }), right || null); return e; };
  const kids = [];
  // Environment
  const ws = state.ws || {}; const path = (st.workspace || ws.workspace || '').replace(/^\/Users\/[^/]+/, '~');
  const git = ws.git || {};
  kids.push(sec('Environment', [
    row('computer', h('span', { class: 'rl' }, 'This computer'), h('span', { class: 'rr ' + (st.sandbox ? 'ok' : ''), title: st.sandbox ? 'Shell commands run inside the OS sandbox' : 'Shell commands are not sandboxed' }, st.sandbox ? 'Sandbox on' : 'Sandbox off')),
    row('folder', h('span', { class: 'rl' }, h('b', null, ws.name || 'workspace'), h('span', { class: 'muted rp' }, ' · ' + path)), null, () => folderChooser(), (st.workspace || ws.workspace || '') + '  (click to change folder)'),
    git.repo ? row('branch', h('span', { class: 'rl' }, git.branch || 'detached'), git.changed ? h('span', { class: 'rr muted' }, git.changed + ' changed') : null, (e) => wbBranchMenu(e.currentTarget), 'Branches and worktrees', 'branchrow') : null,
    st.external ? h('div', { class: 'rnote' }, 'Attached to the running terminal session.') : null]));
  // What goes on now stands first: plan, running tools, sub-agents, queue and background tasks, only with content
  const running = C.feed ? [...C.feed.querySelectorAll('.live-tool')].filter(d => d.querySelector('.spin')) : [];
  const todos = st.todos || []; const done = todos.filter(t => t.status === 'completed').length;
  if (todos.length) kids.push(sec('Plan', h('div', null, h('div', { class: 'bar thin' }, h('i', { style: 'width:' + Math.round(100 * done / todos.length) + '%' })), ...todos.slice(0, 12).map(t => h('div', { class: 'todo ' + (t.status === 'completed' ? 'done' : t.status === 'in_progress' ? 'now' : '') }, h('span', null, t.status === 'completed' ? '✓' : t.status === 'in_progress' ? '▶' : '○'), h('span', null, t.status === 'in_progress' && t.active ? t.active : t.content))), todos.length > 12 ? h('button', { class: 'plink', type: 'button', onclick: () => wbOpen('plan') }, '+' + (todos.length - 12) + ' more') : null), h('span', { class: 'muted' }, done + '/' + todos.length)));
  if (running.length) kids.push(sec('Running tools', running.map(d => h('div', { class: 'rrow static' }, h('span', { class: 'dot running' }), h('span', { class: 'rl' }, d.querySelector('.tn').textContent + ' ' + (d.querySelector('.ta').textContent || ''))))));
  const subs = C.subs || [];
  if (subs.length) kids.push(sec('Sub-agents', subs.map(s => h('a', { class: 'rrow', href: s.session_id ? '#/agent/' + encodeURIComponent(s.session_id) : '#/agents/' + encodeURIComponent(C.sid) }, h('span', { class: 'dot ' + (s.live ? 'running' : s.status) }), h('span', { class: 'rl' }, (s.type ? s.type + ' · ' : '') + s.title), h('span', { class: 'rr muted' }, s.live && s.max_steps ? s.steps + '/' + s.max_steps : (COST_ON && s.cost != null ? usd(s.cost) : '')))), h('a', { class: 'plink', href: '#/agents/' + encodeURIComponent(C.sid || '') }, 'open')));
  const queue = st.queue || [];
  if (queue.length) kids.push(sec('Queue', queue.map(q => h('div', { class: 'rrow static' }, h('span', { class: 'rl', title: q.text }, (q.steer ? '↪ ' : '') + q.text), h('button', { class: 'mini', onclick: async () => { await api('/api/chat/queue/remove', { session: C.sid, id: q.id }); refreshState(C, true); } }, 'Remove')))));
  const bg = st.background || [];
  if (bg.length) kids.push(sec('Background work', bg.map(b => h('button', { class: 'rrow', type: 'button', title: (b.command || b.title) + (b.doing ? '\n' + b.doing : ''), onclick: () => wbOpen('tasks') }, h('span', { class: 'dot ' + (b.status === 'running' ? 'running' : b.status === 'completed' ? 'finished' : 'error') }), h('span', { class: 'rl' }, b.title), h('span', { class: 'rr muted' }, b.status === 'running' ? b.kind : b.status === 'completed' ? 'done' : b.status === 'cancelled' ? 'stopped' : 'failed')))));
  kids.push(wbContextSection(C, sec));
  if (COST_ON) kids.push(wbUsageSection(C, sec));
  kids.push(wbConnectorsSection(C, sec));
  kids.push(wbChangesSection(C, sec));
  kids.push(h('div', { class: 'rfoot' }, h('button', { class: 'rfid', type: 'button', title: 'Copy the session id', onclick: () => axCopy(C.sid || '') }, C.sid ? C.sid : 'New chat, nothing saved yet'), h('span', null, 'axon ' + ((state.info || {}).version || ''))));
  r.replaceChildren(...kids.filter(Boolean));
}
function wbContextSection(C, sec) {
  const st = C.st || {}; const d = WB.ctx; const real = st.context || {};
  if (!d) {
    const w = real.window; return sec('Context', w ? [h('div', { class: 'cx-head' }, h('b', null, real.pct + '% used'), h('span', { class: 'muted num' }, wbTok(real.used) + ' / ' + wbTok(w))), h('div', { class: 'cx-bar' }, h('i', { style: 'width:' + Math.min(100, real.pct) + '%;background:var(--c-msg)' }))]
      : [h('p', { class: 'rnote' }, C.sid ? (WB.ctxNone ? 'This chat is not loaded. Its next message shows the numbers again.' : 'Reading the context…') : 'Nothing in context yet. Send a message and the breakdown appears here.')]);
  }
  const used = real.used && real.used > d.used ? real.used : d.used; const pct = d.window ? Math.round(100 * used / d.window) : d.pct;
  const head = h('div', { class: 'cx-head', title: d.estimate }, h('b', null, pct + '% used'), h('span', { class: 'muted num' }, (d.calibrated || real.used ? '' : '~') + wbTok(used) + ' / ' + wbTok(d.window)));
  const bar = h('div', { class: 'cx-bar', role: 'img', 'aria-label': pct + '% of the context window is used' }, ...d.rows.filter(x => x.key !== 'free' && x.tokens > 0).map(x => h('i', { class: x.key === 'autocompact' ? 'buf' : '', style: 'width:' + Math.max(0.4, 100 * x.tokens / d.window) + '%;background:' + WB_CTX_COLORS[x.key], title: x.label + ': ' + wbTok(x.tokens) })));
  const expandable = { messages: 1, skills: 1, mcp_tools: 1, memory_files: 1, custom_agents: 1 };
  const ins = (key) => '#/context/' + key + (C.sid ? '?s=' + encodeURIComponent(C.sid) : '');
  const legend = d.rows.map(x => {
    const can = expandable[x.key] && (d.lists[x.key] || []).length; const open = can && WB_EXP.has(x.key);
    const peek = can ? h('button', { class: 'cx-peek', type: 'button', 'aria-expanded': String(!!open), 'aria-label': 'Quick peek at ' + x.label, title: 'Quick peek here without leaving the chat', onclick: () => { open ? WB_EXP.delete(x.key) : WB_EXP.add(x.key); wbRail(C); } }, '▶') : null;
    return h('div', { class: 'cx-row lnk', title: WB_CTX_HELP[x.key] + (x.key === 'messages' || x.key === 'free' || x.key === 'autocompact' ? '' : ' (estimate)') + '  Click to see exactly what is inside.' },
      h('span', { class: 'sq' + (x.key === 'free' ? ' free' : ''), style: x.key === 'free' ? '' : 'background:' + WB_CTX_COLORS[x.key] }),
      h('span', { class: 'cl' }, h('a', { class: 'cl', href: ins(x.key), 'aria-label': 'Open ' + x.label + ' in the context inspector, ' + wbTok(x.tokens) + ' tokens' }, x.label), can ? h('span', { class: 'cx-n' }, ' ' + (x.key === 'mcp_tools' ? d.lists.mcp_tools.reduce((a, g) => a + (g.loaded === undefined ? g.count : g.loaded), 0) : d.lists[x.key].length)) : null, peek),
      h('span', { class: 'ct num' }, wbTok(x.tokens)), h('span', { class: 'cp num' }, wbPctTxt(x.pct)));
  });
  const out = [head, bar, h('div', { class: 'cx-legend' }, ...legend)];
  if (d.deferred && d.deferred.mcp_count) out.push(h('div', { class: 'cx-row def', title: 'These MCP tools are listed to the model by name only (the names are inside the ToolSearch entry under System tools). The figure is what their definitions would add if all were loaded; each one is sent only when the model fetches it with ToolSearch.' }, h('span', { class: 'sq dim' }), h('span', { class: 'cl' }, 'MCP tools (deferred) ', h('span', { class: 'cx-n' }, d.deferred.mcp_count)), h('span', { class: 'ct num' }, wbTok(d.deferred.mcp_tools) + ' if loaded'), h('span', { class: 'cp num' }, '—')));
  out.push(h('div', { class: 'cx-more' }, h('a', { href: ins('permissions'), title: 'The mode, every allow, ask and deny rule, and the folders Axon may touch' }, 'Permissions'), h('a', { href: ins('hooks'), title: 'Commands that run on events such as before a tool call' }, 'Hooks'), h('a', { href: ins('overview') }, 'Everything')));
  for (const key of ['messages', 'mcp_tools', 'skills', 'memory_files', 'custom_agents']) {
    if (!WB_EXP.has(key) || !(d.lists[key] || []).length) continue;
    out.push(h('div', { class: 'cx-list' }, ...(key === 'messages' ? wbMsgItems(C, d.lists.messages) : key === 'mcp_tools' ? d.lists.mcp_tools.map(g => h('div', { class: 'cx-item', title: g.count + ' tools from ' + g.name }, h('span', { class: 'ci-n' }, g.name), h('span', { class: 'muted' }, g.count + ' tools' + (g.deferred ? ', ' + g.deferred + ' deferred' : '')), h('span', { class: 'num ci-t' }, '~' + wbTok(g.tokens))))
      : d.lists[key].map(i => h('div', { class: 'cx-item', title: i.name }, h('span', { class: 'ci-n' }, i.name), i.scope ? h('span', { class: 'muted' }, i.scope) : null, h('span', { class: 'num ci-t' }, '~' + wbTok(i.tokens)))))));
  }
  return sec('Context', out, h('a', { class: 'plink', href: ins('overview'), title: 'See every message, tool, memory file, rule and hook the model receives' }, 'open inspector'));
}
function wbMsgItems(C, items) {
  const post = async (name, id) => { try { await api('/api/insights/' + name, { session: C.sid, id: name === 'ctxmap_drop' ? id : undefined, target: id }); WB_BUSY.ctx.t = 0; wbRail(C); } catch (e) { toast(e.message); } };
  return [h('div', { class: 'cx-sub' }, 'Largest messages and tool results'), ...items.map(i => h('div', { class: 'cx-item', title: i.why }, h('span', { class: 'ci-n' }, i.label), h('span', { class: 'num ci-t' }, '~' + wbTok(i.tokens)),
    i.dropped ? h('span', { class: 'muted' }, 'dropped') : i.pinned ? h('button', { class: 'mini', type: 'button', onclick: () => post('unpin', i.id) }, 'Unpin') : null,
    i.droppable && i.tokens > 150 ? h('button', { class: 'mini', type: 'button', title: 'Replace with a short stub. The full text is saved to disk.', onclick: () => post('ctxmap_drop', i.id) }, 'Drop') : null,
    i.droppable ? h('button', { class: 'mini', type: 'button', title: 'Keep this in full, always', onclick: () => post('pin', i.id) }, 'Pin') : null))];
}
function wbUsageSection(C, sec) {
  const st = C.st || {}; const steps = C.steps || []; const lim = WB.lim || {};
  const tin = steps.reduce((a, s) => a + (s.tin || 0), 0), tout = steps.reduce((a, s) => a + (s.tout || 0), 0), cread = steps.reduce((a, s) => a + (s.cread || 0), 0);
  const cost = steps.reduce((a, s) => a + (s.cost || 0), 0), time = steps.reduce((a, s) => a + (s.dur || 0), 0);
  const kv = (k, v, t) => h('div', { class: 'kvr', title: t || '' }, h('span', { class: 'muted' }, k), h('span', { class: 'num' }, v));
  const out = [kv('This turn', steps.length ? usd(cost) + '  ·  ' + dur(time) + ' model time' : (st.busy ? 'starting' : (st.last && st.last.cost != null ? usd(st.last.cost) + ' (last)' : 'idle'))), kv('Session', usd(st.cost || 0))];
  if (steps.length) { out.push(kv('Tokens', 'in ' + wbTok(tin) + '  out ' + wbTok(tout) + '  cached ' + wbTok(cread), 'Input, output and cache-read tokens of this turn')); out.push(kv('Cache hit', tin ? Math.round(100 * cread / tin) + '%' : '—', 'Share of input served from the prompt cache')); }
  if (steps.length > 1) { const mx = Math.max(...steps.map(s => s.cost || 0), 0.0001); out.push(h('div', { class: 'steps', 'aria-label': 'Cost per model call' }, ...steps.slice(-28).map(s => h('i', { style: 'height:' + Math.max(8, 100 * (s.cost || 0) / mx) + '%' + (s.miss ? ';background:var(--warn)' : ''), title: '#' + s.n + '  ' + usd(s.cost || 0) + '  ' + dur(s.dur || 0) + (s.miss && (state.trace === 'detailed' || state.trace === 'debug') ? '  cache miss: ' + s.miss : '') })))); }
  out.push(...cfSpendRows(lim.spend, kv));
  for (const l of (lim.limits || [])) { const p = Math.round(100 * l.used); out.push(h('div', { class: 'lim', title: l.remaining != null ? l.remaining.toLocaleString() + ' of ' + (l.limit || 0).toLocaleString() + ' left' : '' }, h('div', { class: 'kvr' }, h('span', { class: 'muted' }, l.label), h('span', { class: 'num' }, p + '%')), h('div', { class: 'bar thin ' + (p > 90 ? 'bad' : p > 75 ? 'warn' : '') }, h('i', { style: 'width:' + Math.min(100, p) + '%' })), l.reset ? h('div', { class: 'muted lr' }, l.reset) : null)); }
  const b = lim.budget; if (b && b.session_usd) { const p = Math.min(100, Math.round(100 * (st.cost || 0) / b.session_usd)); out.push(h('div', { class: 'lim' }, h('div', { class: 'kvr' }, h('span', { class: 'muted' }, 'Session budget'), h('span', { class: 'num' }, usd(st.cost || 0) + ' of ' + usd(b.session_usd))), h('div', { class: 'bar thin ' + (p > 90 ? 'bad' : p > 75 ? 'warn' : '') }, h('i', { style: 'width:' + p + '%' })))); }
  return sec('Usage', out, h('a', { class: 'plink', href: '#/usage' }, 'details'));
}
// What a Reconnect click ended in, in words: the button alone looked the same after a failure as before the click.
function wbReconnectWord(name, r) {
  if (r.status === 'connected') return name + ' connected' + (r.tools != null ? ', ' + axPlural(r.tools, 'tool') : '');
  if (r.status === 'failed') return name + ' did not connect: ' + (r.error || 'no reason given').slice(0, 160);
  if (r.status === 'needs-auth') return name + ' needs you to sign in';
  return 'Reconnecting ' + name;
}
// Several connectors of one provider can share one sign-in: a button for that, null when there is nothing to share.
function wbSignInAll(servers, cls) {
  const out = servers.filter(s => s.needs_auth && s.sign_in_group), first = out.find(s => out.some(o => o !== s && o.sign_in_group === s.sign_in_group));
  return first ? h('button', { class: cls, type: 'button', onclick: () => wbSignIn(first.name, true) }, 'Sign in to all ' + out.filter(o => o.sign_in_group === first.sign_in_group).length + ' at once') : null;
}
async function wbSignIn(name, together) {
  if (!['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) { toast('Sign in on the computer that runs Axon: the provider answers there.'); return; }
  const tab = window.open('', '_blank');       // opened by the click itself: a browser blocks it once the address is known
  if (!tab) { toast('Your browser blocked the new tab. Allow pop-ups for this page and try again.'); return; }
  try {
    const r = await api('/api/workbench/connector', { name, action: 'login', together: !!together });
    if (!r.url) throw new Error(r.error || 'There is no sign-in page.');
    tab.opener = null; tab.location = r.url;
    toast('Sign in in the new tab');
  } catch (er) { tab.close(); toast(er.message); return; }
  for (let i = 0; i < 300; i++) {              // until the list says it worked, or why not
    await new Promise(r => setTimeout(r, 2000));
    const d = await api('/api/workbench/connectors').catch(() => null); const s = d && d.servers.find(x => x.name === name);
    if (!d || (s && s.needs_auth && !s.sign_in_problem)) continue;
    WB.conn = d; renderRightSoon(); if (s) toast(s.sign_in_problem || 'Signed in'); return;
  }
}
function wbConnectorsSection(C, sec) {
  const d = WB.conn; if (!d || !d.servers.length) return d ? sec('Connectors', h('div', { class: 'rnote' }, 'No MCP servers are set up. ', h('a', { href: '#/extensions' }, 'Add one'))) : null;
  const all = d.servers.slice().sort((a, b) => (b.needs_reconnect - a.needs_reconnect) || a.name.localeCompare(b.name));
  const showAll = WB_EXP.has('conn:all'); const list = showAll ? all : all.slice(0, 3);
  const tools = (name, sv) => { if (sv && sv.tool_names && sv.tool_names.length) return sv.tool_names.map(n => ({ name: n })); const g = ((WB.ctx && WB.ctx.lists.mcp_tools) || []).find(x => x.name.toLowerCase() === name.replace(/[^A-Za-z0-9_]/g, '_').toLowerCase()); return g ? g.tools : []; };
  const rows = list.map(s => {
    const open = WB_EXP.has('conn:' + s.name); const needsAuth = s.status === 'needs-auth';
    const act = s.needs_approval ? h('a', { class: 'cn-act warn', href: '#/extensions', title: 'This project server waits for your approval before it starts. Approve it on the Extensions page.', onclick: (e) => e.stopPropagation() }, 'Needs approval')
      : needsAuth ? h('button', { class: 'cn-act warn', type: 'button', onclick: (e) => { e.stopPropagation(); wbSignIn(s.name); } }, 'Sign in')
      : s.status === 'disabled' ? h('span', { class: 'rr muted' }, 'Off') : s.needs_reconnect ? h('button', { class: 'cn-act warn', type: 'button', onclick: async (e) => { e.stopPropagation(); try { toast(wbReconnectWord(s.name, await api('/api/workbench/connector', { name: s.name, action: 'reconnect' }))); WB_BUSY.conn.t = 0; renderRightSoon(); } catch (er) { toast(er.message); } } }, 'Reconnect')
        : h('span', { class: 'rr muted' }, s.status === 'connecting' || s.status === 'reconnecting' ? 'connecting' : s.status === 'not connected' ? 'starts with the chat' : (s.tools != null ? axPlural(s.tools, 'tool') : 'on'));
    const r = h('div', { class: 'cn' + (open ? ' open' : '') }, h('div', { class: 'cn-row', role: 'button', tabindex: '0', 'aria-expanded': String(open), title: s.error || s.status, onclick: () => { open ? WB_EXP.delete('conn:' + s.name) : WB_EXP.add('conn:' + s.name); wbRail(C); }, onkeydown: (e) => { if (e.key === 'Enter') e.currentTarget.click(); } },
      h('span', { class: 'badge-i' }, (s.name[0] || '?').toUpperCase()), h('span', { class: 'rl' }, s.name), act));
    if (open) {
      const q = h('input', { type: 'search', class: 'cn-q', placeholder: 'Search tools', 'aria-label': 'Search tools of ' + s.name }); const tl = h('div', { class: 'cn-tools' }); const ts = tools(s.name, s);
      const fill = () => { const v = q.value.toLowerCase(); const m = ts.filter(t => t.name.toLowerCase().includes(v)); tl.replaceChildren(...(m.slice(0, 60).map(t => h('div', { class: 'cn-tool' }, t.name, t.deferred ? h('span', { class: 'muted' }, ' deferred') : null)).concat(m.length > 60 ? [h('div', { class: 'muted' }, '+' + (m.length - 60) + ' more, refine the search')] : [])), ...(ts.length ? [] : [h('div', { class: 'muted' }, s.tools ? s.tools + ' tools. Names appear once the context is read.' : 'No tools loaded.')])); };
      q.addEventListener('input', fill); fill();
      const meta = [s.transport, s.scope + ' scope', s.managed ? 'managed by your organization' : '', s.timeout ? s.timeout + 's timeout' : ''].filter(Boolean).join(' · ');
      r.append(h('div', { class: 'cn-body' }, h('div', { class: 'muted cn-meta' }, meta), s.target ? h('code', { class: 'cn-target' }, s.target) : null, s.error ? h('div', { class: 'bad cn-err' }, s.error) : null, ts.length > 8 ? q : null, tl, h('div', { class: 'formrow' },
        h('button', { class: 'mini', type: 'button', onclick: async () => { try { await api('/api/workbench/connector', { name: s.name, action: s.status === 'disabled' ? 'enable' : 'disable' }); WB_BUSY.conn.t = 0; WB_BUSY.ctx.t = 0; renderRightSoon(); } catch (er) { toast(er.message); } } }, s.status === 'disabled' ? 'Enable' : 'Disable'),
        s.status !== 'disabled' ? h('button', { class: 'mini', type: 'button', onclick: async () => { try { toast(wbReconnectWord(s.name, await api('/api/workbench/connector', { name: s.name, action: 'reconnect' }))); WB_BUSY.conn.t = 0; renderRightSoon(); } catch (er) { toast(er.message); } } }, 'Reconnect') : null)));
    }
    return r;
  });
  const waits = all.filter(s => s.needs_auth).length;
  const right = waits && waits === d.reconnect ? h('span', { class: 'rh-note warn' }, waits + ' to sign in') : d.approval && !d.reconnect ? h('span', { class: 'rh-note warn' }, d.approval + ' to approve') : d.reconnect ? h('span', { class: 'rh-note warn' }, d.reconnect + ' to reconnect') : h('span', { class: 'rh-note' }, d.connected + ' connected');
  return sec('Connectors', [...rows, wbSignInAll(all, 'cn-more'), all.length > 3 ? h('button', { class: 'cn-more', type: 'button', onclick: () => { showAll ? WB_EXP.delete('conn:all') : WB_EXP.add('conn:all'); wbRail(C); } }, showAll ? 'Show less' : 'Show more (' + (all.length - 3) + ')') : null], right);
}
function wbChangesSection(C, sec) {
  const d = WB_CHG; const touched = C.touched || {}; const gitFiles = (d && d.files) || []; const inGit = new Set(gitFiles.map(f => f.path));
  const extra = Object.entries(touched).filter(([p]) => !inGit.has(p));
  const added = d ? d.added : 0, removed = d ? d.removed : 0; const n = gitFiles.length + extra.length;
  const out = [];
  if (!d || !d.repo) {
    if (!n) return sec('Changes', h('div', { class: 'rnote' }, d && !d.repo ? 'This folder is not a git repository. Files Axon edits in this chat are listed here.' : 'No changes yet.'));
    out.push(...extra.slice(0, 8).map(([p, c]) => h('a', { class: 'rrow', href: '#/files/' + encodeURIComponent(p), title: 'Changed by Axon in this chat' }, h('span', { class: 'g gbadge' }, c === 'U' ? '?' : c === 'A' ? '+' : c), h('span', { class: 'rl' }, p))));
    return sec('Changes', out);
  }
  out.push(h('div', { class: 'rrow chrow' }, h('button', { class: 'rrow in', type: 'button', title: 'Open the changes panel', onclick: () => wbOpen('changes') }, wbIco('changes'),
    n ? h('span', { class: 'rl' }, h('span', { class: 'cadd' }, '+' + added.toLocaleString()), ' ', h('span', { class: 'cdel' }, '−' + removed.toLocaleString()), h('span', { class: 'muted' }, '  ·  ' + n + ' file' + (n > 1 ? 's' : ''))) : h('span', { class: 'rl muted' }, 'Working tree is clean')),
    d.gh ? h('button', { class: 'btn pr-btn', type: 'button', title: 'Open a pull request for this branch with the GitHub CLI. You confirm before anything is pushed.', onclick: () => wbCreatePr(C) }, 'Create PR') : null));
  if (extra.length) out.push(h('div', { class: 'rnote' }, extra.length + ' file' + (extra.length > 1 ? 's' : '') + ' changed by Axon outside git.'));
  return sec('Changes', out, h('a', { class: 'plink', href: '#/insights/review' }, 'review hunks'));
}
async function wbCreatePr(C) {
  let p; try { p = await api('/api/workbench/pr'); } catch (e) { toast(e.message); return; }
  if (!p.repo) { toast('This folder is not a git repository.'); return; }
  if (!p.gh) { toast('The GitHub CLI (gh) is not installed.'); return; }
  if (p.base && p.branch === p.base) { toast('You are on ' + p.base + ', the branch a pull request would go into. Switch to another branch first.'); return; }
  const title = h('input', { type: 'text', class: 'search', placeholder: 'Leave empty to use the commit messages', maxlength: 200, 'aria-label': 'Pull request title' });
  const push = h('input', { type: 'checkbox', id: 'pr-push' });
  const lines = [h('p', { class: 'muted' }, 'Branch ', h('b', null, p.branch), p.base ? ' into ' : '', p.base ? h('b', null, p.base) : null, '. ', p.dirty ? p.dirty + ' uncommitted change' + (p.dirty > 1 ? 's are' : ' is') + ' not part of it: commit them first.' : ''), title];
  if (p.needs_push) lines.push(h('label', { class: 'pushrow' }, push, h('span', null, p.upstream ? 'Push ' + p.ahead + ' unpushed commit' + (p.ahead > 1 ? 's' : '') + ' to ' + p.upstream : 'Push ' + p.branch + ' to origin (it has no upstream yet)')));
  const ok = await wbConfirm('Create a pull request?', lines, 'Create pull request', false); if (!ok) return;
  if (p.needs_push && !push.checked) { toast('Nothing was pushed or created: the branch has to be pushed first, and you did not confirm that.'); return; }
  try { const r = await api('/api/workbench/pr', { confirm: true, push: push.checked, title: title.value }); toast('Pull request created'); if (r.url) window.open(r.url, '_blank', 'noopener,noreferrer'); } catch (e) { toast(e.message); }
}
// ---------- composer footer: model, effort, mode, context ring ----------
function wbFooter(C) {
  const mk = (cls, label) => h('button', { class: 'fw ' + cls, type: 'button', 'aria-haspopup': 'menu', title: label }, '');
  const model = mk('fw-model', 'Model'), effort = mk('fw-effort', 'How much the model thinks before it answers'), mode = mk('fw-mode', 'What Axon may do without asking');
  const ring = h('span', { class: 'ring', role: 'img' });
  const root = h('div', { class: 'cfoot' }, model, effort, mode, typeof helpTip === 'function' ? helpTip('mode') : null, h('span', { style: 'flex:1' }), ring);
  C.foot = { root, model, effort, mode, ring };
  model.addEventListener('click', async () => {
    if (!phoneMay('control')) { toast(PHONE_ONLY_HERE); return; }
    const wait = wbMenu(model, [{ head: 'Loading…' }], { up: true });      // the list comes from the providers and can take seconds
    let d; try { d = await api('/api/models?session=' + encodeURIComponent(C.sid)); } catch (e) { wait.close(); toast(e.message); return; }
    if (!wait.el.isConnected) return;                                       // closed (Esc, a click elsewhere) while it loaded
    wait.close();
    const cur = (C.st && C.st.model) || d.current || '';
    const groups = d.groups && d.groups.length ? d.groups : [{ id: 'all', name: 'Model', active: true, models: d.models }];
    // Another provider's model needs its provider switched too; the provider in use only needs /model.
    const pick = (g, m) => async () => {
      try {
        if (g.active) await runCmd(C, '/model ' + m);
        else { const r = await api('/api/provider/apply', { preset: g.id, model: m }); if (!r.ready) toast(r.message); }
        toast('Model: ' + m + (g.active ? '' : ' (' + g.name + ')'));
      } catch (e) { toast(e.message); }
    };
    const tabs = h('div', { class: 'mtabs', role: 'tablist' });
    const menu = wbMenu(model, [{ node: groups.length > 1 ? tabs : h('div', { class: 'mh' }, groups[0].name) },
      ...groups.flatMap((g, i) => g.models.map(m => ({ label: m, hint: (g.prices || {})[m] || '', on: g.active && m === cur, cls: 'mm mm' + i, run: pick(g, m) })))], { cls: 'models' });
    const show = (i) => {
      menu.el.querySelectorAll('.mm').forEach(b => { b.hidden = !b.classList.contains('mm' + i); });
      [...tabs.children].forEach((t, j) => t.setAttribute('aria-selected', String(i === j)));
    };
    tabs.append(...groups.map((g, i) => h('button', { type: 'button', role: 'tab', onclick: () => show(i) }, g.name)));
    show(0);
  });
  effort.addEventListener('click', () => { const cur = (C.st && C.st.effort) || ''; wbMenu(effort, [{ head: 'Effort' }, ...[['reflex', 'Low'], ['balanced', 'Medium'], ['synapse', 'High'], ['quantum', 'Highest']].map(([v, l]) => ({ label: l, on: effortWord(cur).startsWith(l), run: async () => { try { await runCmd(C, '/effort ' + v); toast('Effort: ' + l); } catch (e) { toast(e.message); } } }))], { up: true }); });
  mode.addEventListener('click', () => { if (onPhone()) { toast('The permission mode is changed on the computer, not from a phone.'); return; } const cur = (C.st && C.st.mode) || 'default';
    wbMenu(mode, [{ head: 'Permission mode' }, ...WB_MODES.map(([v, w, d]) => ({ label: w, hint: d, on: v === cur, cls: 'mode-' + v, run: async () => { try { if (!(await confirmBypass(C, v))) return; await runCmd(C, '/mode ' + v); toast('Mode: ' + w); } catch (e) { toast(e.message); } } }))], { up: true }); });
  return root;
}
// Choosing "Runs without asking" takes one confirmation per chat; every other mode switches at once.
const BYPASS_OK = new Set();
function confirmBypass(C, mode) {
  const key = (C && C.sid) || 'new-chat';
  if (mode !== 'bypass' || BYPASS_OK.has(key) || ((C && C.st && C.st.mode) || 'default') === 'bypass') return Promise.resolve(true);
  return new Promise((resolve) => {
    const scrim = h('div', { class: 'scrim', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Run without asking' });
    const done = (yes) => { scrim.remove(); if (yes) BYPASS_OK.add(key); resolve(yes); };
    const no = h('button', { class: 'btn primary', type: 'button', onclick: () => done(false) }, 'Keep asking first');
    const yes = h('button', { class: 'btn', type: 'button', onclick: () => done(true) }, 'Run without asking in this chat');
    scrim.addEventListener('click', (e) => { if (e.target === scrim) done(false); });
    scrim.addEventListener('keydown', (e) => { if (e.key === 'Escape') done(false); });
    scrim.append(h('div', { class: 'modal' }, h('h3', null, 'Run without asking?'),
      h('p', { style: 'color:var(--bad)' }, 'Axon will edit files and run commands in this chat without asking you first. Rules that deny a command still apply.'),
      h('div', { class: 'acts' }, no, yes)));
    document.body.append(scrim); no.focus();
  });
}
const WB_MODES = [['default', 'Asks first', 'Ask before edits and commands'], ['acceptEdits', 'Edits allowed', 'Allow file edits, ask for commands'], ['plan', 'Plan only', 'Read-only, writes a plan'], ['auto', 'Auto', 'A classifier model decides each call no rule decided'], ['bypass', 'Runs without asking', 'No approval prompts']];
function wbFooterDraw(C) {
  const f = C.foot; if (!f) return; const st = C.st || {};
  const info = state.info || {}; const us = UI.status || {}; f.model.textContent = st.model || us.model || info.model || 'model'; f.effort.textContent = effortWord(st.effort || us.effort || info.effort); const m = WB_MODES.find(x => x[0] === (st.mode || 'default')) || (st.mode === 'dontAsk' ? ['dontAsk', 'Never asks', 'Denies anything that would ask. Set in settings.json or with --permission-mode.'] : [st.mode, st.mode, '']);   // a mode the menu does not offer is still named truthfully
  f.mode.textContent = m[1]; f.mode.className = 'fw fw-mode mode-' + m[0]; f.mode.title = m[2];
  const c = st.context || {}; const p = Math.min(100, Math.round(c.pct || 0));
  f.ring.title = c.window ? 'Context: ' + p + '% used, ' + (c.used || 0).toLocaleString() + ' of ' + c.window.toLocaleString() + ' tokens' : 'Context window';
  f.ring.setAttribute('aria-label', f.ring.title);
  f.ring.textContent = c.window ? p + '%' : ''; f.ring.hidden = !c.window; f.ring.className = 'ring' + (p > 90 ? ' bad' : p > 75 ? ' warn' : '');   // context in use, plainly: a tiny arc read as a stray spinner
}
// ---------- the + menu and dictation ----------
function wbPlus(C, ta) {
  const file = h('input', { type: 'file', multiple: true, hidden: true, 'aria-label': 'Attach files' }); const img = h('input', { type: 'file', multiple: true, accept: 'image/*', hidden: true, 'aria-label': 'Attach images' });
  const onPick = (inp) => () => { const fs = [...inp.files]; inp.value = ''; if (C.upload) fs.forEach(f => C.upload(f)); };
  file.addEventListener('change', onPick(file)); img.addEventListener('change', onPick(img));
  const btn = h('button', { class: 'cplus', type: 'button', title: 'Attach', 'aria-label': 'Attach', 'aria-haspopup': 'menu', onclick: (e) => wbMenu(e.currentTarget, [{ label: 'Attach a file', run: () => file.click() }, { label: 'Attach an image', run: () => img.click() }, { label: 'Add a project file (@)', run: () => { ta.value += (ta.value && !/\s$/.test(ta.value) ? ' ' : '') + '@'; ta.focus(); ta.dispatchEvent(new Event('input')); } }, { label: 'Saved prompts (#)', run: () => axPromptLibrary(C, ta) }], { up: true }) }, wbIco('plus'));
  return h('span', { class: 'cplus-wrap' }, btn, file, img);
}
function wbMic(C, ta) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition; if (!SR) return null;
  let rec = null, on = false;
  const b = h('button', { class: 'cmic', type: 'button', title: 'Dictate. Speech is sent to your browser’s speech service (in Chrome, to Google) to be turned into text; Axon never receives audio.', 'aria-label': 'Dictate', 'aria-pressed': 'false' }, wbIco('mic'));
  const stop = () => { on = false; b.setAttribute('aria-pressed', 'false'); try { rec && rec.stop(); } catch (e) { /* idle */ } };
  b.addEventListener('click', () => {
    if (on) { stop(); return; }
    if (!lsGet('axon-speech-note')) { lsSet('axon-speech-note', '1'); toast('Dictation uses your browser’s speech service, so your speech leaves this computer. Click the microphone again to stop.'); }
    rec = new SR(); rec.interimResults = true; rec.continuous = true; rec.lang = navigator.language || 'en-US'; const base = ta.value + (ta.value && !/\s$/.test(ta.value) ? ' ' : '');
    rec.onresult = (e) => { let t = ''; for (const r of e.results) t += r[0].transcript; ta.value = base + t; ta.dispatchEvent(new Event('input')); };
    rec.onerror = (e) => { toast(e.error === 'not-allowed' ? 'The browser did not allow the microphone.' : 'Dictation stopped: ' + e.error); stop(); }; rec.onend = () => stop();
    try { rec.start(); on = true; b.setAttribute('aria-pressed', 'true'); } catch (e) { toast(e.message); }
  });
  return b;
}
