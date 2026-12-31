// Axon in Chrome: the small pieces every page of the extension is built from: h() makes an element, icon() a line drawing.
'use strict';
const AxonIcons = {
  plus: 'M12 5v14M5 12h14', close: 'M6 6l12 12M18 6L6 18', back: 'M15 5l-7 7 7 7', next: 'M9 5l7 7-7 7', down: 'M6 9.5l6 6 6-6', check: 'M5 12.5l4.5 4.5L19 7.5',
  compose: 'M12 20h8M16.2 4.2a2.1 2.1 0 0 1 3 3L8 18.5l-4 1 1-4z', clock: 'M12 7.5V12l3 2 c:12,12,8.5', more: 'M5.5 12h.01M12 12h.01M18.5 12h.01',
  search: 'M20 20l-4.2-4.2 c:11,11,6.5', send: 'M12 19V5.5M6 11.5l6-6 6 6', stop: 'r:8,8,8,8,1.5', pause: 'M9.5 7v10M14.5 7v10',
  mic: 'r:9,3.5,6,10.5,3 M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.5', clip: 'M19.5 11.8l-7.7 7.7a4.8 4.8 0 0 1-6.8-6.8l8-8a3.2 3.2 0 0 1 4.5 4.5l-7.9 7.9a1.6 1.6 0 0 1-2.3-2.3l7.2-7.2',
  camera: 'M4 8.5h3.2L9 6h6l1.8 2.5H20V18.5H4z c:12,13.2,3', select: 'M4 7V4.5h2.5M17.5 4.5H20V7M20 17v2.5h-2.5M6.5 19.5H4V17M8 9h8M12 9v6.5',
  bolt: 'M13 3L5.5 13.5h5.5L10 21l8-11h-5.5z', calendar: 'r:4,5.5,16,14.5,2.5 M4 10h16M8.5 3.5v4M15.5 3.5v4', record: 'c:12,12,8 c:12,12,2.5',
  plug: 'M9 3.5V8M15 3.5V8M6.5 8h11v3a5.5 5.5 0 0 1-11 0zM12 16.5v4', model: 'M12 3.5l7.5 4.2v8.6L12 20.5l-7.5-4.2V7.7zM4.5 7.7L12 12l7.5-4.3M12 12v8.5',
  key: 'M10.8 12.2L19 4M16 7l2.5 2.5 c:8,15,4', shield: 'M12 3.5l7 2.7v5c0 4.2-2.8 7.5-7 9.3-4.2-1.8-7-5.1-7-9.3v-5z',
  globe: 'M3.5 12h17M12 3.5c2.5 2.5 3.7 5.3 3.7 8.5S14.5 18 12 20.5C9.5 18 8.3 15.2 8.3 12S9.5 6 12 3.5z c:12,12,8.5', person: 'M5 19.5c1-3.3 3.6-5 7-5s6 1.7 7 5 c:12,8,3.7',
  memory: 'M6.5 4h11v16L12 16.3 6.5 20z', chart: 'M5.5 19.5v-7M12 19.5v-14M18.5 19.5v-10', bell: 'M6.5 16.5v-5.3a5.5 5.5 0 0 1 11 0v5.3l1.5 1.5H5zM10.5 20.5h3',
  sliders: 'M4 7.5h8M17.5 7.5H20M4 16.5h2.5M12 16.5h8 c:14.7,7.5,2.5 c:9.2,16.5,2.5', eye: 'M3 12s3.3-6 9-6 9 6 9 6-3.3 6-9 6-9-6-9-6z c:12,12,2.5',
  list: 'M9 6.5h11M9 12h11M9 17.5h11M4.5 6.5h.01M4.5 12h.01M4.5 17.5h.01', link: 'M10.2 13.8a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1.2 1.2M13.8 10.2a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1.2-1.2',
  refresh: 'M19.5 11A7.7 7.7 0 0 0 6 7.2L4.5 9M4.5 4.5V9H9M4.5 13A7.7 7.7 0 0 0 18 16.8l1.5-1.8M19.5 19.5V15H15', trash: 'M5 7h14M9.5 7V4.5h5V7M7 7l.8 12.5h8.4L17 7',
  download: 'M12 4.5V15M7.5 11l4.5 4.5 4.5-4.5M5 19.5h14', copy: 'r:9,9,11,11,2.5 M15 5.5V4H4v11h1.5', look: 'M12 3.5v17M12 7l5 2M12 11l7.5 1.5M12 15l6 1 c:12,12,8.5',
  table: 'r:4,5,16,14,2.5 M4 10h16M4 14.5h16M10 5v14', form: 'r:5,3.5,14,17,2.5 M8.5 8.5h7M8.5 12.5h7M8.5 16.5h3.5', alert: 'M12 4.5l8.5 15h-17zM12 10v4M12 16.7h.01', summary: 'M5 6.5h14M5 11h14M5 15.5h8',
  panels: 'r:4,4.5,7,15,2 r:13,4.5,7,15,2', help: 'M9.7 9.5a2.4 2.4 0 1 1 3.4 2.2c-.8.4-1.1.900-1.1 1.8M12 16.5h.01 c:12,12,8.5', out: 'M14 4.5h5.5V10M19.5 4.5L11 13M17 14v5.5H4.5V7H10', edit: 'M16.2 4.7a2.1 2.1 0 0 1 3 3L8.5 18.5l-4 1 1-4z',
  file: 'M13.5 3.5H7a1.5 1.5 0 0 0-1.5 1.5v14A1.5 1.5 0 0 0 7 20.5h10a1.5 1.5 0 0 0 1.5-1.5V8.5zM13.5 3.5v5h5', chat: 'M20 11.7a7.5 7.5 0 0 1-11 6.6L4 19.5l1.2-4.7A7.5 7.5 0 1 1 20 11.7z', puzzle: 'M9.5 5.5a2 2 0 0 1 4 0V7H18v4.5h-1.2a2 2 0 0 0 0 4H18V20h-4.5v-1.2a2 2 0 0 0-4 0V20H5v-4.5h1.2a2 2 0 0 0 0-4H5V7h4.5z',
};
function icon(name, size) {
  const NS = 'http://www.w3.org/2000/svg', svg = document.createElementNS(NS, 'svg');
  const set = (n, o) => { for (const k in o) n.setAttribute(k, o[k]); return n; };
  set(svg, { viewBox: '0 0 24 24', width: size || 18, height: size || 18, fill: 'none', stroke: 'currentColor', 'stroke-width': name === 'more' ? 2.6 : 1.7, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true', class: 'ico' });
  for (const part of (AxonIcons[name] || '').match(/[cr]:[\d.,]+|M[^cr:]*(?:[cr](?!:)[^cr:]*)*/g) || []) {
    const n = part.slice(2).split(',');
    svg.appendChild(part[0] === 'M' ? set(document.createElementNS(NS, 'path'), { d: part.trim() })
      : part[0] === 'c' ? set(document.createElementNS(NS, 'circle'), { cx: n[0], cy: n[1], r: n[2] })
        : set(document.createElementNS(NS, 'rect'), { x: n[0], y: n[1], width: n[2], height: n[3], rx: n[4], ...(name === 'stop' ? { fill: 'currentColor' } : {}) }));
  }
  return svg;
}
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
// A button with a drawing: iconBtn('close', 'Close', fn). `text`: words beside it, else the label is only spoken.
function iconBtn(name, label, click, cls, text) {
  const b = h('button', cls || 'icon', null, { type: 'button', title: text ? null : label, 'aria-label': text ? null : label, on: click ? { click } : null });
  b.append(icon(name, cls && /\bsm\b/.test(cls) ? 16 : 18));
  if (text) b.append(h('span', null, text));
  return b;
}
for (const b of document.querySelectorAll('[data-icon]')) b.prepend(icon(b.dataset.icon));
try { chrome.storage.local.get('look', (v) => { if (v && v.look) document.documentElement.dataset.theme = v.look; }); } catch (e) { /* the look of the computer */ }
