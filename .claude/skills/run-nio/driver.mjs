#!/usr/bin/env node
// Browser-Treiber fuer die Apollo-UI (frontend/, Port 4001) ohne npm-Abhaengigkeiten.
// Startet ein headless Chrome mit eigenem Profil und steuert es ueber das
// DevTools-Protokoll (Node 22+: eingebautes WebSocket und fetch).
//
// Befehle kommen zeilenweise auf stdin (Heredoc oder tmux), eine Zeile = ein Befehl:
//   nav <url>               Seite laden und auf load warten
//   wait-text <text>        bis <text> im body.innerText steht (Timeout 30 s)
//   wait-sel <css>          bis ein Element zum Selektor existiert
//   click <sel>             Element per Maus-Event in der Mitte anklicken
//                           <sel> = CSS-Selektor oder text=<sichtbarer Text>, z. B. click text=Add widget
//   type <css> <text>       Feld anklicken und Text einfuegen (Input.insertText)
//   press <Taste>           Enter | Tab | Escape
//   eval <js>               Ausdruck im Seitenkontext auswerten, JSON ausgeben
//   text                    body.innerText (gekuerzt auf 2000 Zeichen)
//   shot [name]             Screenshot nach $NIO_SHOTS/<name>.png (Default /tmp/nio-shots)
//   size <w> <h>            Viewport setzen (Default 1440x900)
//   sleep [ms]              warten (Default 500), z. B. bis eine Slide-in-Animation steht
//   errors                  gesammelte Konsolenfehler und Exceptions ausgeben
//   quit                    Chrome beenden
// Exit-Code 1, sobald ein Befehl fehlschlaegt.

import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const CHROME = process.env.NIO_CHROME ?? '/usr/bin/google-chrome';
const SHOTS = process.env.NIO_SHOTS ?? '/tmp/nio-shots';
const PORT = Number(process.env.NIO_CDP_PORT ?? 9333);
const TIMEOUT_MS = 30_000;

