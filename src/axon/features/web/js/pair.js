(() => {
"use strict";
const $ = (id) => document.getElementById(id);
const code = $('code'), name = $('name'), form = $('pair'), go = form.querySelector('.go'), say = $('say');
// The code is behind the # of the link. It leaves the address bar at once, so it is not kept in the history.
const signedOut = location.hash === '#signed-out';
const fromLink = /^#([A-Za-z0-9]{6,16})$/.exec(location.hash);
if (location.hash) history.replaceState(null, '', location.pathname);
if (fromLink) code.value = fromLink[1].toUpperCase();
if (signedOut) { document.querySelector('h1').textContent = 'This phone is signed out'; }
const ua = navigator.userAgent;
name.value = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1) ? 'iPad' : /Android/.test(ua) ? 'Android phone' : 'Phone';
const tell = (text, bad) => { say.textContent = text; say.className = bad ? 'bad' : ''; };
const post = async (path, body) => {
  let r; try { r = await fetch(path, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }); }
  catch (e) { throw Object.assign(new Error('Could not reach the computer. Check that this phone is on the same network and that phone access is still on there.'), { offline: true }); }
  let d = {}; try { d = await r.json(); } catch (e) { /* an answer without a body */ }
  if (!r.ok) throw new Error(d.error || 'That did not work. Make a new code on the computer and try again.');
  return d;
};
const again = (text) => { $('match').hidden = true; form.hidden = false; go.disabled = false; code.value = ''; tell(text, true); };
const wait = async (ticket, until) => {
  let d;
  try { d = await post('/pair/wait', { ticket }); }
  catch (e) { if (!e.offline || Date.now() > until) return again(e.message); tell(e.message, true); return setTimeout(() => wait(ticket, until), 2000); }
  if (d.state === 'waiting') { tell('Waiting for the computer...'); return setTimeout(() => wait(ticket, until), 1000); }
  if (d.state === 'allowed') {
    try { localStorage.setItem('axon-page-key', d.key); }
    catch (e) { return again('This browser does not let the page keep its sign-in. Turn private browsing off, then pair with a new code.'); }
    tell('Paired. Opening Axon...'); location.replace('/'); return;
  }
  again(d.state === 'denied' ? 'The computer said no, so this phone was not paired.' : 'Nobody answered on the computer in time. Make a new code there and try again.');
};
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!code.value.trim()) { tell('Type the code from the computer first.', true); code.focus(); return; }
  go.disabled = true; tell('Checking the code...');
  try {
    const d = await post('/pair/start', { code: code.value, name: name.value });
    form.hidden = true; code.value = ''; $('digits').textContent = d.digits.slice(0, 3) + ' ' + d.digits.slice(3); $('match').hidden = false;
    wait(d.ticket, Date.now() + d.expires_in * 1000);
  } catch (err) { go.disabled = false; tell(err.message, true); }
});
})();
