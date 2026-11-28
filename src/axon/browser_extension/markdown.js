/* Axon safe markdown renderer. DOM-only (createElement/textContent); never innerHTML. */
(function () {
  'use strict';

  var SAFE_URL = /^(https?:|mailto:)/i;
  var ITEM_RE = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  var HR_RE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
  var FENCE_RE = /^\s*(`{3,}|~{3,})\s*([^\s`]*)[^`]*$/;
  var HEAD_RE = /^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
  var SEP_RE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

  var INLINE_RE = new RegExp([
    '\\\\([\\\\`*_{}\\[\\]()#+\\-.!|~>])',                       // 1 escape
    '(`+)([^`]|[^`][\\s\\S]*?[^`])\\2(?!`)',                      // 2,3 code
    '\\[([^\\]\\n]+)\\]\\(\\s*([^)\\s]+)(?:\\s+"[^"]*")?\\s*\\)', // 4,5 link
    '(https?:\\/\\/[^\\s<>"\']+)',                                // 6 bare url
    '\\*\\*(?!\\s)([\\s\\S]+?)(?<!\\s)\\*\\*',                    // 7 bold
    '__(?!\\s)([\\s\\S]+?)(?<!\\s)__',                            // 8 bold
    '~~(?!\\s)([\\s\\S]+?)(?<!\\s)~~',                            // 9 strike
    '\\*(?![\\s*])([^*\\n]+?)(?<![\\s*])\\*',                     // 10 italic
    '(?<![A-Za-z0-9_])_(?![\\s_])([^_\\n]+?)(?<![\\s_])_(?![A-Za-z0-9_])' // 11 italic
  ].join('|'), 'g');

  function el(tag, cls) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    return e;
  }

  function addLink(parent, href, label, noLinkInside) {
    if (!SAFE_URL.test(href)) {
      parent.appendChild(document.createTextNode(label === null ? href : '[' + label + '](' + href + ')'));
      return;
    }
    var a = el('a');
    a.href = href;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    if (label === null) a.textContent = href;
    else inline(a, label, 1, true);
    parent.appendChild(a);
  }

  function inline(parent, text, depth, noLink) {
    depth = depth || 0;
    if (!text) return;
    if (depth > 6) { parent.appendChild(document.createTextNode(text)); return; }
    var re = new RegExp(INLINE_RE.source, 'g');
    var last = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      last = m.index + m[0].length;
      if (m[1] !== undefined) {
        parent.appendChild(document.createTextNode(m[1]));
      } else if (m[2] !== undefined) {
        var c = el('code'); c.textContent = m[3].replace(/^ (.*) $/, '$1'); parent.appendChild(c);
      } else if (m[4] !== undefined) {
        if (noLink) parent.appendChild(document.createTextNode(m[4]));
        else addLink(parent, m[5], m[4]);
      } else if (m[6] !== undefined) {
        var url = m[6], tail = '';
        var t = /[.,;:!?'"*_]+$/.exec(url);
        if (t) { tail = t[0]; url = url.slice(0, url.length - tail.length); }
        while (url[url.length - 1] === ')' && url.split(')').length > url.split('(').length) {
          tail = ')' + tail; url = url.slice(0, -1);
        }
        if (noLink || !url) parent.appendChild(document.createTextNode(m[6]));
        else { addLink(parent, url, null); if (tail) parent.appendChild(document.createTextNode(tail)); }
      } else {
        var tag, body;
        if (m[7] !== undefined) { tag = 'strong'; body = m[7]; }
        else if (m[8] !== undefined) { tag = 'strong'; body = m[8]; }
        else if (m[9] !== undefined) { tag = 'del'; body = m[9]; }
        else if (m[10] !== undefined) { tag = 'em'; body = m[10]; }
        else { tag = 'em'; body = m[11]; }
        var n = el(tag); inline(n, body, depth + 1, noLink); parent.appendChild(n);
      }
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function copyText(text, btn) {
    function done() {
      btn.textContent = 'Copied';
      setTimeout(function () { btn.textContent = 'Copy'; }, 1200);
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, fallback);
        return;
      }
    } catch (e) { /* fall through */ }
    fallback();
    function fallback() {
      try {
        var ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        done();
      } catch (e) { /* ignore */ }
    }
  }

  function codeBlock(parent, lang, code) {
    var wrap = el('div', 'md-code');
    var bar = el('div', 'md-code-bar');
    var l = el('span', 'md-code-lang'); l.textContent = lang || '';
    var btn = el('button', 'md-copy'); btn.type = 'button'; btn.textContent = 'Copy';
    btn.addEventListener('click', function () { copyText(code, btn); });
    bar.appendChild(l); bar.appendChild(btn);
    var pre = el('pre'); var c = el('code');
    if (lang) c.className = 'language-' + lang.replace(/[^\w+#.-]/g, '');
    c.textContent = code;
    pre.appendChild(c);
    wrap.appendChild(bar); wrap.appendChild(pre);
    parent.appendChild(wrap);
  }

  function splitRow(line) {
    var s = line.trim();
    if (s[0] === '|') s = s.slice(1);
    if (s.length && s[s.length - 1] === '|' && s[s.length - 2] !== '\\') s = s.slice(0, -1);
    var cells = [], cur = '', inCode = false;
    for (var i = 0; i < s.length; i++) {
      var ch = s[i];
      if (ch === '\\' && s[i + 1] === '|') { cur += '|'; i++; continue; }
      if (ch === '`') inCode = !inCode;
      if (ch === '|' && !inCode) { cells.push(cur.trim()); cur = ''; continue; }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  function table(parent, header, sep, rows) {
    var aligns = splitRow(sep).map(function (c) {
      var l = c[0] === ':', r = c[c.length - 1] === ':';
      return l && r ? 'center' : r ? 'right' : l ? 'left' : '';
    });
    var wrap = el('div', 'md-table-wrap');
    var t = el('table');
    var thead = el('thead'), htr = el('tr');
    splitRow(header).forEach(function (h, i) {
      var th = el('th'); if (aligns[i]) th.style.textAlign = aligns[i];
      inline(th, h); htr.appendChild(th);
    });
    thead.appendChild(htr); t.appendChild(thead);
    var tb = el('tbody');
    rows.forEach(function (r) {
      var tr = el('tr'), cells = splitRow(r);
      for (var i = 0; i < htr.children.length; i++) {
        var td = el('td'); if (aligns[i]) td.style.textAlign = aligns[i];
        inline(td, cells[i] || ''); tr.appendChild(td);
      }
      tb.appendChild(tr);
    });
    t.appendChild(tb); wrap.appendChild(t); parent.appendChild(wrap);
  }

  function indentOf(s) {
    var n = 0;
    for (var i = 0; i < s.length; i++) {
      if (s[i] === ' ') n++; else if (s[i] === '\t') n += 4; else break;
    }
    return n;
  }

  function fillItem(li, text) {
    var tm = /^\[( |x|X)\]\s+(.*)$/.exec(text);
    if (tm) {
      li.className = 'md-task';
      var cb = el('input'); cb.type = 'checkbox'; cb.disabled = true;
      cb.checked = tm[1] !== ' ';
      li.appendChild(cb);
      text = tm[2];
    }
    inline(li, text);
  }

  // Parses a list starting at lines[i]; returns the next index.
  function parseList(lines, i, parent) {
    var first = ITEM_RE.exec(lines[i]);
    var base = indentOf(first[1]);
    var ordered = /\d/.test(first[2][0]);
    var list = el(ordered ? 'ol' : 'ul');
    if (ordered) {
      var st = parseInt(first[2], 10);
      if (st !== 1) list.start = st;
    }
    parent.appendChild(list);
    var li = null;
    while (i < lines.length) {
      var line = lines[i];
      if (/^\s*$/.test(line)) {
        var j = i + 1;
        while (j < lines.length && /^\s*$/.test(lines[j])) j++;
        if (j < lines.length) {
          var nm = ITEM_RE.exec(lines[j]);
          if (nm && indentOf(nm[1]) >= base && !HR_RE.test(lines[j])) { i = j; continue; }
          if (!nm && indentOf(lines[j]) > base && li && !FENCE_RE.test(lines[j])) { i = j; continue; }
        }
        break;
      }
      var m = ITEM_RE.exec(line);
      if (m && !HR_RE.test(line)) {
        var ind = indentOf(m[1]);
        if (ind < base) break;
        if (ind <= base + 1 && /\d/.test(m[2][0]) !== ordered) break;
        if (ind > base + 1 && li) {
          i = parseList(lines, i, li);
          continue;
        }
        li = el('li');
        fillItem(li, m[3]);
        list.appendChild(li);
        i++;
        continue;
      }
      if (indentOf(line) > base && li) {
        li.appendChild(document.createTextNode(' '));
        inline(li, line.trim());
        i++;
        continue;
      }
      break;
    }
    return i;
  }

  function startsBlock(lines, i) {
    var l = lines[i];
    if (FENCE_RE.test(l) && /^\s*(`{3,}|~{3,})/.test(l)) return true;
    if (HEAD_RE.test(l)) return true;
    if (HR_RE.test(l)) return true;
    if (/^\s{0,3}>/.test(l)) return true;
    if (ITEM_RE.test(l)) return true;
    if (l.indexOf('|') !== -1 && i + 1 < lines.length && SEP_RE.test(lines[i + 1]) && lines[i + 1].indexOf('-') !== -1 && lines[i + 1].indexOf('|') !== -1) return true;
    return false;
  }

  function blocks(parent, lines) {
    var i = 0;
    while (i < lines.length) {
      var line = lines[i], m;
      if (/^\s*$/.test(line)) { i++; continue; }

      m = /^\s*(`{3,}|~{3,})\s*([^\s`]*)/.exec(line);
      if (m) {
        var fence = m[1], lang = m[2], buf = [];
        var ind = indentOf(line);
        i++;
        var closeRe = new RegExp('^\\s*' + fence[0] + '{' + fence.length + ',}\\s*$');
        while (i < lines.length && !closeRe.test(lines[i])) {
          var ln = lines[i], k = 0;
          while (k < ind && k < ln.length && ln[k] === ' ') k++;
          buf.push(ln.slice(k)); i++;
        }
        if (i < lines.length) i++; // closing fence (absent while streaming)
        codeBlock(parent, lang, buf.join('\n'));
        continue;
      }

      m = HEAD_RE.exec(line);
      if (m) {
        var lvl = Math.min(m[1].length, 4);
        var h = el('h' + lvl); inline(h, m[2]); parent.appendChild(h);
        i++; continue;
      }

      if (HR_RE.test(line) && !ITEM_RE.test(line.replace(/^\s*/, '')) ) {
        parent.appendChild(el('hr')); i++; continue;
      }
      if (HR_RE.test(line)) { parent.appendChild(el('hr')); i++; continue; }

      if (/^\s{0,3}>/.test(line)) {
        var q = [];
        while (i < lines.length && /^\s{0,3}>/.test(lines[i])) {
          q.push(lines[i].replace(/^\s{0,3}>\s?/, '')); i++;
        }
        var bq = el('blockquote'); blocks(bq, q); parent.appendChild(bq);
        continue;
      }

      if (line.indexOf('|') !== -1 && i + 1 < lines.length && SEP_RE.test(lines[i + 1]) &&
          lines[i + 1].indexOf('-') !== -1 && (lines[i + 1].indexOf('|') !== -1 || line.trim()[0] === '|')) {
        var header = line, sep = lines[i + 1], rows = [];
        i += 2;
        while (i < lines.length && lines[i].indexOf('|') !== -1 && !/^\s*$/.test(lines[i])) { rows.push(lines[i]); i++; }
        table(parent, header, sep, rows);
        continue;
      }

      if (ITEM_RE.test(line)) { i = parseList(lines, i, parent); continue; }

      // paragraph
      var p = el('p'), first = true;
      while (i < lines.length && !/^\s*$/.test(lines[i]) && (first || !startsBlock(lines, i))) {
        if (!first) p.appendChild(document.createTextNode(' '));
        inline(p, lines[i].trim());
        first = false; i++;
      }
      parent.appendChild(p);
    }
  }

  function render(target, text) {
    while (target.firstChild) target.removeChild(target.firstChild);
    var frag = document.createDocumentFragment();
    try {
      blocks(frag, String(text == null ? '' : text).replace(/\r\n?/g, '\n').split('\n'));
    } catch (e) {
      frag = document.createDocumentFragment();
      var p = el('p'); p.textContent = String(text == null ? '' : text); frag.appendChild(p);
    }
    target.appendChild(frag);
  }

  window.AxonMd = { render: render };
})();
