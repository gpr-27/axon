
// ---------- memory history, restore, redact (dash_memory_extra.py) ----------
const mgBy = (a) => /^dashboard/.test(a) ? 'you, in the web page' : /^user/.test(a) ? 'you' : /^auto-capture/.test(a) ? 'Axon, from what you said' : /^dream/.test(a) ? 'Axon, after your yes' : /^model/.test(a) ? 'Axon' : /^outside edit/.test(a) ? 'an edit of the file' : a;
function mgMemHistory(host, ref, label, onChange) {
  const box = h('div', { class: 'mg-hist' });
  const close = h('button', { class: 'btn', type: 'button', onclick: () => box.remove() }, 'Close history');
  async function load() {
    let d; try { d = await api('/api/manage/memory/history?' + mgQs({ ref })); } catch (e) { box.replaceChildren(errorBox(e.message), close); return; }
    box.replaceChildren(h('p', { class: 'muted' }, 'History of ' + label + ': ' + d.versions.length + (d.versions.length === 1 ? ' version' : ' versions') + ', newest first.'),
      ...d.versions.map(v => {
        const view = h('pre', { class: 'out', style: 'white-space:pre-wrap;overflow-wrap:anywhere;max-width:100%', hidden: true });
        const row = h('div', { class: 'mg-hist-row', style: 'margin:6px 0' },
          h('div', null, h('b', null, 'v' + v.v), ' ', v.when, ' ', h('span', { class: 'muted', title: [v.actor, v.session, v.sha].filter(Boolean).join(' · ') }, v.action + ' by ' + mgBy(v.actor) + (v.redacted ? ', a secret was removed' : ''))),
          h('div', { class: 'acts' },
            h('button', { class: 'btn', type: 'button', onclick: async () => {
              if (!view.hidden) { view.hidden = true; return; }
              try { const t = await api('/api/manage/memory/history?' + mgQs({ ref, v: v.v })); view.textContent = t.text || '(empty)'; view.hidden = false; } catch (e) { mgNotice(e.message, { error: true }); } } }, 'View'),
            h('button', { class: 'btn', type: 'button', disabled: v.action === 'deleted', onclick: async () => {
              if (!await mgConfirm('Restore v' + v.v + '?', 'It becomes the current text. The text it replaces stays in the history.', 'Restore')) return;
              try { await api('/api/manage/memory/restore', { ref, v: v.v }); mgNotice('Restored v' + v.v + '.'); if (onChange) onChange(); load(); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Restore'),
            h('button', { class: 'btn danger', type: 'button', disabled: v.action === 'deleted', onclick: async () => {
              const secret = await mgAsk('Remove a secret from v' + v.v, 'The secret', '', 'Remove', 500, { type: 'password', text: 'Leave it empty to remove everything that looks like a key or password. The version itself is kept.' });
              if (secret === null) return;
              try { await api('/api/manage/memory/redact', { ref, v: v.v, secret }); mgNotice('Removed from v' + v.v + '.'); if (onChange) onChange(); load(); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Remove a secret')),
          view);
        return row;
      }), close);
  }
  host.append(box); load();
}

// ---------- changes that wait for a yes or no, and erasing for good ----------
function mgProposals(host) {
  const list = h('div', { 'aria-live': 'polite' });
  async function load() {
    let d; try { d = await api('/api/manage/memory/proposals'); } catch (e) { list.replaceChildren(h('p', { class: 'muted' }, e.message)); return; }
    const decide = (p, accept) => async () => { try { await api('/api/manage/memory/proposals/decide', { id: p.id, accept }); mgNotice(accept ? 'Changed.' : 'Rejected.'); } catch (e) { mgNotice(e.message, { error: true }); } load(); };
    list.replaceChildren(...(d.proposals.length ? d.proposals.map(p => h('div', { class: 'mg-hist-row', style: 'margin:6px 0' },
      h('div', { style: 'overflow-wrap:anywhere' }, p.text, ' ', h('span', { class: 'muted' }, p.reason + (p.file ? ' · ' + p.file : '') + (p.dream === 'file' ? ' · the file was changed' : p.dream ? ' · dream ' + p.dream : ' · you typed it'))),
      h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: decide(p, true) }, 'Accept'), h('button', { class: 'btn', type: 'button', onclick: decide(p, false) }, 'Reject'))))
      : [h('p', { class: 'muted' }, 'No changes are waiting.')]));
  }
  host.append(h('h2', { style: 'margin-top:22px' }, 'Proposed changes'), h('p', { class: 'muted' }, 'Suggested by a dream, typed by you and contradicting your own notes, or found in a note file that was changed outside Axon. Nothing changes until you accept it.'), list);
  load();
  return load;
}
function mgErase(host) {
  const text = h('input', { type: 'text', 'aria-label': 'Text to erase', placeholder: 'Words the fact contains' });
  const out = h('div', { 'aria-live': 'polite' });
  const find = h('button', { class: 'btn danger', type: 'button', onclick: async () => {
    let d; try { d = await api('/api/manage/memory/erase', { text: text.value }); } catch (e) { mgNotice(e.message, { error: true }); return; }
    if (!d.facts.length) { out.replaceChildren(h('p', { class: 'muted' }, 'No saved fact contains that.')); return; }
    if (!await mgConfirm('Erase ' + d.facts.length + ' fact(s) for good?', d.facts.map(f => f.text).join('\n') + '\n\nEvery version, what it replaced and every copy Axon keeps go too. This cannot be undone.', 'Erase')) return;
    try { const r = await api('/api/manage/memory/erase', { ids: d.facts.map(f => f.id), confirm: true }); out.replaceChildren(...r.lines.map(x => h('p', { class: 'muted' }, x))); text.value = ''; } catch (e) { mgNotice(e.message, { error: true }); }
  } }, 'Find and erase');
  host.append(h('h2', { style: 'margin-top:22px' }, 'Erase for good'), h('p', { class: 'muted' }, 'Deleting a note keeps a copy in the trash. This removes the copies too.'), h('div', { class: 'acts' }, text, find), out);
}

// ---------- Dreams: consolidate notes from past sessions (dry run, then apply) ----------
function mgDreamPanel(host) {
  const box = h('div', { class: 'mg-dream' });
  const status = h('div', { class: 'muted', 'aria-live': 'polite' });
  const out = h('div');
  let timer = null;
  const start = h('button', { class: 'btn primary', type: 'button', onclick: async () => {
    try { await api('/api/manage/memory/dream/start', {}); mgNotice('Dreaming: reading past sessions and notes.'); poll(); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Dream: consolidate notes');
  const cancel = h('button', { class: 'btn', type: 'button', hidden: true, onclick: async () => { try { await api('/api/manage/memory/dream/cancel', {}); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Cancel');
  async function poll() {
    clearTimeout(timer);
    let d; try { d = await api('/api/manage/memory/dream'); } catch (e) { status.textContent = e.message; return; }
    const j = d.job, running = !!j && j.state === 'running';
    start.disabled = running; cancel.hidden = !running;
    status.textContent = j ? (running ? 'Dreaming with ' + j.model + ': ' + j.message + ' (' + j.elapsed + 's)' : j.state === 'failed' ? j.error : j.state === 'cancelled' ? 'Cancelled. Nothing changed.' : '') : '';
    out.replaceChildren();
    const p = d.proposal;
    if (p) {
      out.append(h('p', null, h('b', null, 'Dream ' + p.id), ' ', h('span', { class: 'muted' }, p.status + ' · ' + p.summary + ' · ' + p.model + ' · ' + p.sessions + ' session(s) read · ' + (p.usage.input || 0) + ' in / ' + (p.usage.output || 0) + ' out · $' + (p.cost || 0).toFixed(4))));
      for (const x of p.diff.filter(x => x.kind !== 'unchanged')) {
        out.append(h('details', { class: 'tool' }, h('summary', null, h('span', { class: 'tn' }, ({ added: '+ ', changed: '~ ', removed: '- ' })[x.kind] + x.name), h('span', { class: 'ts' }, x.kind + ' · ' + x.file)),
          h('pre', { class: 'out', style: 'white-space:pre-wrap;overflow-wrap:anywhere' }, x.lines.join('\n') + (x.more ? '\n... ' + x.more + ' more lines' : ''))));
      }
      for (const i of p.insights) out.append(h('p', { class: 'muted' }, 'Insight: ' + i));
      if (p.status === 'proposed') out.append(h('p', { class: 'muted' }, 'Nothing has changed yet.'), h('div', { class: 'acts' }, h('button', { class: 'btn primary', type: 'button', onclick: async () => {
        if (!await mgConfirm('Apply this dream?', p.summary + '. Notes it drops go to the memory trash, and the original set stays restorable.', 'Apply')) return;
        try { const r = await api('/api/manage/memory/dream/apply', { id: p.id }); mgNotice('Applied: ' + r.written + ' written, ' + r.removed + ' removed.'); poll(); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Apply')));
      if (p.status === 'applied') out.append(h('div', { class: 'acts' }, h('button', { class: 'btn', type: 'button', onclick: async () => {
        try { await api('/api/manage/memory/dream/apply', { id: p.id, undo: true }); mgNotice('Original notes restored.'); poll(); } catch (e) { mgNotice(e.message, { error: true }); } } }, 'Undo (restore the original notes)')));
    }
    if (running) timer = setTimeout(poll, 1500); else reloadProposals();
  }
  onLeave(() => clearTimeout(timer));
  const reloadProposals = mgProposals(host);
  mgErase(host);
  host.append(h('h2', { style: 'margin-top:22px' }, 'Dream'),
    h('p', { class: 'muted' }, 'Reads a bounded, secret-free sample of this project\'s past chats plus the notes, and proposes a tidier notes set: duplicates merged, stale notes replaced, insights surfaced. It is a dry run until you apply it, and the original is always kept.'),
    h('div', { class: 'acts' }, start, cancel), status, out);
  poll();
}
