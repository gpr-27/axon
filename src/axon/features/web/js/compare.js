
// ---------- cost forecast under the message box ----------
function cfMoney(n) { return n >= 100 ? '$' + Math.round(n).toLocaleString() : n >= 0.01 ? '$' + n.toFixed(2) : '$' + n.toFixed(4); }
function cfForecastLine(C, ta) {
  const box = h('div', { class: 'cf-fc', hidden: true, role: 'note', 'aria-live': 'polite' });
  let timer = 0, seq = 0, last = '';
  const draw = (f) => {
    if (!f) { box.hidden = true; box.replaceChildren(); return; }
    const lo = cfMoney(f.low), hi = cfMoney(f.high);
    box.replaceChildren(h('b', null, 'Estimate ' + (lo === hi ? 'about ' + hi : lo + ' to ' + hi) + ' for this turn'),
      h('span', { title: 'An estimate from the size of this chat and the model price. The real cost can differ. Nothing is blocked.' }, f.basis + '. Only an estimate.'));
    box.hidden = false;
  };
  const ask = async () => {
    if (C.closed || !C.sid || document.hidden) return;
    const mine = ++seq; const key = C.sid + ':' + ta.value.length + ':' + ((C.st && C.st.model) || '') + ':' + ((C.st && C.st.cost) || 0);
    if (key === last && !box.hidden) return; last = key;
    try { const r = await api('/api/cost/forecast?session=' + encodeURIComponent(C.sid) + '&chars=' + ta.value.length); if (mine === seq) draw(r.forecast); } catch (e) { if (mine === seq) draw(null); }
  };
  const soon = (ms) => { clearTimeout(timer); timer = setTimeout(ask, ms); };
  ta.addEventListener('input', () => soon(700));
  const poll = setInterval(() => { if (!(C.st && C.st.busy)) soon(50); else draw(null); }, 5000);
  if (typeof onLeave === 'function') onLeave(() => { clearInterval(poll); clearTimeout(timer); });
  setTimeout(ask, 600);
  return box;
}

// ---------- Today, this week, this month in the Progress panel ----------
function cfSpendRows(spend, kv) {
  const p = spend && spend.project; if (!p) return [];
  const b = spend.budgets || {};
  const row = (k, label, scope) => { const lim = scope && b[scope]; return kv(label, usd(p[k].cost) + (lim ? ' of ' + usd(lim.limit) : ''), 'Spent in this project, from the usage log' + (lim ? ' (budget ' + usd(lim.limit) + ')' : '') + (k === 'week' ? '. The week starts on Monday.' : '')); };
  return [row('today', 'Today', 'day'), row('week', 'This week', ''), row('month', 'This month', 'month')];
}

// ---------- daily and monthly budget of the project (Usage page) ----------
function cfProjectBudgetSection() {
  const sec = h('section', { class: 'panel mg-budget' }, h('h2', null, 'Daily and monthly budget'), h('p', { class: 'muted' }, 'Loading...'));
  const draw = async () => {
    let d; try { d = await api('/api/cost/budget'); } catch (e) { sec.replaceChildren(h('h2', null, 'Daily and monthly budget'), errorBox(e.message)); return; }
    sec.replaceChildren(h('h2', null, 'Daily and monthly budget'),
      h('p', { class: 'muted' }, 'A budget for the whole project, counted from the usage log: every chat and every comparison in ' + d.project + '. New turns stop once it is used up, and you get a quiet notice at 50%, 80% and 100%.'));
    for (const [scope, title] of [['day', 'Daily budget'], ['month', 'Monthly budget']]) {
      const r = d[scope];
      const input = h('input', { type: 'text', inputmode: 'decimal', placeholder: 'e.g. 5', 'aria-label': title + ' in dollars', size: 8, value: r ? String(r.limit) : '' });
      const act = async (amount) => { try { await api('/api/cost/budget', { scope, amount }); mgNotice(amount === 'off' ? title + ' removed.' : title + ' set to ' + usd(Number(amount)) + '.'); draw(); } catch (e) { mgNotice(e.message, { error: true }); } };
      const frac = r ? Math.min(1, r.frac) : 0;
      const sp = d.spend.project[scope === 'day' ? 'today' : 'month'].cost;
      sec.append(h('div', { class: 'cf-brow mg-brow' },
        h('div', { class: 'mg-bt' }, h('b', null, title), h('span', { class: 'muted' }, scope === 'day' ? ' (today)' : ' (this month)')),
        h('div', { class: 'mg-bn' }, 'Spent ' + usd(sp) + ' · ' + (r ? 'limit ' + usd(r.limit) + ', ' + usd(r.remaining) + ' left' : 'no limit set'),
          r ? h('div', { class: 'gauge' + (frac >= 1 ? ' bad' : frac > 0.75 ? ' warn' : ''), style: 'margin-left:10px' }, h('i', { style: 'width:' + Math.round(frac * 100) + '%' })) : null),
        h('div', { class: 'mg-bc' }, h('span', null, '$'), input,
          h('button', { class: 'btn primary', type: 'button', onclick: () => { if (!input.value.trim()) { mgNotice('Type an amount in dollars.', { error: true }); return; } act(input.value.trim().replace(/^\$/, '')); } }, 'Set limit'),
          r ? h('button', { class: 'btn', type: 'button', onclick: () => act('off') }, 'Remove limit') : null)));
    }
  };
  draw();
  return sec;
}

