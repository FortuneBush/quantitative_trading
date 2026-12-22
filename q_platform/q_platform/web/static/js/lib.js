// 小工具：建节点（外来文字一律作为文本节点）、格式化、取数、图表。
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') Object.assign(el.style, v);
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v === 'boolean') el[k] = v;
    else el.setAttribute(k, v);
  }
  el.append(...kids.flat(Infinity).filter(x => x != null && x !== false));
  return el;
}
export const svgIcon = path => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); s.setAttribute('viewBox', '0 0 20 20'); s.setAttribute('aria-hidden', 'true');
  const p = document.createElementNS(s.namespaceURI, 'path'); p.setAttribute('d', path); s.append(p); return s; };

// ---- 格式 ----
const ok = x => x != null && Number.isFinite(x);
export const pct = (x, d = 2, sign = true) => !ok(x) ? '—' : (Math.abs(x * 100) < .5 / 10 ** d ? '' : sign && x > 0 ? '+' : x < 0 ? '−' : '') + Math.abs(x * 100).toFixed(d) + '%';
export const num = (x, d = 0) => !ok(x) ? '—' : (x < 0 && Math.abs(x) >= .5 / 10 ** d ? '−' : '') + Math.abs(x).toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d });
export const wan = x => !ok(x) ? '—' : Math.abs(x) >= 1e8 ? num(x / 1e8, 2) + ' 亿' : Math.abs(x) >= 1e4 ? num(x / 1e4, 1) + ' 万' : num(x);
export const dir = x => !ok(x) || Math.abs(x) < 1e-9 ? '' : x > 0 ? 'up' : 'down';
export const move = (x, d = 2) => h('span', { class: 'num ' + dir(x) }, pct(x, d));
export const md = s => s ? s.slice(5, 10) : '—';
export const clock = s => s ? s.slice(11, 16) : '—';
export const stage = t => t < 20 ? '冰点' : t < 40 ? '低迷' : t < 60 ? '平稳' : t < 80 ? '活跃' : '亢奋';
export const stock = s => h('span', {}, s.name, h('span', { class: 'code' }, s.symbol));

// ---- 取数 ----
export async function get(path) {
  const r = await fetch(path, { headers: { Accept: 'application/json' } });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.error || '服务器返回 ' + r.status);
  return body;
}
export async function post(path, value) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.error || '服务器返回 ' + r.status);
  return body;
}

// ---- 版块 ----
export const sheet = (span, title, meta, ...body) => h('section', { class: 'sheet ' + span }, h('header', {}, h('h2', {}, title), ...[meta].flat().map(m => m instanceof Node ? m : m ? h('span', { class: 'meta' }, m) : null)), ...body);
export const empty = text => h('p', { class: 'empty' }, text);
export const stats = items => h('div', { class: 'stats' }, items.filter(Boolean).map(([label, value, note, cls]) => h('div', {}, h('span', {}, label), h('b', { class: cls || '' }, value), note ? h('small', {}, note) : null)));
export function segmented(options, value, change) {
  const box = h('div', { class: 'seg', role: 'group' }, options.map(([k, label]) => h('button', { type: 'button', 'aria-pressed': String(k === value), onclick: e => {
    [...box.children].forEach(b => b.setAttribute('aria-pressed', String(b === e.currentTarget))); change(k); } }, label)));
  return box;
}
// 可排序表格。columns: {key, label, right, value(行)->排序值, cell(行)->内容}
export function table(columns, rows, { sort, pick, selected, cls } = {}) {
  let by = sort?.[0], desc = sort?.[1] !== 'asc';
  const head = h('tr'), body = h('tbody'), chosen = { key: selected };
  const val = (c, r) => (c.value ? c.value(r) : r[c.key]);
  const draw = () => {
    const c = columns.find(x => x.key === by);
    const list = c ? [...rows].sort((a, b) => { const x = val(c, a), y = val(c, b); if (x == null) return 1; if (y == null) return -1; return (typeof x === 'string' ? x.localeCompare(y, 'zh') : x - y) * (desc ? -1 : 1); }) : rows;
    head.replaceChildren(...columns.map(x => h('th', { class: x.right ? 'r' : '', 'aria-sort': x.key === by ? (desc ? 'descending' : 'ascending') : null },
      x.fixed ? x.label : h('button', { type: 'button', onclick: () => { if (by === x.key) desc = !desc; else { by = x.key; desc = true; } draw(); } }, x.label + (x.key === by ? (desc ? ' ↓' : ' ↑') : '')))));
    body.replaceChildren(...list.map(r => { const tr = h('tr', { class: pick ? 'pick' : '', tabindex: pick ? 0 : null, 'aria-selected': pick ? String(pick.key(r) === chosen.key) : null }, columns.map(x => h('td', { class: x.right ? 'r' : '' }, x.cell ? x.cell(r) : r[x.key] ?? '—')));
      if (pick) { const go = () => { chosen.key = pick.key(r); draw(); pick.go(r); }; tr.onclick = go; tr.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } }; } return tr; }));
  };
  draw();
  return h('div', { class: 'scroll' }, h('table', { class: (pick ? 'picks ' : '') + (cls || '') }, h('thead', {}, head), body));
}

