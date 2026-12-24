// Starts one private Chrome for the browser tests and relays DevTools commands to it.
//   node driver.mjs <chrome binary> <extension folder> <temporary folder>
// One JSON object per line on stdin: {id, method, params, session}. One per line on stdout: {id, result} or
// {id, error}, after a first {ready, product} (or {fatal}). When stdin closes, only the Chrome started here is closed.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';

const [bin, ext, tmp] = process.argv.slice(2);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const out = (o) => process.stdout.write(JSON.stringify(o) + '\n');
const profile = path.join(tmp, 'profile');
// Files go to the temporary folder too, never to the Downloads folder of the account.
fs.mkdirSync(path.join(profile, 'Default'), { recursive: true });
fs.writeFileSync(path.join(profile, 'Default', 'Preferences'), JSON.stringify({
  download: { default_directory: path.join(tmp, 'downloads'), prompt_for_download: false }, savefile: { default_directory: path.join(tmp, 'downloads') },
}));
fs.mkdirSync(path.join(tmp, 'downloads'), { recursive: true });

const chrome = spawn(bin, [
  '--user-data-dir=' + profile, '--remote-debugging-port=0', '--headless=new', '--no-first-run', '--no-default-browser-check',
  '--use-mock-keychain', '--password-store=basic', '--disable-sync', '--disable-background-networking', '--disable-component-update',
  '--window-size=1100,800', '--load-extension=' + ext, '--disable-extensions-except=' + ext, 'about:blank',
], { stdio: ['ignore', 'ignore', 'pipe'], env: { ...process.env, HOME: tmp } });
let err = '';
chrome.stderr.on('data', (d) => { err = (err + d).slice(-4000); });

let closing = false;
async function shut(code) {
  if (closing) return;
  closing = true;
  try { await Promise.race([send('Browser.close'), sleep(3000)]); } catch (e) { /* already gone */ }
  for (let i = 0; i < 80 && chrome.exitCode === null; i++) await sleep(100);      // killed too early it leaves its helpers behind
  if (chrome.exitCode === null) chrome.kill('SIGKILL');
  process.exit(code);
}
chrome.on('exit', () => { if (!closing) { out({ fatal: 'Chrome ended: ' + err.slice(-600) }); process.exit(1); } });

const portFile = path.join(profile, 'DevToolsActivePort');
// On a busy computer the file can be there before its text is: wait for both lines.
const ports = () => { try { return /^(\d+)\n(\S+)/.exec(fs.readFileSync(portFile, 'utf8')); } catch (e) { return null; } };
for (let i = 0; i < 600 && !ports(); i++) await sleep(100);
if (!ports()) { out({ fatal: 'Chrome did not open its DevTools port. ' + err.slice(-600) }); await shut(1); }
const [, port, wsPath] = ports();
const ws = new WebSocket('ws://127.0.0.1:' + port + wsPath);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('no DevTools connection')); });
let seq = 0;
const waiting = new Map();
ws.onmessage = (m) => {
  const d = JSON.parse(m.data);
  const w = d.id && waiting.get(d.id);
  if (!w) return;                       // events are not used by the tests
  waiting.delete(d.id);
  w(d);
};
function sendRaw(method, params, sessionId) {
  return new Promise((res) => { const id = ++seq; waiting.set(id, res); ws.send(JSON.stringify({ id, method, params: params || {}, sessionId })); });
}
async function send(method, params, sessionId) {
  const d = await sendRaw(method, params, sessionId);
  if (d.error) throw new Error(d.error.message);
  return d.result;
}

out({ ready: true, product: (await send('Browser.getVersion')).product });
const rl = readline.createInterface({ input: process.stdin });
rl.on('line', async (line) => {
  let q;
  try { q = JSON.parse(line); } catch (e) { return; }
  const d = await sendRaw(q.method, q.params, q.session || undefined);
  out(d.error ? { id: q.id, error: d.error.message } : { id: q.id, result: d.result });
});
rl.on('close', () => shut(0));
