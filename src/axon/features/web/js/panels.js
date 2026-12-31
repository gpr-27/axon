// ---------- Agents and Context beside the chat (web-design/DESIGN.md) ----------
//   #/chat/<id>/agents[/<n>]   #/chat/<id>/context
// A panel draws again while it is open, but only when something changed and never under a control that has focus.
function pnMount(P, key, every, read, draw) {
  let seen = '', busy = false, again = false;
  P.body.classList.add('ax-pn');
  const show = async (force) => {
    if (busy) { again = true; return; }
    const sid = axChatId(), at = sid + '/' + (key === 'agents' ? AX.sub : '');
    if (!sid) { seen = ''; P.body.replaceChildren(h('p', { class: 'ax-note' }, 'Open a chat, then this panel has something to show.')); return; }
    const here = () => seen.startsWith('["' + at + '"');   // what is on screen is already this chat's
    busy = true;
    if (!here()) P.body.replaceChildren(h('p', { class: 'ax-note', 'aria-busy': 'true' }, 'Loading…'));      // reading can take seconds
    let d, err = ''; try { d = await read(sid); } catch (e) { err = e.message; }
    busy = false;
    if (again) { again = false; return show(force); }
    const now = JSON.stringify([at, err, d]); if (now === seen && !force) return;
    if (!force && here() && P.body.contains(document.activeElement) && document.activeElement.matches('button,a,summary')) return;
    if (err && here()) return;                                 // offline: the panel stays as it was
    seen = now;
    const open = [...P.body.querySelectorAll('details[open]')].map(x => x.dataset.k), y = P.body.scrollTop;
    P.body.replaceChildren(...(err ? [errorBox(err)] : [].concat(draw(sid, d, () => show(true))).filter(Boolean)));
    P.body.querySelectorAll('details').forEach(x => { if (open.includes(x.dataset.k)) x.open = true; });
    P.body.scrollTop = y;
  };
  P.onShow = () => show();
  const t = setInterval(() => { if (WB.nodes[key]?.P !== P) { clearInterval(t); return; } if (wbIsOpen(key) && !document.hidden) show(); }, every);
  return show();
}