// ---------- Compare models ----------
function cfCompareOpen(C) {
  if (!C || !C.sid) { toast('Open a chat first.'); return; }
  if (document.querySelector('.cf-dlg')) return;
  const NOTE = 'Read-only: each model can read files and search this project, but cannot change files, run commands or use the network. Nothing in your project changes.';
  let run = null, offs = [], poll = 0, closed = false;
  const scrim = h('div', { class: 'scrim', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Compare models' });
  const picks = h('div', { class: 'cf-pick' }, h('span', { class: 'muted', role: 'status' }, 'Loading the models...'));
  const prompt = h('textarea', { 'aria-label': 'Prompt for every model', placeholder: 'Ask something. Every model gets exactly this.', maxlength: 50000 });
  prompt.value = (C.ta && C.ta.value) || '';
  const ctx = h('input', { type: 'checkbox', id: 'cf-ctx', checked: true });
  const go = h('button', { class: 'btn primary', type: 'button', disabled: true }, 'Compare');
  const out = h('div', { class: 'cf-cols' }); const total = h('div', { class: 'cf-total', hidden: true });
  const choices = []; let all = [];
  const drawPicks = () => {
    picks.replaceChildren(...choices.map((c, i) => h('span', { class: 'cf-pick' },
      h('select', { 'aria-label': 'Model ' + (i + 1), onchange: (e) => { choices[i] = e.target.value; } }, ...all.map(m => h('option', { value: m.name, selected: m.name === c }, m.name + (m.priced ? '' : '  (no price known)')))),
      choices.length > 2 ? h('button', { class: 'btn', type: 'button', 'aria-label': 'Remove model ' + (i + 1), onclick: () => { choices.splice(i, 1); drawPicks(); } }, 'Remove') : null)),
      choices.length < 4 ? h('button', { class: 'btn', type: 'button', onclick: () => { choices.push((all.find(m => !choices.includes(m.name)) || all[0]).name); drawPicks(); } }, 'Add a model') : null);
  };
  const close = () => { closed = true; clearTimeout(poll); if (run) api('/api/compare/stop', { id: run }).catch(() => { }); scrim.remove(); document.removeEventListener('keydown', onkey, true); };
  const onkey = (e) => { if (e.key === 'Escape' && document.body.contains(scrim)) { e.stopPropagation(); close(); } };
  document.addEventListener('keydown', onkey, true);
  scrim.addEventListener('mousedown', (e) => { if (e.target === scrim) close(); });
  const cols = {};
  const colEl = (c) => {
    if (cols[c.idx]) return cols[c.idx];
    const el = { root: h('section', { class: 'cf-col', 'aria-label': c.model }), name: h('b', null, c.model), meta: h('div', { class: 'cf-meta' }), tools: h('div', { class: 'cf-tools', hidden: true }),
      err: h('div', { class: 'cf-err', hidden: true, role: 'alert' }), pre: h('pre', { class: 'cf-out', tabindex: '0', 'aria-live': 'off' }), foot: h('footer'), text: '' };
    el.root.append(h('header', null, el.name, el.meta), el.tools, el.err, el.pre, el.foot); cols[c.idx] = el; return el;
  };
  const stopBtn = (c) => h('button', { class: 'btn', type: 'button', onclick: async () => { try { await api('/api/compare/stop', { id: run, column: c.idx }); } catch (e) { toast(e.message); } } }, 'Stop');
  const contBtn = (c) => h('button', { class: 'btn primary', type: 'button', title: 'Open a new chat with the conversation so far, this prompt and this answer, using ' + c.model, onclick: async () => {
    try { toast('Opening a new chat…'); const st = await api('/api/compare/continue', { id: run, column: c.idx }); close(); location.hash = '#/chat/' + encodeURIComponent(st.session || st.key); }
    catch (e) { toast(e.message); } } }, 'Continue with this one');
  const paint = (s) => {
    const word = { queued: 'waiting', running: 'answering', done: 'done', error: 'failed', stopped: 'stopped' };
    for (const c of s.columns) {
      const el = colEl(c); if (!out.contains(el.root)) out.append(el.root);
      el.text += c.delta; offs[c.idx] = c.length;
      if (c.delta) { el.pre.textContent = el.text; if (c.running) el.pre.scrollTop = el.pre.scrollHeight; }
      if (!c.running && !el.text) el.pre.textContent = c.status === 'stopped' ? 'Stopped before an answer.' : (c.error ? '' : '(no answer)');
      el.meta.replaceChildren(h('span', null, word[c.status] || c.status), h('span', null, c.seconds.toFixed(1) + 's' + (c.first_token_s != null && c.first_token_s >= 0.1 ? ' (first words after ' + c.first_token_s.toFixed(1) + 's)' : '')),
        h('span', null, tok(c.input) + ' in, ' + tok(c.output) + ' out'), h('span', null, c.cost == null ? 'no price known' : usd(c.cost)));
      el.tools.hidden = !c.tools.length; if (c.tools.length) el.tools.textContent = 'Looked at: ' + c.tools.slice(-5).map(t => (t.name + ' ' + t.summary).trim()).join(', ');
      el.err.hidden = !c.error; el.err.textContent = c.error || '';
      el.foot.replaceChildren(...(c.running ? [stopBtn(c)] : (c.status !== 'error' && el.text.trim() ? [contBtn(c)] : [])));
    }
    total.hidden = false;
    total.textContent = (s.done ? 'Done. ' : 'Running. ') + 'Cost of this comparison ' + usd(s.total_cost) + ', counted in Usage as compare.' + (s.unpriced ? ' ' + (s.unpriced === 1 ? 'One model has no known price and is not counted.' : s.unpriced + ' models have no known price and are not counted.') : '');
  };
  const tick = async () => {
    if (closed || !run) return;
    try { const s = await api('/api/compare/state?id=' + run + '&offs=' + offs.join(',')); paint(s); go.disabled = !s.done; go.textContent = 'Compare'; if (!s.done) poll = setTimeout(tick, 350); }
    catch (e) { total.hidden = false; total.textContent = e.message; go.disabled = false; }
  };
  go.addEventListener('click', async () => {
    const text = prompt.value.trim(); if (!text) { toast('Type the prompt first.'); prompt.focus(); return; }
    if (new Set(choices).size < 2) { toast('Pick two different models.'); return; }
    go.disabled = true; out.replaceChildren(); for (const k of Object.keys(cols)) delete cols[k]; offs = [];
    try { const s = await api('/api/compare/start', { session: C.sid, prompt: text, models: choices, context: ctx.checked }); run = s.id; paint(s); poll = setTimeout(tick, 350); }
    catch (e) { go.disabled = false; toast(e.message); total.hidden = false; total.textContent = e.message; }
  });
  scrim.append(h('div', { class: 'modal cf-dlg' }, h('h3', null, 'Compare models'),
    h('div', { class: 'cf-ro' }, NOTE),
    h('div', { class: 'cf-setup' }, picks, prompt,
      h('label', { for: 'cf-ctx' }, ctx, ' Include this chat so far, as plain text, so every model answers in the same situation'),
      h('div', { class: 'acts' }, go, h('button', { class: 'btn', type: 'button', onclick: close }, 'Close'), h('span', { class: 'muted' }, 'Each answer costs what its model charges. Closing stops any model still answering.'))),
    out, total));
  document.body.append(scrim);
  (async () => {
    try {
      const d = await api('/api/compare/models?session=' + encodeURIComponent(C.sid));
      all = d.models.map(n => ({ name: n, priced: !!d.priced[n] }));
      if (all.length < 2) { picks.replaceChildren(); total.hidden = false; total.textContent = 'This provider lists fewer than two models. Add another provider in Settings, then compare.'; return; }
      const first = d.current && all.find(m => m.name === d.current) ? d.current : all[0].name;
      choices.push(first, (all.find(m => m.name !== first && m.priced) || all.find(m => m.name !== first)).name); drawPicks(); go.disabled = false; prompt.focus();
    } catch (e) { picks.replaceChildren(); total.hidden = false; total.textContent = e.message; }
  })();
}