// ---- 图表 ----
export const css = name => getComputedStyle(document.documentElement).getPropertyValue('--' + name).trim();
const hex = c => { const m = c.replace('#', ''); return [0, 2, 4].map(i => parseInt(m.slice(i, i + 2), 16)); };
export const mix = (a, b, t) => { const x = hex(a), y = hex(b); return 'rgb(' + x.map((v, i) => Math.round(v + (y[i] - v) * t)).join(',') + ')'; };
export const heatColor = t => t < 50 ? mix(css('cold'), css('mid'), t / 50) : mix(css('mid'), css('hot'), (t - 50) / 50);
const live = new Set();
export function chart(height, build) {
  const el = h('div', { class: 'chart', style: { height: height + 'px' } });
  let inst = null;
  const item = { el, draw() { if (!el.isConnected) return; inst ||= echarts.init(el, null, { renderer: 'canvas' }); inst.setOption(build(), true); },
    resize() { inst?.resize(); }, drop() { inst?.dispose(); inst = null; live.delete(item); obs.disconnect(); }, get inst() { return inst; } };
  const obs = new ResizeObserver(() => { if (!el.isConnected) return; inst ? inst.resize() : item.draw(); });
  obs.observe(el); live.add(item); el.chart = item;
  return el;
}
export const redrawCharts = () => live.forEach(c => c.draw());
export const sweepCharts = () => live.forEach(c => { if (!c.el.isConnected) c.drop(); });
export const base = (o = {}) => ({
  animation: false, textStyle: { fontFamily: css('num') + ',' + css('text') }, grid: { left: 4, right: 30, top: 14, bottom: 4, containLabel: true, ...o.grid },
  tooltip: { trigger: 'axis', backgroundColor: css('sheet'), borderColor: css('rule'), textStyle: { color: css('ink'), fontSize: 13 }, axisPointer: { lineStyle: { color: css('ink-3') }, type: 'line' }, ...o.tooltip } });
export const axisX = (data, o = {}) => ({ type: 'category', data, boundaryGap: false, axisLine: { lineStyle: { color: css('rule') } }, axisTick: { show: false }, axisLabel: { color: css('ink-3'), fontSize: 12, hideOverlap: true, ...o.label }, ...o.axis });
export const axisY = (o = {}) => ({ type: 'value', scale: true, axisLabel: { color: css('ink-3'), fontSize: 12, ...o.label }, splitLine: { lineStyle: { color: css('rule-2') } }, ...o.axis });
export const lineColors = () => ({ '策略': css('indigo'), '模拟盘': css('indigo'), '股池等权': css('hot'), '沪深300': css('violet'), '中证1000': css('down'), '中证全指': css('ink-3') });
