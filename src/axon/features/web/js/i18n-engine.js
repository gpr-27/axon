
(function () {
"use strict";
var KEY = 'axon-lang';
var LANGS = __LANGS__;
var EN = __EN__;
var cats = { en: EN }, loading = {}, lang = 'en', subs = [], rev = {}, pats = [], mo = null;
var ATTRS = ['title', 'aria-label', 'placeholder', 'alt', 'aria-description'];
var SKIP = 'script,style,pre,code,textarea,.md,.tscreen,.xterm,.cmd-out,.sh-out,.diff,.code,.editor,[translate=no],[data-notranslate]';
var SKIP_ATTR = SKIP.replace('textarea,', '');   // a textarea's own placeholder and label are ours; its text is the person's
function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* blocked storage: the choice lasts for this tab only */ } }
function valid(id) { return LANGS.some(function (l) { return l.id === id; }); }
var saved = lsGet(KEY); if (valid(saved)) lang = saved;

function add(text, key) {
  if (!text) return;
  if (/\{\w+\}/.test(text)) {
    var names = (text.match(/\{(\w+)\}/g) || []).map(function (s) { return s.slice(1, -1); });
    var parts = text.split(/\{\w+\}/), lit = parts.join('').length;
    if (lit < 3) return;
    var src = parts.map(function (p) { return p.replace(/[.*+?^$()|[\]{}\\\/]/g, '\\$&'); }).join('([\\s\\S]+?)');
    pats.push({ re: new RegExp('^' + src + '$'), names: names, key: key, lit: lit });
  } else if (!(text in rev)) rev[text] = key;
}
function rebuild() {
  rev = {}; pats = [];
  Object.keys(cats).forEach(function (id) { var c = cats[id]; Object.keys(c).forEach(function (k) { add(c[k], k); }); });
  pats.sort(function (a, b) { return b.lit - a.lit; });
}
function lookup(key) { var c = cats[lang]; return (c && c[key]) || EN[key]; }
function fill(text, vars) { return text.replace(/\{(\w+)\}/g, function (m, n) { return vars && vars[n] != null ? String(vars[n]) : ''; }); }
function t(key, vars) { var s = lookup(key); return s == null ? String(key) : fill(s, vars); }
function has(key) { return key in EN; }
// Translate a whole string that equals a catalog string in any loaded language; anything else is returned unchanged.
function xl(s) {
  if (typeof s !== 'string' || s.length > 400) return s;
  var m = /^(\s*)([\s\S]*?)(\s*)$/.exec(s), core = m[2];
  if (core.length < 2) return s;
  var key = rev[core], out;
  if (key !== undefined) { out = lookup(key); return out == null ? s : m[1] + out + m[3]; }
  if (core.length > 200 || core.indexOf('\n') >= 0) return s;
  for (var i = 0; i < pats.length; i++) {
    var r = pats[i].re.exec(core); if (!r) continue;
    var vars = {}; pats[i].names.forEach(function (n, j) { vars[n] = xl(r[j + 1]); });
    out = lookup(pats[i].key); if (out == null) continue;
    return m[1] + fill(out, vars) + m[3];
  }
  return s;
}
function skipped(el, sel) { return !!(el && el.closest && el.closest(sel || SKIP)); }
function doText(n) { if (skipped(n.parentElement)) return; var v = n.nodeValue, o = xl(v); if (o !== v) n.nodeValue = o; }
function doEl(el, only) {
  var list = only ? [only] : ATTRS;
  for (var i = 0; i < list.length; i++) { var v = el.getAttribute(list[i]); if (v) { var o = xl(v); if (o !== v) el.setAttribute(list[i], o); } }
}
function sweep(root) {
  if (!root) return;
  if (root.nodeType === 3) { doText(root); return; }
  if (root.nodeType !== 1 && root.nodeType !== 11) return;
  if (root.nodeType === 1) { if (skipped(root, SKIP_ATTR)) return; doEl(root); }
  var w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, { acceptNode: function (n) {
    return n.nodeType === 1 && n.matches(SKIP_ATTR) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT; } });
  var n, list = []; while ((n = w.nextNode())) list.push(n);
  list.forEach(function (x) { if (x.nodeType === 3) doText(x); else doEl(x); });
}
function observe() {
  if (mo || !window.MutationObserver) return;
  mo = new MutationObserver(function (muts) {
    for (var i = 0; i < muts.length; i++) {
      var m = muts[i];
      if (m.type === 'childList') m.addedNodes.forEach(sweep);
      else if (m.type === 'characterData') doText(m.target);
      else if (m.type === 'attributes' && !skipped(m.target, SKIP_ATTR)) doEl(m.target, m.attributeName);
    }
  });
  mo.observe(document.documentElement, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS });
}
function apply() {
  document.documentElement.lang = lang;
  rebuild();
  if (lang !== 'en') observe();
  sweep(document.documentElement);
  subs.slice().forEach(function (f) { try { f(lang); } catch (e) { /* one broken listener must not stop the rest */ } });
}
function load(id) {
  if (cats[id]) return Promise.resolve();
  if (!loading[id]) loading[id] = fetch('/static/i18n/' + id + '.json', { credentials: 'same-origin' })
    .then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
    .then(function (j) { cats[id] = (j && typeof j === 'object') ? j : {}; });
  return loading[id];
}
function setLang(id) {
  if (!valid(id)) return Promise.resolve(false);
  return load(id).then(function () { lang = id; lsSet(KEY, id); apply(); return true; });
}
window.AxonI18n = { t: t, tr: xl, has: has, setLang: setLang, get lang() { return lang; }, langs: LANGS, subscribe: function (f) { subs.push(f); return function () { subs = subs.filter(function (x) { return x !== f; }); }; }, sweep: sweep };
document.documentElement.lang = lang;
if (lang !== 'en') load(lang).then(apply); else rebuild();
})();
