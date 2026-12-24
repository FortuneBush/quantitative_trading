// 小工具：建节点（外来文字一律作为文本节点）、格式化、取数、图表。
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') for (const [n, x] of Object.entries(v)) n.startsWith('--') ? el.style.setProperty(n, x) : el.style[n] = x;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v === 'boolean') el[k] = v;
    else el.setAttribute(k, v);
  }
  el.append(...kids.flat(Infinity).filter(x => x != null && x !== false));
  return el;
}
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
// 图表提示框的内容是按 HTML 写进去的：凡是来自后端或外部的文字（股票名、行业名）都先过这一道
export const esc = s => String(s ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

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
export const rgb = c => { const m = c.replace('#', ''); return [0, 2, 4].map(i => parseInt(m.slice(i, i + 2), 16)); };
export const mix = (a, b, t) => { const x = rgb(a), y = rgb(b); return 'rgb(' + x.map((v, i) => Math.round(v + (y[i] - v) * t)).join(',') + ')'; };
export const heatColor = t => t < 50 ? mix(css('cold'), css('mid'), t / 50) : mix(css('mid'), css('hot'), (t - 50) / 50);
const live = new Set();
// 刚进入页面的两秒内才播放入场动画；之后的实时刷新直接换数据
export const fresh = { on: false };
export function countUp(el, to, format) {
  el.textContent = format(to); if (!fresh.on || matchMedia('(prefers-reduced-motion: reduce)').matches) return el;
  const from = performance.now(); requestAnimationFrame(function step(t) { const k = Math.min(1, Math.max(0, (t - from) / 1400)); el.textContent = format(to * (1 - (1 - k) ** 4)); if (k < 1) requestAnimationFrame(step); });
  return el;
}
// ready(inst)：图表实例建好后调用一次，用来挂点击等事件
export function chart(height, build, ready) {
  const el = h('div', { class: 'chart', style: { height: height + 'px' } });
  let inst = null;
  const item = { el, draw() { if (!el.isConnected) return; if (!inst) { inst = echarts.init(el, null, { renderer: 'canvas' }); ready?.(inst); } inst.setOption(build(), true); },
    resize() { inst?.resize(); }, drop() { inst?.dispose(); inst = null; live.delete(item); obs.disconnect(); }, get inst() { return inst; } };
  const obs = new ResizeObserver(() => { if (!el.isConnected) return; inst ? inst.resize() : item.draw(); });
  obs.observe(el); live.add(item); el.chart = item;
  return el;
}
export const sweepCharts = () => live.forEach(c => { if (!c.el.isConnected) c.drop(); });
export const base = (o = {}) => ({
  animation: fresh.on, animationDuration: 1300, animationEasing: 'cubicOut', animationDurationUpdate: 0, textStyle: { fontFamily: css('text') }, grid: { left: 4, right: 30, top: 14, bottom: 4, containLabel: true, ...o.grid },
  tooltip: { trigger: 'axis', backgroundColor: css('sheet'), borderWidth: 0, padding: [10, 14], extraCssText: 'border-radius:10px;box-shadow:0 14px 40px #0008', textStyle: { color: css('ink'), fontSize: 14 }, axisPointer: { lineStyle: { color: css('ink-3') }, type: 'line' }, ...o.tooltip } });
export const axisX = (data, o = {}) => ({ type: 'category', data, boundaryGap: false, axisLine: { lineStyle: { color: css('rule') } }, axisTick: { show: false }, axisLabel: { color: css('ink-3'), fontSize: 13, hideOverlap: true, ...o.label }, ...o.axis });
export const axisY = (o = {}) => ({ type: 'value', scale: true, axisLabel: { color: css('ink-3'), fontSize: 13, ...o.label }, splitLine: { lineStyle: { color: css('rule-2') } }, ...o.axis });
export const lineColors = () => ({ '策略': css('accent'), '模拟盘': css('accent'), '股池等权': css('blue'), '沪深300': css('rose'), '中证1000': css('cyan'), '中证全指': css('mid') });