// ---- agents: seen, stopped and asked about, never written to ----
const PN_LIVE = (r) => r.live || r.queued;
const pnWord = (r) => r.live ? 'Working' : r.queued ? 'Waiting to start' : saOutcome(r);
const pnFacts = (r) => [axPlural(r.tool_calls || 0, 'tool call'), r.tokens ? tok(r.tokens) + ' tokens' : '', COST_ON && r.cost ? usd(r.cost) : ''].filter(Boolean).join(', ');
const pnLink = (sid, n) => '#/chat/' + encodeURIComponent(sid) + '/agents' + (n ? '/' + n : '');
function pnMention(sid, r) {
  if (innerWidth <= 759) location.hash = '#/chat/' + encodeURIComponent(sid);
  setTimeout(() => { const ta = UI.chat && UI.chat.ta; if (!ta) return; ta.value += (ta.value && !/\s$/.test(ta.value) ? ' ' : '') + 'About subagent ' + r.index + ' (' + (r.title || 'Subagent') + '): '; ta.dispatchEvent(new Event('input')); ta.focus(); }, 30);
}
function pnCard(sid, r, link, again) {
  const report = r.report_path ? h('button', { class: 'ax-link', type: 'button', onclick: async () => {
    try { const d = await api('/api/subagent/detail?session=' + encodeURIComponent(sid) + '&n=' + r.index);
      mgModal('Report from subagent ' + r.index, h('div', null, h('p', { class: 'muted' }, h('code', null, r.report_path)), h('div', { class: 'ci-md', html: mdLite(d.report || d.result || 'No report was recorded.') })), [{ label: 'Close', fn: (close) => close() }]);
    } catch (e) { toast(e.message); } } }, 'Report') : null;
  const stop = PN_LIVE(r) && !r.held_elsewhere && phoneMay('chat') ? h('button', { class: 'btn danger', type: 'button', 'aria-label': 'Stop subagent ' + r.index, onclick: async () => {
    if (!(await mgConfirm('Stop subagent ' + r.index + '?', 'What it already did is kept. Axon and the other agents go on.', 'Stop', true))) return;
    try { await api('/api/subagent/stop', { session: sid, task: r.task }); toast('Stopping ' + (r.title || 'the subagent')); again(); } catch (e) { toast(e.message); } } }, 'Stop') : null;
  const name = '#' + r.index + ' ' + (r.title || 'Subagent');
  return [h('div', { class: 'ax-ag-top' }, h('h3', null, link ? h('a', { href: pnLink(sid, r.index) }, name) : name), h('span', { class: 'st ' + (r.live ? 'run' : /fail|error/.test(saOutcome(r)) ? 'bad' : '') }, pnWord(r)), h('span', { class: 't' }, r.elapsed ? dur(r.elapsed) : '')),
    h('p', { class: 'muted' }, (r.live && r.activity) || String(r.prompt || '').split('\n').find(x => x.trim()) || ''),
    h('div', { class: 'ax-ag-foot' }, h('span', { class: 'muted' }, pnFacts(r)), report, r.held_elsewhere ? h('span', { class: 'muted' }, 'runs in another window: stop it there') : null),
    h('div', { class: 'ax-ag-foot' }, h('button', { class: 'btn', type: 'button', onclick: () => pnMention(sid, r) }, 'Ask Axon about it'), stop)];
}
function pnAgents(sid, d, again) {
  const rows = d.roster.subagents;
  if (d.one) {
    const r = d.one.subagent, steps = d.one.steps || [], text = d.one.report || d.one.result || '';
    return [h('a', { class: 'ax-link', href: pnLink(sid) }, 'All agents'), h('section', { class: 'ax-ag', 'aria-label': r.title || 'Subagent' }, ...pnCard(sid, r, false, again)),
      h('details', { 'data-k': 'task' }, h('summary', null, 'Task given'), h('pre', { class: 'out' }, d.one.prompt || 'not recorded')),
      steps.length ? h('ol', { class: 'ax-trail' }, ...steps.map(s => h('li', { class: s.is_error ? 'bad' : '' }, h('b', null, s.kind === 'llm' ? 'Model' : (s.name || 'tool')), h('span', null, s.summary || ''), h('small', null, s.duration_s ? dur(s.duration_s) : ''))))
        : h('p', { class: 'ax-note' }, d.one.step_note || 'No steps were recorded.'),
      text ? h('details', { 'data-k': 'report', open: !r.live }, h('summary', null, 'Report'), h('div', { class: 'ci-md', html: mdLite(text) })) : null];
  }
  if (!rows.length) return h('p', { class: 'ax-note' }, 'No agents in this chat. Axon starts them when parts of a task can be done side by side; you can also ask for it.');
  const tl = h('div', { class: 'fo-tl', 'aria-hidden': 'true' });
  if (rows.length > 1) saTimeline(tl, rows.map(r => ({ n: r.index, state: r.live ? 'run' : r.queued ? 'wait' : /fail|error/.test(saOutcome(r)) ? 'bad' : 'ok', t0: r.queued ? null : r.started_at, t1: r.live ? null : (r.ended_at != null ? r.ended_at : r.started_at != null ? r.started_at + (r.elapsed || 0) : null) })), Date.now() / 1000);
  return [rows.length > 1 ? tl : null, ...rows.map(r => h('section', { class: 'ax-ag', 'aria-label': r.title || 'Subagent' }, ...pnCard(sid, r, true, again))), ...(d.roster.notes || []).map(n => notice(n, 'warn'))];
}
async function pnReadAgents(sid) {
  const roster = await saRoster(sid, true);
  const one = AX.sub ? await api('/api/subagent/detail?session=' + encodeURIComponent(sid) + '&n=' + encodeURIComponent(AX.sub)) : null;
  return { roster, one };
}

// ---- context: how full it is and what fills it ----
function pnContext(sid, d, again) {
  const pct = Math.round(d.pct || 0), bar = h('i', { style: 'width:' + Math.min(100, pct) + '%' });
  const short = phoneMay('chat') ? h('button', { class: 'btn', type: 'button', title: 'The same as /compact', onclick: async (e) => {
    e.currentTarget.disabled = true;
    try { const r = await api('/api/commands/run', { session: sid, line: '/compact' }); toast(r.message || (r.ok === false ? 'Not done' : 'Shortening the older steps')); } catch (er) { toast(er.message); }
    again(); } }, 'Shorten now') : null;
  return [h('div', { class: 'ax-pn-bar' }, h('h2', null, pct + '% of the context is in use'), short), h('div', { class: 'ax-meter', 'aria-hidden': 'true' }, bar),
    h('p', { class: 'muted' }, 'Everything the model is given with the next message. Older steps are shortened automatically when it fills up.' + (d.estimate ? ' The numbers are estimates.' : '')),
    h('table', { class: 'ax-table' }, h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Part'), h('th', { scope: 'col' }, 'Tokens'))),
      h('tbody', null, ...d.sections.filter(s => s.tokens).map(s => h('tr', null, h('td', null, s.label), h('td', null, Number(s.tokens).toLocaleString()))))),
    h('a', { class: 'ax-link', href: ciHash('overview', sid) }, 'Read the full text of each part')];
}
async function pnReadContext(sid) {
  const d = await api('/api/insights/ctxinspect', { session: sid, section: 'overview' });
  return { pct: d.pct, estimate: d.estimate, sections: (d.sections || []).map(s => ({ key: s.key, label: s.label, tokens: s.tokens })).filter(s => s.key !== 'overview') };
}
WB_DEF.agents = { title: 'Agents', kind: 'narrow', icon: 'list', mount: (P) => pnMount(P, 'agents', 2500, pnReadAgents, pnAgents) };
WB_DEF.context = { title: 'Context', kind: 'narrow', icon: 'list', mount: (P) => pnMount(P, 'context', 10000, pnReadContext, pnContext) };