const profile = mkdtempSync(join(tmpdir(), 'nio-chrome-'));
const chrome = spawn(CHROME, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`, '--window-size=1440,900', 'about:blank',
], { stdio: ['ignore', 'ignore', 'pipe'] });
chrome.stderr.on('data', () => {});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, what) {
  const end = Date.now() + TIMEOUT_MS;
  for (;;) {
    const v = await fn().catch(() => undefined);
    if (v) return v;
    if (Date.now() > end) throw new Error(`Timeout: ${what}`);
    await sleep(200);
  }
}

const target = await until(async () => {
  const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
  return list.find((t) => t.type === 'page');
}, 'Chrome-DevTools-Port');

const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
let seq = 0;
const pending = new Map();
let waiters = [];
const errors = [];
ws.onmessage = (m) => {
  const msg = JSON.parse(m.data);
  if (msg.id && pending.has(msg.id)) {
    const { res, rej } = pending.get(msg.id);
    pending.delete(msg.id);
    msg.error ? rej(new Error(msg.error.message)) : res(msg.result);
    return;
  }
  if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
    errors.push('console: ' + msg.params.args.map((a) => a.value ?? a.description).join(' '));
  }
  if (msg.method === 'Runtime.exceptionThrown') {
    const d = msg.params.exceptionDetails;
    errors.push('exception: ' + (d.exception?.description ?? d.text));
  }
  const hit = waiters.filter((w) => w.method === msg.method);
  waiters = waiters.filter((w) => w.method !== msg.method);
  for (const w of hit) w.res(msg.params);
};
const send = (method, params = {}) => new Promise((res, rej) => {
  const id = ++seq;
  pending.set(id, { res, rej });
  ws.send(JSON.stringify({ id, method, params }));
});
const once = (method) => new Promise((res) => waiters.push({ method, res }));
async function evaluate(expression) {
  const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description ?? r.exceptionDetails.text);
  return r.result.value;
}
// Selektor: CSS, oder `text=<Text>` fuer das kleinste sichtbare Element (Button/Link bevorzugt) mit diesem Text.
const FIND = `(sel) => {
  if (!sel.startsWith('text=')) return document.querySelector(sel);
  const want = sel.slice(5);
  const hits = [...document.querySelectorAll('button,a,[role=button],[role=tab],*')]
    .filter((e) => e.innerText?.includes(want) && e.getBoundingClientRect().width > 0);
  return hits.find((e) => e.matches('button,a,[role=button],[role=tab]')) ?? hits.at(-1) ?? null;
}`;
function center(sel) {
  return until(() => evaluate(`(() => { const e = (${FIND})(${JSON.stringify(sel)});
    if (!e) return null; e.scrollIntoView({block:'center'}); const r = e.getBoundingClientRect();
    return r.width && r.height ? {x: r.x + r.width/2, y: r.y + r.height/2} : null; })()`), `Element ${sel}`);
}
async function mouseClick({ x, y }) {
  for (const type of ['mousePressed', 'mouseReleased']) {
    await send('Input.dispatchMouseEvent', { type, x, y, button: 'left', clickCount: 1 });
  }
}
const KEYS = { Enter: [13, '\r'], Tab: [9, ''], Escape: [27, ''] };

await send('Page.enable');
await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
mkdirSync(SHOTS, { recursive: true });

const commands = {
  async nav(url) { const loaded = once('Page.loadEventFired'); await send('Page.navigate', { url }); await loaded; return url; },
  async 'wait-text'(text) { await until(() => evaluate(`document.body?.innerText.includes(${JSON.stringify(text)})`), `Text "${text}"`); return 'ok'; },
  async 'wait-sel'(sel) { await until(() => evaluate(`!!(${FIND})(${JSON.stringify(sel)})`), `Selektor ${sel}`); return 'ok'; },
  async click(sel) { await mouseClick(await center(sel)); return 'ok'; },
  async type(rest) {
    const [sel, ...words] = rest.split(' ');
    await mouseClick(await center(sel));
    await send('Input.insertText', { text: words.join(' ') });
    return 'ok';
  },
  async press(key) {
    if (!KEYS[key]) throw new Error(`Unbekannte Taste ${key}`);
    const [code, text] = KEYS[key];
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key, windowsVirtualKeyCode: code, text });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key, windowsVirtualKeyCode: code });
    return 'ok';
  },
  async eval(js) { return JSON.stringify(await evaluate(js)); },
  async text() { return (await evaluate('document.body.innerText')).slice(0, 2000); },
  async shot(name = `shot-${Date.now()}`) {
    const { data } = await send('Page.captureScreenshot', { format: 'png' });
    const file = join(SHOTS, `${name}.png`);
    writeFileSync(file, Buffer.from(data, 'base64'));
    return file;
  },
  async size(rest) {
    const [w, h] = rest.split(' ').map(Number);
    await send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 1, mobile: false });
    return `${w}x${h}`;
  },
  async sleep(ms) { await sleep(Number(ms ?? 500)); return 'ok'; },
  async errors() { return errors.length ? errors.join('\n') : '(keine)'; },
};

function shutdown(code) {
  try { ws.close(); } catch {}
  chrome.kill('SIGTERM');
  setTimeout(() => { rmSync(profile, { recursive: true, force: true }); process.exit(code); }, 300);
}

let failed = false;
console.log('ready');
for await (const line of createInterface({ input: process.stdin })) {
  const trimmed = line.trim();
  if (!trimmed || trimmed.startsWith('#')) continue;
  const space = trimmed.indexOf(' ');
  const cmd = space < 0 ? trimmed : trimmed.slice(0, space);
  const arg = space < 0 ? undefined : trimmed.slice(space + 1);
  if (cmd === 'quit') break;
  try {
    if (!commands[cmd]) throw new Error(`Unbekannter Befehl ${cmd}`);
    console.log(`> ${trimmed}\n${await commands[cmd](arg)}`);
  } catch (err) {
    failed = true;
    console.log(`> ${trimmed}\nFEHLER: ${err.message}`);
  }
}
shutdown(failed ? 1 : 0);
