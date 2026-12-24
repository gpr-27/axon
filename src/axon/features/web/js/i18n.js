
// ---------- interface language (see dash_js_i18n.py) ----------
// t('key') or t('key', { name: value }): the chosen language, English when a key is missing. Inside a function that has its own `t`, use AxonI18n.t.
const t = (key, vars) => window.AxonI18n.t(key, vars);
function i18nGroup() {
  const I = window.AxonI18n;
  const row = (label, desc, ...ctl) => h('div', { class: 'ap-row' }, h('div', { class: 'ap-lab' }, h('b', null, label), desc ? h('span', null, desc) : null), h('div', { class: 'ap-ctl' }, ...ctl));
  const btns = I.langs.map(l => h('button', { type: 'button', 'data-v': l.id, lang: l.id, translate: 'no', 'aria-pressed': String(I.lang === l.id), onclick: () => { chooseLang(l.id); } }, l.native));
  const reply = h('input', { type: 'checkbox', id: 'reply-lang', 'aria-label': t('i18n.reply_in_this_language') });
  const note = h('span', { class: 'muted', id: 'reply-note', role: 'status' });
  let on = ''; const sync = () => { reply.checked = on !== '' && on === I.lang; reply.disabled = I.lang === 'en'; };
  const post = async (code) => { try { const r = await api('/api/i18n/reply', { lang: code, session: UI.chat ? UI.chat.sid : '' }); on = r.reply || ''; note.textContent = ''; } catch (e) { note.textContent = e.message; } sync(); };
  api('/api/i18n/state').then(s => { on = s.reply || ''; sync(); }).catch(() => {});
  reply.addEventListener('change', () => post(reply.checked ? I.lang : ''));
  async function chooseLang(id) {
    await I.setLang(id); btns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === id)));
    if (on !== '') await post(id === 'en' ? '' : id); else sync();
  }
  sync();
  return h('section', { class: 'ap-group' }, h('h2', null, t('i18n.language')), h('div', { class: 'ap-card' },
    row(t('i18n.interface_language'), t('i18n.interface_language_note'), h('div', { class: 'seg', role: 'group', 'aria-label': t('i18n.interface_language') }, ...btns)),
    row(t('i18n.reply_in_this_language'), t('i18n.reply_note'), reply, note)));
}
