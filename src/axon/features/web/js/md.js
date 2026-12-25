
// ---------- live markdown ----------
function mdEsc(s) { return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
const MD_SEEN = new Map();      // a long reply is drawn again with every few words: the lines that did not change cost a lookup
function mdInline(raw) {
  let html = MD_SEEN.get(raw); if (html !== undefined) return html;
  if (MD_SEEN.size > 8000) MD_SEEN.clear();
  MD_SEEN.set(raw, html = mdInlineNew(raw)); return html;
}
function mdInlineNew(raw) {
  const kept = [], keep = (html) => { kept.push(html); return '\u0000' + (kept.length - 1) + '\u0000'; };      // finished pieces, out of reach of the rules below
  let s = mdEsc(raw).replace(/(`+)([^`\n]|[^`\n][^\n]*?[^`\n])\1(?!`)/g, (_, t, c) => keep('<code>' + (t.length > 1 ? c.trim() : c) + '</code>')).replace(/\\([*_~|#])/g, (_, c) => keep(c));
  s = s.replace(/!?\[([^\]\n]+)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)(?:\s+&quot;[^\n]*?&quot;)?\)/g, (_, t, u) => keep('<a href="' + u + '" target="_blank" rel="noopener noreferrer">') + t + '</a>');
  // a link to a file of the project opens it in Files; anything with another scheme stays text
  s = s.replace(/\[([^\]\n]+)\]\((?=[^\s()]*[./])(?!#)([^\s():]+?)(?:(?:#L|:)(\d+)[^\s()]*)?\)/g, (_, t, f, line) => keep('<a class="plink" href="#/files/' + encodeURIComponent(f.replace(/&amp;/g, '&')) + (line ? '?line=' + line : '') + '">') + t + '</a>');
  s = s.replace(/(^|[\s(]|&(?:quot|#39|lt);)(https?:\/\/[^\s<\u0000]+)/g, (_, pre, u) => {
    let url = u;      // the punctuation after an address is not part of it
    for (let m; (m = /(?:&(?:quot|#39|gt|lt);|[.,;:!?*_\])])$/.exec(url)) && !(m[0] === ')' && url.split('(').length >= url.split(')').length);) url = url.slice(0, m.index);
    return pre + keep('<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + url + '</a>') + u.slice(url.length);
  });
  s = s.replace(/\*\*\*(?=\S)([^*\n]+)\*\*\*/g, '<strong><em>$1</em></strong>').replace(/\*\*(?=\S)([^\n]*?\S)\*\*(?!\*)/g, '<strong>$1</strong>').replace(/(^|[\s(>])\*([^*\s][^*\n]*)\*/g, '$1<em>$2</em>');
  s = s.replace(/(^|[\s(>])__(?=\S)([^_\n]+)__(?=$|[\s).,;:!?<])/g, '$1<strong>$2</strong>').replace(/(^|[\s(>])_(?=\S)([^_\n]+)_(?=$|[\s).,;:!?<])/g, '$1<em>$2</em>').replace(/~~(?=\S)([^~\n]+)~~/g, '<del>$1</del>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => kept[+i]);
}
const MD_FENCE = /^\s*(```+|~~~+)\s*([^\s`]*)[^`]*$/;
const MD_LI = /^(\s*)([-*+]|\d{1,9}[.)])(\s+)(.*)$/;
const mdIndent = (l) => /^\s*/.exec(l)[0].replace(/\t/g, '    ').length;
function mdDedent(l, n) { l = l.replace(/^\s*/, x => x.replace(/\t/g, '    ')); return l.slice(Math.min(n, mdIndent(l))); }
// The cells of a table row: a bar inside `code` or after a backslash is text.
function mdCells(l) {
  const out = ['']; let code = false; l = l.trim().replace(/^\|/, '').replace(/([^\\])\|$/, '$1');
  for (let k = 0; k < l.length; k++) {
    if (l[k] === '\\' && l[k + 1] === '|') { out[out.length - 1] += '|'; k++; continue; }
    if (l[k] === '`') code = !code && l.indexOf('`', k + 1) > 0;
    if (l[k] === '|' && !code) out.push(''); else out[out.length - 1] += l[k];
  }
  return out.map(c => c.trim());
}
// One list from line i on: what is indented under an item (text, code, deeper lists) belongs to it.
function mdList(lines, i) {
  const first = MD_LI.exec(lines[i]), ind = mdIndent(lines[i]), ord = /\d/.test(first[2]), n = lines.length; let html = '';
  const next = (k) => { while (k < n && !lines[k].trim()) k++; return k; };
  while (i < n) {
    const m = MD_LI.exec(lines[i]); if (!m || mdIndent(lines[i]) > ind + 1 || mdIndent(lines[i]) < ind || /\d/.test(m[2]) !== ord) break;
    const deep = ind + m[2].length + 1, body = [m[4]]; let fence = ''; i++;
    for (; i < n; i++) {
      const l = lines[i], f = MD_FENCE.exec(l);
      if (fence) { body.push(mdDedent(l, deep)); if (l.trim().startsWith(fence)) fence = ''; continue; }
      if (!l.trim()) { const k = next(i); if (k < n && mdIndent(lines[k]) > ind + 1) { body.push(''); i = k - 1; continue; } break; }
      if (mdIndent(l) <= ind + 1) break;
      if (f) fence = f[1];
      body.push(mdDedent(l, deep));
    }
    const task = /^\[([ xX])\]\s+/.exec(body[0]); if (task) body[0] = body[0].slice(task[0].length);
    const inner = body.length === 1 && !/^(#|>|```|~~~|\s|[-*+_\d])/.test(body[0]) ? mdInline(body[0]) : mdLite(body.join('\n')).replace(/^<p>([^]*?)<\/p>/, '$1');
    html += task ? '<li class="task"><input type="checkbox" disabled' + (task[1] === ' ' ? '' : ' checked') + '> ' + inner + '</li>' : '<li>' + inner + '</li>';
    const k = next(i), mm = k < n && MD_LI.exec(lines[k]);
    if (mm && mdIndent(lines[k]) >= ind && mdIndent(lines[k]) <= ind + 1 && /\d/.test(mm[2]) === ord) i = k;      // a blank line between items does not end the list
  }
  const at = ord ? parseInt(first[2], 10) : 1;
  return [(ord ? '<ol' + (at !== 1 ? ' start="' + at + '"' : '') : '<ul') + '>' + html + (ord ? '</ol>' : '</ul>'), i];
}
function mdLite(src, live) {
  const lines = String(src).replace(/\u0000/g, '').split('\n'); const out = []; let i = 0;
  const isTableRule = l => /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(l) && l.includes('-') && l.includes('|');
  if (live) mdLiveTable(lines, isTableRule);
  while (i < lines.length) {
    const l = lines[i]; let m;
    if ((m = l.match(MD_FENCE))) {
      const fence = m[1], ind = mdIndent(l); const code = []; i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence)) code.push(ind ? mdDedent(lines[i++], ind) : lines[i++]);
      i++; out.push('<div class="cblk"><div class="cblk-h"><span>' + mdEsc(m[2]) + '</span><button type="button" class="cblk-c">Copy</button></div><pre><code>' + mdEsc(code.join('\n')) + '</code></pre></div>'); continue;
    }
    if ((m = l.match(/^(#{1,6})\s+(.*)$/))) { const n = Math.min(m[1].length + 1, 5); out.push('<h' + n + '>' + mdInline(m[2]) + '</h' + n + '>'); i++; continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)) { out.push('<hr>'); i++; continue; }
    if (l.includes('|') && i + 1 < lines.length && isTableRule(lines[i + 1])) {
      const head = mdCells(l), al = mdCells(lines[i + 1]).map(c => /^:.*:$/.test(c) ? 'center' : /:$/.test(c) ? 'right' : ''); i += 2; const rows = [];
      const cell = (t, c, k) => '<' + t + (al[k] ? ' style="text-align:' + al[k] + '"' : '') + '>' + mdInline(c) + '</' + t + '>';
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(mdCells(lines[i++]));
      out.push('<table><thead><tr>' + head.map((c, k) => cell('th', c, k)).join('') + '</tr></thead><tbody>' + rows.map(r => '<tr>' + r.map((c, k) => cell('td', c, k)).join('') + '</tr>').join('') + '</tbody></table>'); continue;
    }
    if (/^\s*>/.test(l)) { const q = []; while (i < lines.length && /^\s*>/.test(lines[i])) q.push(lines[i++].replace(/^\s*>\s?/, '')); out.push('<blockquote>' + mdLite(q.join('\n')) + '</blockquote>'); continue; }
    if (MD_LI.test(l)) { const [html, k] = mdList(lines, i); out.push(html); i = k; continue; }
    if (!l.trim()) { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|~~~|#{1,6}\s|>|[-*+]\s|\d+[.)]\s)/.test(lines[i])) para.push(lines[i++]);
    if (!para.length) para.push(lines[i++]);
    out.push('<p>' + mdInline(para.join('\n')).replace(/\n/g, '<br>') + '</p>');
  }
  return out.join('');
}
// A table that is still arriving shows as a table from its first row, so it never flips from raw pipes to a grid:
// the row being typed gets the rule line it is about to receive.
function mdLiveTable(lines, isTableRule) {
  const n = lines.length; if (!n) return;
  let fence = ''; for (const l of lines) { const m = l.match(/^\s*(```+|~~~+)/); if (fence) { if (l.trim().startsWith(fence)) fence = ''; } else if (m) fence = m[1]; }
  if (fence) return;
  const cand = l => !!l.trim() && !isTableRule(l) && (/^\s*\|.*[^|\s]/.test(l) || l.split('|').length > 2);
  const rule = l => '|' + l.trim().replace(/^\||\|$/g, '').split('|').map(() => '---').join('|') + '|';
  const last = lines[n - 1], prev = n > 1 ? lines[n - 2] : '', before = n > 2 ? lines[n - 3] : '';
  if (cand(prev) && !before.trim() && (!last.trim() || (/^[\s|:-]*$/.test(last) && /[|-]/.test(last) && !isTableRule(last)))) lines[n - 1] = rule(prev);
  else if (cand(last) && !prev.trim()) lines.push(rule(last));
}
// ---------- paced, incremental live reply ----------
// A reply is cut at blank lines outside code fences. Finished blocks are rendered once and kept; only the open
// last block is rendered again, so the work per frame stays small however long the reply gets. Text is released
// by requestAnimationFrame at a steady rate that catches up quickly, so bursts read smoothly.
const LIVE_TAU = 0.09, LIVE_MAX_LAG = 0.25;
function liveReduced() { try { return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches); } catch (e) { return false; } }
function liveScan(st, text) {
  let p = st.pos;
  for (;;) {
    const nl = text.indexOf('\n', p); if (nl < 0) break;
    const line = text.slice(p, nl);
    if (st.fence) { if (line.trim().startsWith(st.fence)) st.fence = ''; }
    else if (!line.trim()) { st.gap = true; if (!st.list) st.cut = nl + 1; }
    else {
      if (MD_LI.test(line)) st.list = true;
      else if (st.list && !/^\s/.test(line)) { st.list = false; if (st.gap) st.cut = p; }      // a blank line inside a list does not end it
      const m = line.match(MD_FENCE); if (m) st.fence = m[1];
      st.gap = false;
    }
    p = nl + 1;
  }
  st.pos = p;
}
function liveDraw(cur, text, final) {
  const el = cur.prose, st = cur.mdst || (cur.mdst = { pos: 0, fence: '', cut: 0, done: 0, nodes: 0, tail: '' });
  liveScan(st, text);
  const drop = () => { while (el.childNodes.length > st.nodes) el.removeChild(el.lastChild); };
  if (st.cut > st.done) {
    drop(); el.insertAdjacentHTML('beforeend', mdLite(text.slice(st.done, st.cut)));
    st.nodes = el.childNodes.length; st.done = st.cut; st.tail = '';
  }
  const html = mdLite(text.slice(st.done), !final);
  if (html !== st.tail || el.childNodes.length < st.nodes) { drop(); el.insertAdjacentHTML('beforeend', html); st.tail = html; }
}
function liveStep(C, cur, now) {
  cur.liveRaf = 0;
  const L = cur.live, total = cur.proseText.length; if (!L || !cur.prose) return;
  const dt = Math.min(0.1, Math.max(0.001, (now - L.t) / 1000)); L.t = now;
  let back = total - L.shown;
  if (back > 0) {
    let n = Math.max(Math.ceil(back * (1 - Math.exp(-dt / LIVE_TAU))), Math.ceil(back * dt / LIVE_MAX_LAG), 1);
    if (n > back) n = back;
    if (n < back && /[\ud800-\udbff]/.test(cur.proseText[L.shown + n - 1] || '')) n++;      // never cut a surrogate pair
    L.shown += n;
  }
  liveDraw(cur, cur.proseText.slice(0, L.shown), false);
  stick(C);
  if (L.shown < total) cur.liveRaf = requestAnimationFrame(t => liveStep(C, cur, t));
}
function liveText(C, cur) {
  if (cur.proseText.length > 300000) { cur.prose.style.whiteSpace = 'pre-wrap'; cur.prose.textContent = cur.proseText; stick(C); return; }
  const L = cur.live || (cur.live = { shown: 0, t: performance.now() }); L.done = false;
  if (C.replaying || liveReduced() || document.hidden || typeof requestAnimationFrame !== 'function') {
    if (!cur.mdTimer) cur.mdTimer = setTimeout(() => { cur.mdTimer = 0; liveFlush(C, cur); }, 40);
    return;
  }
  if (!cur.liveRaf) { L.t = performance.now(); cur.liveRaf = requestAnimationFrame(t => liveStep(C, cur, t)); }
}
// Show everything now: at the end of the turn, on Stop, before a tool card, in reduced motion, in a hidden tab.
function liveFlush(C, cur) {
  if (!cur || !cur.live || !cur.prose || cur.live.done) return;
  if (cur.liveRaf) { cancelAnimationFrame(cur.liveRaf); cur.liveRaf = 0; }
  if (cur.mdTimer) { clearTimeout(cur.mdTimer); cur.mdTimer = 0; }
  if (cur.proseText.length > 300000) return;
  cur.live.shown = cur.proseText.length; cur.live.done = true;
  liveDraw(cur, cur.proseText, true);
  if (C) stick(C);
}
// ---------- follow the bottom only while the reader is there ----------
function followWire(C, feed) {
  C.lastTop = 0;
  new ResizeObserver(() => { if (C.atBottom) followStick(C); }).observe(feed);      // a longer message, a request or the keyboard took room: the newest text stays in view
  feed.addEventListener('scroll', () => {
    const top = feed.scrollTop, gap = feed.scrollHeight - top - feed.clientHeight;
    if (gap < 24 || (gap < 80 && top > C.lastTop)) { C.atBottom = true; followJump(C, false); }
    else if (top < C.lastTop - 1) C.atBottom = false;           // the reader moved up: stop following
    C.lastTop = top;
  });
  feed.addEventListener('wheel', e => { if (e.deltaY < 0 && feed.scrollTop > 0) C.atBottom = false; }, { passive: true });   // at the very top nothing moves, so nothing is left behind
  feed.addEventListener('touchmove', () => { if (feed.scrollHeight - feed.scrollTop - feed.clientHeight > 24) C.atBottom = false; }, { passive: true });
}
// To the end, and there again while the rows that come into view take their real height.
function followEnd(C) {
  C.atBottom = true; let n = 4;
  const go = () => { if (C.closed || !C.atBottom) return; followStick(C); if (--n) requestAnimationFrame(go); };
  go();
}
function followStick(C) {
  const feed = C.feed; if (!feed) return;
  if (C.atBottom) { feed.scrollTop = feed.scrollHeight; C.lastTop = feed.scrollTop; }
  else if (feed.scrollHeight - feed.scrollTop - feed.clientHeight > 80) followJump(C, true);
}
function followJump(C, show) {
  const feed = C.feed; if (!feed || !feed.parentNode) return;
  if (!C.jump) {
    if (!show) return;
    const b = document.createElement('button'); b.type = 'button'; b.className = 'jump-latest'; b.textContent = 'Jump to latest'; b.hidden = true;
    b.addEventListener('click', () => { C.atBottom = true; feed.scrollTop = feed.scrollHeight; C.lastTop = feed.scrollTop; followJump(C, false); });
    const par = feed.parentNode; if (getComputedStyle(par).position === 'static') par.style.position = 'relative';
    par.append(b); C.jump = b;
  }
  if (show) C.jump.style.bottom = Math.max(8, C.jump.parentNode.clientHeight - feed.offsetTop - feed.offsetHeight + 12) + 'px';
  C.jump.hidden = !show;
}
function turnWord(reason) { return ({ end_turn: 'Done', tool_use: 'Done', stop_sequence: 'Done', max_tokens: 'Stopped at the length limit', refusal: 'The model declined', interrupted: 'Stopped', declined: 'Stopped at your No', budget_exceeded: 'Stopped at the budget', error: 'Failed', model_context_window_exceeded: 'Context full' }[reason]) || reason || 'Done'; }
