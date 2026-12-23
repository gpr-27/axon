// Axon in Chrome: shortcuts, scheduled tasks, workflow recording, replay GIF, tab groups, selection helpers.
// Plain script loaded after sidepanel.js. Needs window.AxonPanel (see README "features.js contract").
(function () {
  'use strict';
  let started = false;
  function boot() {
    if (started) return;
    if (!window.AxonPanel) return;
    started = true;
    try { init(window.AxonPanel); } catch (e) { console.error('axon features', e); }
  }
  window.addEventListener('axon-panel-ready', boot);
  document.addEventListener('DOMContentLoaded', boot);
  if (document.readyState !== 'loading') setTimeout(boot, 0);

  const FILL_PROMPT = 'Fill every field on this page using my saved details and stop before submitting.';
  const BUILTINS = [
    { id: 'b-fill', name: 'fill-form', builtin: true, prompt: FILL_PROMPT, hint: 'Fill every field on this page using my saved details and stop before submitting' },
    { id: 'b-sum', name: 'summarize', builtin: true, prompt: 'Summarize this page in a few bullet points, then list anything I should act on.', hint: 'Summarize this page' },
    { id: 'b-tables', name: 'extract-tables', builtin: true, prompt: 'Extract every table on this page and give them to me as clean markdown tables.', hint: 'Extract the tables on this page' },
    { id: 'b-problems', name: 'find-problems', builtin: true, prompt: 'Find problems on this page: check the console errors, failed network requests and any visible error messages, then explain the likely causes.', hint: 'Console + network + visible errors' },
    { id: 'b-compare', name: 'compare-tabs', builtin: true, prompt: 'Compare my open tabs that cover the same topic. Show a short side-by-side comparison and tell me which one to prefer and why.', hint: 'Compare my open tabs' },
    { id: 'b-explain', name: 'explain-page', builtin: true, prompt: 'Explain what this page is and what I can do here, in plain language.', hint: 'Explain this page' }
  ];
  const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const SVG = 'http://www.w3.org/2000/svg';

  // ---------- helpers ----------
  function h(tag, cls, text, attrs) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    if (attrs) for (const k in attrs) {
      if (k === 'on') for (const ev in attrs.on) n.addEventListener(ev, attrs.on[ev]);
      else if (attrs[k] === true) n.setAttribute(k, '');
      else if (attrs[k] !== false && attrs[k] != null) n.setAttribute(k, attrs[k]);
    }
    return n;
  }
  function icon(paths, size) {
    const s = document.createElementNS(SVG, 'svg');
    s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('width', size || 18); s.setAttribute('height', size || 18);
    s.setAttribute('fill', 'none'); s.setAttribute('stroke', 'currentColor'); s.setAttribute('stroke-width', '1.8');
    s.setAttribute('stroke-linecap', 'round'); s.setAttribute('stroke-linejoin', 'round');
    paths.forEach((d) => {
      let el;
      if (d.startsWith('c:')) { const [cx, cy, r] = d.slice(2).split(','); el = document.createElementNS(SVG, 'circle'); el.setAttribute('cx', cx); el.setAttribute('cy', cy); el.setAttribute('r', r); }
      else if (d.startsWith('r:')) { const [x, y, w, hh, rx] = d.slice(2).split(','); el = document.createElementNS(SVG, 'rect'); el.setAttribute('x', x); el.setAttribute('y', y); el.setAttribute('width', w); el.setAttribute('height', hh); el.setAttribute('rx', rx); }
      else { el = document.createElementNS(SVG, 'path'); el.setAttribute('d', d); }
      s.appendChild(el);
    });
    return s;
  }
  const $ = (id) => document.getElementById(id);
  function uid() { return Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4); }
  function normName(s) { return String(s || '').trim().replace(/^\/+/, '').toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40); }
  function hostOf(url) { try { return new URL(url).host; } catch (e) { return 'this page'; } }
  function pad(n) { return String(n).padStart(2, '0'); }
  function fmtTime(ts) { return ts ? new Date(ts).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'never'; }
  const hasChrome = typeof chrome !== 'undefined';
  function localGet(key) { try { return chrome.storage.local.get(key).then((o) => o[key]); } catch (e) { return Promise.resolve(undefined); } }
  function localSet(obj) { try { return chrome.storage.local.set(obj); } catch (e) { return Promise.resolve(); } }
  function sessGet(key) { try { return chrome.storage.session.get(key).then((o) => o[key]); } catch (e) { return Promise.resolve(undefined); } }
  function sessSet(obj) { try { return chrome.storage.session.set(obj); } catch (e) { return Promise.resolve(); } }

  function init(P) {
    const composer = document.querySelector('.composer');
    const prompt = $('prompt');
    const msgs = $('messages');
    if (!composer || !prompt) return;

    // ---------- storage-backed state ----------
    let shortcuts = [];
    let tasks = [];
    const allShortcuts = () => BUILTINS.concat(shortcuts);
    function loadAll() {
      return Promise.all([localGet('shortcuts'), localGet('scheduledTasks')]).then(([s, t]) => {
        shortcuts = Array.isArray(s) ? s : [];
        tasks = Array.isArray(t) ? t : [];
      });
    }
    function saveShortcuts() { return localSet({ shortcuts }); }
    function saveTasks() { return localSet({ scheduledTasks: tasks }); }

    function insert(text, replace) {
      if (typeof P.insertText === 'function') P.insertText(text, { replace: !!replace });
      else { prompt.value = replace ? text : prompt.value + text; prompt.focus(); }
      prompt.dispatchEvent(new Event('input', { bubbles: true }));
    }

    // ---------- toolbar buttons ----------
    const tools = composer.querySelector('.tools');
    const plusWrap = $('plusBtn') ? $('plusBtn').closest('.popwrap') : null;
    const btnShort = h('button', 'icon ax-tool-btn', null, { type: 'button', id: 'axShortcutsBtn', title: 'Shortcuts', 'aria-label': 'Shortcuts' });
    btnShort.appendChild(icon(['M13 2L4 14h7l-1 8 9-12h-7z']));
    const btnSched = h('button', 'icon ax-tool-btn', null, { type: 'button', id: 'axScheduleBtn', title: 'Scheduled tasks', 'aria-label': 'Scheduled tasks' });
    btnSched.appendChild(icon(['r:3,5,18,16,3', 'M3 10h18M8 3v4M16 3v4', 'M12 13v3l2 1']));
    const btnRec = h('button', 'icon ax-tool-btn ax-rec-btn', null, { type: 'button', id: 'axRecordBtn', title: 'Record a workflow', 'aria-label': 'Record a workflow', 'aria-pressed': 'false' });
    btnRec.appendChild(h('span', 'ax-recdot'));
    if (tools) {
      const anchor = plusWrap ? plusWrap.nextSibling : tools.firstChild;
      [btnShort, btnSched, btnRec].forEach((b) => tools.insertBefore(b, anchor));
    }

    // ---------- the sheet (Shortcuts | Scheduled | Record) ----------
    const sheet = h('div', 'ax-sheet', null, { hidden: true, role: 'dialog', 'aria-label': 'Axon tools' });
    const head = h('div', 'ax-sheet-head');
    const tabs = h('div', 'ax-tabs', null, { role: 'tablist' });
    const tabBtns = {};
    [['shortcuts', 'Shortcuts'], ['schedule', 'Scheduled'], ['record', 'Record']].forEach(([k, label]) => {
      const b = h('button', 'ax-tab', label, { type: 'button', role: 'tab', on: { click: () => openSheet(k) } });
      tabBtns[k] = b; tabs.appendChild(b);
    });
    const closeBtn = h('button', 'icon', '×', { type: 'button', 'aria-label': 'Close', title: 'Close', on: { click: closeSheet } });
    head.append(tabs, h('span', 'spacer'), closeBtn);
    const body = h('div', 'ax-sheet-body');
    sheet.append(head, body);
    document.body.appendChild(sheet);
    let view = 'shortcuts';
    let editing = null;   // shortcut being edited (or {} for new)
    let schedDraft = null; // new scheduled task draft

    function openSheet(k) { view = k; sheet.hidden = false; render(); }
    function closeSheet() { sheet.hidden = true; editing = null; schedDraft = null; prompt.focus(); }
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !sheet.hidden) { e.stopPropagation(); closeSheet(); } }, true);
    btnShort.addEventListener('click', () => openSheet('shortcuts'));
    btnSched.addEventListener('click', () => openSheet('schedule'));
    btnRec.addEventListener('click', () => { if (rec.on) { openSheet('record'); } else startRecording(); });

    function render() {
      Object.keys(tabBtns).forEach((k) => { tabBtns[k].setAttribute('aria-selected', String(k === view)); tabBtns[k].classList.toggle('on', k === view); });
      body.textContent = '';
      if (view === 'shortcuts') renderShortcuts();
      else if (view === 'schedule') renderSchedule();
      else renderRecord();
    }

    // ---------- shortcuts view ----------
    function renderShortcuts() {
      if (editing) return renderShortcutEditor();
      const bar = h('div', 'ax-row');
      bar.appendChild(h('button', 'ax-primary', 'New shortcut', { type: 'button', on: { click: () => { editing = {}; render(); } } }));
      bar.appendChild(h('button', 'ghost', 'Record a workflow', { type: 'button', on: { click: () => { view = 'record'; render(); } } }));
      body.appendChild(bar);
      body.appendChild(h('p', 'ax-note', 'Type / in the message box to use a shortcut.'));
      body.appendChild(h('div', 'ax-h', 'Yours'));
      if (!shortcuts.length) body.appendChild(h('div', 'ax-empty', 'No shortcuts yet. Create one, or record a workflow.'));
      shortcuts.forEach((s) => body.appendChild(shortcutRow(s)));
      body.appendChild(h('div', 'ax-h', 'Built in'));
      BUILTINS.forEach((s) => body.appendChild(shortcutRow(s)));
    }
    function shortcutRow(s) {
      const row = h('div', 'ax-item');
      const main = h('div', 'ax-item-main');
      main.appendChild(h('div', 'ax-item-title', '/' + s.name));
      main.appendChild(h('div', 'ax-item-sub', s.prompt.replace(/\s+/g, ' ')));
      const acts = h('div', 'ax-item-acts');
      acts.appendChild(h('button', 'ghost sm', 'Use', { type: 'button', on: { click: () => { closeSheet(); insert(s.prompt, true); } } }));
      acts.appendChild(h('button', 'ghost sm', 'Schedule', { type: 'button', title: 'Run this on a schedule', on: { click: () => { schedDraft = newDraft(s); view = 'schedule'; render(); } } }));
      if (!s.builtin) {
        acts.appendChild(h('button', 'ghost sm', 'Edit', { type: 'button', on: { click: () => { editing = s; render(); } } }));
        acts.appendChild(h('button', 'ghost sm danger-soft', 'Delete', { type: 'button', on: { click: () => { shortcuts = shortcuts.filter((x) => x.id !== s.id); saveShortcuts(); render(); } } }));
      }
      row.append(main, acts);
      return row;
    }
    function renderShortcutEditor() {
      const isNew = !editing.id;
      const f = h('div', 'ax-form');
      f.appendChild(h('div', 'ax-h', isNew ? 'New shortcut' : 'Edit shortcut'));
      const nameIn = h('input', null, null, { type: 'text', placeholder: 'name, for example weekly-report', maxlength: '40', 'aria-label': 'Shortcut name', autocomplete: 'off', spellcheck: 'false' });
      nameIn.value = editing.name || '';
      const promptIn = h('textarea', 'ax-ta', null, { rows: '7', placeholder: 'What should Axon do?', 'aria-label': 'Shortcut prompt' });
      promptIn.value = editing.prompt || '';
      const err = h('div', 'ax-err', '', { role: 'alert' });
      f.append(lbl('Name (typed after /)', nameIn), lbl('Prompt', promptIn), err);
      const acts = h('div', 'ax-row');
      acts.appendChild(h('button', 'ax-primary', 'Save', { type: 'button', on: { click: () => {
        const n = normName(nameIn.value), p = promptIn.value.trim();
        if (!n) { err.textContent = 'Give it a short name.'; return; }
        if (!p) { err.textContent = 'Write the prompt.'; return; }
        if (BUILTINS.some((b) => b.name === n) || shortcuts.some((x) => x.name === n && x.id !== editing.id)) { err.textContent = 'That name is taken.'; return; }
        if (editing.id) { const t = shortcuts.find((x) => x.id === editing.id); if (t) { t.name = n; t.prompt = p; } }
        else shortcuts.push({ id: uid(), name: n, prompt: p });
        saveShortcuts(); editing = null; render();
      } } }));
      acts.appendChild(h('button', 'ghost', 'Cancel', { type: 'button', on: { click: () => { editing = null; render(); } } }));
      f.appendChild(acts);
      body.appendChild(f);
      nameIn.focus();
    }
    function lbl(text, control) { const l = h('label', 'ax-lbl'); l.appendChild(h('span', null, text)); l.appendChild(control); return l; }

    // ---------- slash popup ----------
    const slash = h('div', 'ax-slash pop', null, { hidden: true, role: 'listbox', 'aria-label': 'Shortcuts' });
    composer.appendChild(slash);
    let slashItems = [], slashIdx = 0;
    function closeSlash() { slash.hidden = true; slashItems = []; }
    function updateSlash() {
      const v = prompt.value;
      if (!v.startsWith('/') || /\s/.test(v)) { closeSlash(); return; }
      const q = v.slice(1).toLowerCase();
      slashItems = allShortcuts().filter((s) => s.name.includes(q)).sort((a, b) => (b.name.startsWith(q) - a.name.startsWith(q)));
      if (!slashItems.length) { closeSlash(); return; }
      slashIdx = Math.min(slashIdx, slashItems.length - 1);
      slash.textContent = '';
      slashItems.forEach((s, i) => {
        const it = h('div', 'ax-slash-item' + (i === slashIdx ? ' on' : ''), null, { role: 'option', 'aria-selected': String(i === slashIdx) });
        it.appendChild(h('span', 'ax-slash-name', '/' + s.name));
        it.appendChild(h('span', 'ax-slash-hint', s.hint || s.prompt.replace(/\s+/g, ' ')));
        it.addEventListener('mousedown', (e) => { e.preventDefault(); pickSlash(i); });
        slash.appendChild(it);
      });
      slash.hidden = false;
      const on = slash.querySelector('.on'); if (on && on.scrollIntoView) on.scrollIntoView({ block: 'nearest' });
    }
    function pickSlash(i) { const s = slashItems[i]; closeSlash(); if (s) insert(s.prompt, true); }
    prompt.addEventListener('input', () => { slashIdx = 0; updateSlash(); });
    prompt.addEventListener('blur', () => setTimeout(closeSlash, 120));
    prompt.addEventListener('keydown', (e) => {
      if (slash.hidden || !slashItems.length || e.isComposing) return;
      const stop = () => { e.preventDefault(); e.stopImmediatePropagation(); };
      if (e.key === 'ArrowDown') { stop(); slashIdx = (slashIdx + 1) % slashItems.length; updateSlash(); }
      else if (e.key === 'ArrowUp') { stop(); slashIdx = (slashIdx - 1 + slashItems.length) % slashItems.length; updateSlash(); }
      else if (e.key === 'Enter' || e.key === 'Tab') { stop(); pickSlash(slashIdx); }
      else if (e.key === 'Escape') { stop(); closeSlash(); }
    }, true);

    // ---------- empty-state chips ----------
    const empty = $('empty');
    if (empty) {
      empty.removeAttribute('aria-hidden');
      const chips = h('div', 'ax-chips');
      BUILTINS.slice(0, 4).forEach((s) => chips.appendChild(h('button', 'ax-chip', '/' + s.name, { type: 'button', title: s.hint, on: { click: () => insert(s.prompt, true) } })));
      empty.appendChild(chips);
    }

    // ---------- scheduled tasks view ----------
    function describe(t) {
      if (t.kind === 'once') return 'Once, ' + fmtTime(t.at);
      if (t.kind === 'daily') return 'Daily at ' + t.time;
      if (t.kind === 'weekly') return (t.days || []).map((d) => DAYS[d]).join(', ') + ' at ' + t.time;
      return 'Every ' + t.every + ' min';
    }
    function newDraft(s) {
      const d = new Date(Date.now() + 3600e3);
      return { name: s ? s.name : '', prompt: s ? s.prompt : '', kind: 'daily', at: d.getTime(), time: '09:00', days: [1, 2, 3, 4, 5], every: 60 };
    }
    function renderSchedule() {
      body.appendChild(h('p', 'ax-note', 'Tasks only run while Chrome is open. When one is due, Axon shows a notification; open the panel and it starts after a 3 second countdown you can cancel.'));
      if (schedDraft) return renderSchedForm();
      const bar = h('div', 'ax-row');
      bar.appendChild(h('button', 'ax-primary', 'New task', { type: 'button', on: { click: () => { schedDraft = newDraft(); render(); } } }));
      body.appendChild(bar);
      if (!tasks.length) body.appendChild(h('div', 'ax-empty', 'No scheduled tasks.'));
      tasks.forEach((t) => {
        const row = h('div', 'ax-item');
        const main = h('div', 'ax-item-main');
        main.appendChild(h('div', 'ax-item-title', t.name));
        main.appendChild(h('div', 'ax-item-sub', describe(t)));
        const status = (t.enabled && t.nextRun ? 'Next ' + fmtTime(t.nextRun) + '. ' : t.enabled ? '' : 'Off. ') + 'Last run ' + fmtTime(t.lastRun) + (t.lastStatus ? ' (' + t.lastStatus + ')' : '');
        main.appendChild(h('div', 'ax-item-sub dim', status));
        const acts = h('div', 'ax-item-acts');
        const sw = h('button', 'ax-switch', null, { type: 'button', role: 'switch', 'aria-checked': String(!!t.enabled), title: t.enabled ? 'Turn off' : 'Turn on', on: { click: () => { t.enabled = !t.enabled; t.nextRun = null; saveTasks(); render(); } } });
        sw.appendChild(h('span', 'ax-knob'));
        acts.append(sw,
          h('button', 'ghost sm', 'Run now', { type: 'button', on: { click: () => { closeSheet(); startRun({ id: 'manual:' + Date.now(), taskId: t.id, name: t.name, prompt: t.prompt, ts: Date.now() }, true); } } }),
          h('button', 'ghost sm danger-soft', 'Delete', { type: 'button', on: { click: () => { tasks = tasks.filter((x) => x.id !== t.id); saveTasks(); render(); } } }));
        row.append(main, acts);
        body.appendChild(row);
      });
    }
    function toLocalInput(ts) { const d = new Date(ts); return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes()); }
    function renderSchedForm() {
      const d = schedDraft;
      const f = h('div', 'ax-form');
      f.appendChild(h('div', 'ax-h', 'New scheduled task'));
      const nameIn = h('input', null, null, { type: 'text', placeholder: 'Task name', 'aria-label': 'Task name', autocomplete: 'off' }); nameIn.value = d.name;
      const src = h('select', null, null, { 'aria-label': 'Prompt source' });
      src.appendChild(h('option', null, 'Write a prompt', { value: '' }));
      allShortcuts().forEach((s) => src.appendChild(h('option', null, 'Shortcut: /' + s.name, { value: s.id })));
      const promptIn = h('textarea', 'ax-ta', null, { rows: '4', placeholder: 'What should Axon do?', 'aria-label': 'Task prompt' }); promptIn.value = d.prompt;
      src.addEventListener('change', () => { const s = allShortcuts().find((x) => x.id === src.value); if (s) { promptIn.value = s.prompt; if (!nameIn.value) nameIn.value = s.name; } });
      const kind = h('select', null, null, { 'aria-label': 'Repeat' });
      [['once', 'Once'], ['daily', 'Daily'], ['weekly', 'Weekly on selected days'], ['interval', 'Every N minutes']].forEach(([v, l]) => kind.appendChild(h('option', null, l, { value: v })));
      kind.value = d.kind;
      const dt = h('input', null, null, { type: 'datetime-local', 'aria-label': 'Date and time' }); dt.value = toLocalInput(d.at);
      const tm = h('input', null, null, { type: 'time', 'aria-label': 'Time' }); tm.value = d.time;
      const every = h('input', null, null, { type: 'number', min: '15', step: '5', 'aria-label': 'Minutes' }); every.value = d.every;
      const dayRow = h('div', 'ax-days');
      DAYS.forEach((n, i) => {
        const b = h('button', 'ax-day' + (d.days.includes(i) ? ' on' : ''), n, { type: 'button', 'aria-pressed': String(d.days.includes(i)), on: { click: (e) => {
          const on = !d.days.includes(i); d.days = on ? d.days.concat(i) : d.days.filter((x) => x !== i);
          e.currentTarget.classList.toggle('on', on); e.currentTarget.setAttribute('aria-pressed', String(on));
        } } });
        dayRow.appendChild(b);
      });
      const wDt = lbl('Date and time', dt), wTm = lbl('Time', tm), wEv = lbl('Minutes between runs (15 or more)', every), wDays = lbl('Days', dayRow);
      function sync() { const k = kind.value; wDt.hidden = k !== 'once'; wTm.hidden = !(k === 'daily' || k === 'weekly'); wEv.hidden = k !== 'interval'; wDays.hidden = k !== 'weekly'; }
      kind.addEventListener('change', sync); sync();
      const err = h('div', 'ax-err', '', { role: 'alert' });
      f.append(lbl('Name', nameIn), lbl('Prompt from', src), promptIn, lbl('Repeat', kind), wDt, wTm, wEv, wDays, err);
      const acts = h('div', 'ax-row');
      acts.appendChild(h('button', 'ax-primary', 'Schedule', { type: 'button', on: { click: () => {
        const p = promptIn.value.trim(), k = kind.value;
        const t = { id: uid(), name: nameIn.value.trim() || (p.slice(0, 30) || 'Task'), prompt: p, kind: k, enabled: true, nextRun: null, lastRun: null, lastStatus: '' };
        if (!p) { err.textContent = 'Write a prompt or choose a shortcut.'; return; }
        if (k === 'once') { t.at = new Date(dt.value).getTime(); if (!t.at || t.at <= Date.now()) { err.textContent = 'Pick a time in the future.'; return; } }
        if (k === 'daily' || k === 'weekly') { if (!tm.value) { err.textContent = 'Pick a time.'; return; } t.time = tm.value; }
        if (k === 'weekly') { if (!d.days.length) { err.textContent = 'Pick at least one day.'; return; } t.days = d.days.slice().sort(); }
        if (k === 'interval') { t.every = Math.max(15, parseInt(every.value, 10) || 15); }
        tasks.push(t); saveTasks(); schedDraft = null; render();
      } } }));
      acts.appendChild(h('button', 'ghost', 'Cancel', { type: 'button', on: { click: () => { schedDraft = null; render(); } } }));
      f.appendChild(acts);
      body.appendChild(f);
    }

    // ---------- pending run (countdown card) ----------
    let runCard = null, runTimer = null, currentTaskId = null;
    function setTaskStatus(taskId, status) {
      const t = tasks.find((x) => x.id === taskId);
      if (!t) return;
      t.lastStatus = status; if (status === 'started') t.lastRun = Date.now();
      saveTasks();
    }
    function clearRunCard() { if (runTimer) { clearInterval(runTimer); runTimer = null; } if (runCard) { runCard.remove(); runCard = null; } }
    function consumePending() { localSet({ pendingRun: null }); try { chrome.storage.local.remove('pendingRun'); } catch (e) { /* ignore */ } try { chrome.action.setBadgeText({ text: '' }); } catch (e) { /* ignore */ } }
    // One panel runs a due task, however many are open (background.js decides). A panel in view asks first.
    async function claim(run, start) {
      if (!start && document.visibilityState !== 'visible') await new Promise((r) => setTimeout(r, 700));
      try { return (await chrome.runtime.sendMessage({ type: 'axon-claim-run', id: run.id, start: !!start })) === true; } catch (e) { return false; }
    }
    async function execute(run) {
      clearRunCard();
      if (!(await claim(run, true))) return;
      consumePending();
      currentTaskId = run.taskId; setTaskStatus(run.taskId, 'started');
      P.send(run.prompt, { display: 'Scheduled task: ' + run.name });
    }
    function startRun(run, immediate) {
      if (runCard) return;
      if (immediate) { execute(run); return; }
      let left = 3, waiting = false;
      runCard = h('div', 'ax-run', null, { role: 'alertdialog', 'aria-label': 'Scheduled task' });
      const title = h('div', 'ax-run-title', '');
      const sub = h('div', 'ax-run-sub', run.name);
      const acts = h('div', 'ax-row');
      acts.append(
        h('button', 'ax-primary', 'Run now', { type: 'button', on: { click: () => execute(run) } }),
        h('button', 'ghost', 'Cancel', { type: 'button', on: { click: () => { clearRunCard(); consumePending(); setTaskStatus(run.taskId, 'cancelled'); } } })
      );
      runCard.append(title, sub, acts);
      const ref = msgs || document.body.firstChild;
      ref.parentNode.insertBefore(runCard, ref);
      const tick = () => {
        if (left > 0) { title.textContent = 'Scheduled task starts in ' + left + 's'; left--; return; }
        if (P.isBusy && P.isBusy()) { title.textContent = 'Waiting for the current reply to finish'; waiting = true; return; }
        execute(run);
      };
      tick(); runTimer = setInterval(tick, 1000);
      void waiting;
    }
    async function checkPending(run) {
      if (!run || !run.prompt) return;
      if (Date.now() - (run.ts || 0) > 24 * 3600e3) { consumePending(); return; }
      if (runCard || !(await claim(run))) return;
      const now = await localGet('pendingRun');
      if (now && now.id === run.id) startRun(run, false);
    }
    localGet('pendingRun').then(checkPending);

    // ---------- recording ----------
    const rec = { on: false, tabId: null, host: '', steps: [], draft: null };
    const banner = h('div', 'ax-recbanner', null, { hidden: true, role: 'status' });
    const bText = h('span', 'ax-recbanner-t', '');
    banner.append(h('span', 'ax-recdot'), bText, h('span', 'spacer'),
      h('button', 'ghost sm', 'View', { type: 'button', on: { click: () => openSheet('record') } }),
      h('button', 'ghost sm', 'Stop & save', { type: 'button', on: { click: () => stopRecording() } }));
    (msgs && msgs.parentNode ? msgs.parentNode : document.body).insertBefore(banner, msgs || null);
    function recUi() {
      btnRec.classList.toggle('on', rec.on); btnRec.setAttribute('aria-pressed', String(rec.on));
      banner.hidden = !rec.on;
      bText.textContent = 'Recording ' + (rec.host || 'workflow') + ' · ' + rec.steps.length + ' step' + (rec.steps.length === 1 ? '' : 's');
      if (!sheet.hidden && view === 'record') render();
    }
    function persistRec() { sessSet({ axRec: { on: rec.on, tabId: rec.tabId, host: rec.host, steps: rec.steps } }); }
    function setRecordingInTab(tabId, on) {
      if (!hasChrome || !chrome.scripting) return Promise.reject(new Error('scripting unavailable'));
      const run = () => chrome.scripting.executeScript({ target: { tabId, allFrames: true }, func: (v) => (window.__axon ? (window.__axon.run('record', { on: v }, 0), true) : false), args: [on] });
      return run().then((res) => {
        if (res.some((r) => r.result === true) || !on) return true;
        return chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ['content.js'] }).then(run).then((r2) => r2.some((r) => r.result === true));
      });
    }
    function startRecording() {
      const go = (tab) => {
        if (!tab || tab.id == null) { P.addNote && P.addNote('No active tab to record.'); return; }
        rec.tabId = tab.id; rec.host = hostOf(tab.url || ''); rec.steps = []; rec.draft = null;
        setRecordingInTab(tab.id, true).then((ok) => {
          if (!ok) { P.addNote && P.addNote('Could not start recording on this page (it may be a browser page).'); return; }
          rec.on = true; persistRec(); recUi(); openSheet('record');
        }).catch((e) => { P.addNote && P.addNote('Could not start recording: ' + (e && e.message ? e.message : e)); });
      };
      (P.activeTab ? P.activeTab() : Promise.resolve(null)).then(go);
    }
    function stopRecording() {
      const tabId = rec.tabId;
      rec.on = false; persistRec();
      if (tabId != null) setRecordingInTab(tabId, false).catch(() => {});
      rec.draft = { name: '', keep: false, prompt: null, edited: false };
      recUi(); openSheet('record');
    }
    try {
      chrome.runtime.onMessage.addListener((m, sender) => {
        if (!m || m.type !== 'axon-recorded' || !rec.on || !m.step) return;
        if (sender.id !== chrome.runtime.id || !sender.tab || sender.tab.id !== rec.tabId) return;      // only the tab that is being recorded
        const s = m.step, last = rec.steps[rec.steps.length - 1];
        if (s.kind === 'input' && last && last.kind === 'input' && last.label === s.label && last.selector === s.selector) rec.steps[rec.steps.length - 1] = s;
        else rec.steps.push(s);
        persistRec(); recUi();
      });
      chrome.webNavigation && chrome.webNavigation.onCompleted.addListener((d) => { if (rec.on && d.tabId === rec.tabId && d.frameId === 0) setRecordingInTab(rec.tabId, true).catch(() => {}); });
    } catch (e) { /* ignore */ }
    sessGet('axRec').then((r) => { if (r && r.on) { Object.assign(rec, r); recUi(); } });

    function stepText(s, keep) {
      const q = (x) => '“' + String(x || s.role || 'element') + '”';
      const val = keep && s.value != null ? '“' + s.value + '”' : '<ask me or use my profile>';
      switch (s.kind) {
        case 'click': return 'Click ' + q(s.label);
        case 'input': return 'Type ' + val + ' into ' + q(s.label);
        case 'select': return 'Choose ' + (keep && s.value != null ? '“' + s.value + '”' : '<ask me>') + ' in ' + q(s.label);
        case 'submit': return 'Submit ' + q(s.label || 'the form');
        case 'navigate': return 'Go to ' + (s.url || 'the next page');
        case 'key': return 'Press ' + (s.value || s.label || 'the key');
        default: return String(s.label || s.kind);
      }
    }
    function buildPrompt(keep) {
      const lines = rec.steps.map((s, i) => (i + 1) + '. ' + stepText(s, keep));
      return 'Follow this workflow I recorded on ' + (rec.host || 'this site') + ':\n' + lines.join('\n') + '\nStop before any final submit or purchase and confirm with me.';
    }
    function renderRecord() {
      if (!rec.on && !rec.draft) {
        body.appendChild(h('p', 'ax-note', 'Record a workflow once, then replay it with Axon. Clicks, typing, selections and form submits on the current tab are captured. Passwords are never recorded.'));
        const bar = h('div', 'ax-row');
        bar.appendChild(h('button', 'ax-primary', 'Start recording', { type: 'button', on: { click: startRecording } }));
        body.appendChild(bar);
        return;
      }
      if (rec.on) {
        body.appendChild(h('div', 'ax-h', 'Recording ' + (rec.host || '')));
        body.appendChild(stepList(false));
        const bar = h('div', 'ax-row');
        bar.appendChild(h('button', 'ax-primary', 'Stop & save', { type: 'button', on: { click: stopRecording } }));
        body.appendChild(bar);
        return;
      }
      const d = rec.draft;
      if (d.prompt == null) d.prompt = buildPrompt(d.keep);
      const f = h('div', 'ax-form');
      f.appendChild(h('div', 'ax-h', 'Save workflow (' + rec.steps.length + ' steps)'));
      f.appendChild(stepList(true));
      const nameIn = h('input', null, null, { type: 'text', placeholder: 'name, for example weekly-report', 'aria-label': 'Shortcut name', autocomplete: 'off' }); nameIn.value = d.name;
      nameIn.addEventListener('input', () => { d.name = nameIn.value; });
      const keep = h('input', null, null, { type: 'checkbox', id: 'axKeep' }); keep.checked = d.keep;
      const kl = h('label', 'ax-check'); kl.append(keep, h('span', null, 'Keep typed values'));
      const ta = h('textarea', 'ax-ta', null, { rows: '9', 'aria-label': 'Workflow prompt' }); ta.value = d.prompt;
      ta.addEventListener('input', () => { d.prompt = ta.value; d.edited = true; });
      keep.addEventListener('change', () => { d.keep = keep.checked; if (!d.edited) { d.prompt = buildPrompt(d.keep); ta.value = d.prompt; } });
      const err = h('div', 'ax-err', '', { role: 'alert' });
      f.append(lbl('Name (typed after /)', nameIn), kl, lbl('Prompt', ta), err);
      const acts = h('div', 'ax-row');
      acts.appendChild(h('button', 'ax-primary', 'Save shortcut', { type: 'button', on: { click: () => {
        const n = normName(d.name), p = d.prompt.trim();
        if (!n) { err.textContent = 'Give it a short name.'; return; }
        if (!p) { err.textContent = 'The prompt is empty.'; return; }
        if (BUILTINS.some((b) => b.name === n) || shortcuts.some((x) => x.name === n)) { err.textContent = 'That name is taken.'; return; }
        shortcuts.push({ id: uid(), name: n, prompt: p }); saveShortcuts();
        rec.draft = null; rec.steps = []; persistRec(); view = 'shortcuts'; render();
      } } }));
      acts.appendChild(h('button', 'ghost', 'Discard', { type: 'button', on: { click: () => { rec.draft = null; rec.steps = []; persistRec(); render(); } } }));
      f.appendChild(acts);
      body.appendChild(f);
    }
    function stepList(removable) {
      const ol = h('ol', 'ax-steps');
      if (!rec.steps.length) ol.appendChild(h('li', 'ax-empty', 'Nothing captured yet. Use the page; steps appear here.'));
      rec.steps.forEach((s, i) => {
        const li = h('li', 'ax-stp');
        li.appendChild(h('span', 'ax-stp-t', stepText(s, rec.draft ? rec.draft.keep : false).replace('<ask me or use my profile>', '…')));
        if (removable) li.appendChild(h('button', 'icon sm', '×', { type: 'button', 'aria-label': 'Remove step', on: { click: () => { rec.steps.splice(i, 1); if (rec.draft) { rec.draft.prompt = rec.draft.edited ? rec.draft.prompt : null; } render(); } } }));
        ol.appendChild(li);
      });
      return ol;
    }

    // ---------- replay GIF ----------
    let replayBar = null;
    function removeReplayBar() { if (replayBar) { replayBar.remove(); replayBar = null; } }
    function dataUrlToBlob(u) { return fetch(u).then((r) => r.blob()); }
    function addReplayBar(frames) {
      removeReplayBar();
      if (!msgs) return;
      const bar = h('div', 'ax-replay');
      const status = h('span', 'ax-replay-s muted small', frames.length + ' frames');
      const gifBtn = h('button', 'ghost sm', 'Save replay (GIF)', { type: 'button' });
      const copyBtn = h('button', 'ghost sm', 'Copy last frame', { type: 'button' });
      gifBtn.addEventListener('click', async () => {
        if (!window.AxonGif) { status.textContent = 'GIF encoder not loaded'; return; }
        gifBtn.disabled = true; status.textContent = 'Rendering...';
        try {
          const blob = await window.AxonGif.encode(frames.map((f) => ({ dataUrl: f.dataUrl, caption: f.caption })), { width: 640, delayMs: 1200, lastDelayMs: 2500, maxFrames: 40, onProgress: (i, n) => { status.textContent = 'Rendering ' + i + '/' + n; } });
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob); a.download = 'axon-replay-' + new Date().toISOString().replace(/[:.]/g, '-') + '.gif';
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 10000);
          status.textContent = 'Saved (' + Math.round(blob.size / 1024) + ' KB)';
        } catch (e) { status.textContent = 'Failed: ' + (e && e.message ? e.message : e); }
        gifBtn.disabled = false;
      });
      copyBtn.addEventListener('click', async () => {
        try {
          const blob = await dataUrlToBlob(frames[frames.length - 1].dataUrl);
          const bmp = await createImageBitmap(blob); const c = document.createElement('canvas'); c.width = bmp.width; c.height = bmp.height; c.getContext('2d').drawImage(bmp, 0, 0);
          const png = await new Promise((r) => c.toBlob(r, 'image/png'));
          await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]);
          status.textContent = 'Copied';
        } catch (e) { status.textContent = 'Copy failed'; }
      });
      bar.append(gifBtn, copyBtn, status);
      msgs.appendChild(bar); replayBar = bar;
      try { msgs.scrollTop = msgs.scrollHeight; } catch (e) { /* ignore */ }
    }
    if (typeof P.onTurnEnd === 'function') {
      P.onTurnEnd(() => {
        const fr = (P.frames || []).filter((f) => f && f.dataUrl).slice();
        if (currentTaskId) { setTaskStatus(currentTaskId, 'completed'); currentTaskId = null; }
        if (fr.length >= 2) setTimeout(() => addReplayBar(fr.slice(0, 400)), 60);
      });
    }
    $('newChat') && $('newChat').addEventListener('click', removeReplayBar);

    // ---------- tab groups ----------
    P.groupTab = async function (tabId) {
      try {
        if (!hasChrome || !chrome.tabs || !chrome.tabs.group || !chrome.tabGroups) return null;
        const tab = await chrome.tabs.get(tabId);
        const key = 'axonGroup:' + tab.windowId;
        let gid = await sessGet(key);
        if (gid != null) { try { const g = await chrome.tabGroups.get(gid); if (g.windowId !== tab.windowId) gid = null; } catch (e) { gid = null; } }
        if (gid != null) { await chrome.tabs.group({ tabIds: [tabId], groupId: gid }); return gid; }
        gid = await chrome.tabs.group({ tabIds: [tabId], createProperties: { windowId: tab.windowId } });
        await chrome.tabGroups.update(gid, { title: 'Axon', color: 'grey', collapsed: false });
        await sessSet({ [key]: gid });
        return gid;
      } catch (e) { return null; }
    };

    // ---------- selection + pending insert ----------
    function wrapSelection(text, url) { return 'About this selected text from ' + hostOf(url) + ':\n"""' + String(text).slice(0, 4000) + '"""\n\n'; }
    const plusMenu = $('plusMenu');
    if (plusMenu) {
      const item = h('button', null, 'Use selected text from the page', { type: 'button', role: 'menuitem', id: 'axUseSel', on: { click: async () => {
        plusMenu.hidden = true;
        try {
          const tab = P.activeTab ? await P.activeTab() : null;
          if (!tab) return;
          const res = await chrome.scripting.executeScript({ target: { tabId: tab.id, allFrames: true }, func: () => String(getSelection()) });
          const sel = (res.map((r) => r.result).find((s) => s && s.trim()) || '').trim();
          if (!sel) { P.addNote && P.addNote('No text is selected on the page.'); return; }
          insert(wrapSelection(sel, tab.url || ''), false);
        } catch (e) { P.addNote && P.addNote('Could not read the selection on this page.'); }
      } } });
      plusMenu.appendChild(item);
    }
    function applyPendingInsert(v) {
      if (!v || v.type !== 'insert' || !v.text) return;
      try { chrome.storage.session.remove('pendingInsert'); } catch (e) { /* ignore */ }
      insert(v.text, false);
    }
    sessGet('pendingInsert').then(applyPendingInsert);
    try {
      chrome.storage.onChanged.addListener((ch, area) => {
        if (area === 'session' && ch.pendingInsert && ch.pendingInsert.newValue) applyPendingInsert(ch.pendingInsert.newValue);
        if (area === 'local') {
          if (ch.shortcuts) { shortcuts = Array.isArray(ch.shortcuts.newValue) ? ch.shortcuts.newValue : []; }
          if (ch.scheduledTasks) { tasks = Array.isArray(ch.scheduledTasks.newValue) ? ch.scheduledTasks.newValue : []; if (!sheet.hidden && view === 'schedule' && !schedDraft) render(); }
          if (ch.pendingRun && ch.pendingRun.newValue) checkPending(ch.pendingRun.newValue);
        }
      });
    } catch (e) { /* ignore */ }

    loadAll().then(() => { if (!sheet.hidden) render(); });
  }
})();
