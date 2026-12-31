// ---------- Settings: keys and secrets that Axon may use and never shows ----------
const VT_KIND = { api_key: 'API key', mcp_bearer: 'Connector key', mcp_oauth: 'Connector sign-in', webhook_secret: 'Webhook secret', generic: 'Something else' };

async function vaultTab(body) {
  let d; try { d = await api('/api/vault'); } catch (e) { body.append(errorBox(e.message)); return; }
  const day = t => new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
  const reload = () => { body.replaceChildren(); return vaultTab(body); };
  const act = async (route, payload, msg) => { try { const r = await api(route, payload); toast(r.result || msg); } catch (e) { toast(e.message); } reload(); };
  body.append(h('div', { class: 'notice ' + (d.protected ? 'ok' : 'warn') }, h('b', null, 'Kept in: ' + d.label + '. '), d.warning || 'Axon can use a saved value but never shows it again.'));
  if (d.plaintext.length) body.append(h('div', { class: 'notice warn' }, (d.plaintext.length === 1 ? 'One key is' : d.plaintext.length + ' keys are') + ' still in a plain text file: ' + d.plaintext.map(p => p.name).join(', ') + '. To move them here, type /vault migrate in the terminal.'));

  const field = (label, placeholder, type) => h('input', { type: type || 'text', placeholder, 'aria-label': label, autocomplete: 'off', spellcheck: 'false' });
  const name = field('Name', 'env:OPENAI_API_KEY'), val = field('Value', 'Paste it here', 'password'), bound = field('Server address', 'https:' + '//...');
  const kind = h('select', { 'aria-label': 'Kind' }, ...d.types.map(t => h('option', { value: t }, VT_KIND[t] || t)));
  const save = h('button', { class: 'btn primary', type: 'submit' }, 'Save'), said = h('p', { class: 'bad', role: 'status', hidden: true });
  const server = h('label', null, 'Server address (the value is sent only there)', bound);
  const sync = () => { server.hidden = !kind.value.startsWith('mcp_'); }; kind.addEventListener('change', sync); sync();
  body.append(h('form', { class: 'card tkform', onsubmit: async (ev) => {
    ev.preventDefault(); said.hidden = true; save.disabled = true; save.textContent = 'Saving...';
    try { await api('/api/vault/set', { name: name.value, value: val.value, type: kind.value, bound: server.hidden ? '' : bound.value }); toast(name.value + ' is saved.'); reload(); }
    catch (e) { said.textContent = e.message; said.hidden = false; save.disabled = false; save.textContent = 'Save'; }        // what was typed stays
  } }, h('h3', null, 'Save a key or secret'), h('label', null, 'Name', name), h('label', null, 'Kind', kind), server, h('label', null, 'Value', val), said, h('div', { class: 'acts' }, save)));

  body.append(h('h2', null, 'Saved'));
  if (!d.items.length) body.append(h('p', { class: 'muted' }, 'Nothing is saved here yet.'));
  const mini = (label, onclick, title) => h('button', { class: 'mini', type: 'button', title, onclick }, label);
  for (const i of d.items) {
    body.append(h('div', { class: 'card vt-item' },
      h('div', null, h('b', null, i.name), h('div', { class: 'sub' }, [VT_KIND[i.type] || i.type, i.bound && 'only for ' + i.bound, 'saved ' + day(i.updated), i.last_used ? 'last used ' + day(i.last_used) : 'not used yet', i.archived && 'turned off'].filter(Boolean).join(', '))),
      i.type === 'mcp_oauth' ? mini('Check sign-in', () => act('/api/vault/validate', { name: i.name })) : null,
      mini('Replace', async () => { const v = await mgAsk('Replace ' + i.name, 'New value', '', 'Replace', 4096, { type: 'password' }); if (v) act('/api/vault/rotate', { name: i.name, value: v }, i.name + ' is replaced.'); }),
      mini(i.archived ? 'Turn on' : 'Turn off', () => act('/api/vault/archive', { name: i.name, archived: !i.archived }, i.name + (i.archived ? ' can be used again.' : ' is kept but not used.')), i.archived ? 'Axon may use it again' : 'Keep it, but do not use it'),
      mini('Delete', async () => { if (await mgConfirm('Delete ' + i.name + '?', 'The value is deleted from this computer. Whatever uses it stops working until you add it again.', 'Delete', true)) act('/api/vault/delete', { name: i.name }, i.name + ' is deleted.'); })));
  }
}
