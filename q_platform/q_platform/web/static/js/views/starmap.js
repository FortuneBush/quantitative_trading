// 星图：全市场的色块图。每只股票一块，按申万行业分组铺满整屏；面积是流通市值（可换成交额、等大），颜色是涨跌幅（可换近 5 / 20 / 60 日、今年以来、换手率）。
// 左边选范围（板块、指数成分）、高亮自选股或指定的股票、只看一个行业；下面点时间复盘当时的盘面。滚轮缩放、拖动平移，双击色块打开行情页。
// 数据：/api/atlas 的 stocks（见 sentiment/atlas.py），复盘是 /api/replay（见 sentiment/replay.py），成交额和上一日同一时刻比用 /api/pulse。
// 色块是自己在画布上排、自己画的：五千多块交给图表库，复盘换一次颜色要零点几秒，也没法缩放。#/stars/scatter 是同一份数据的散点版（stars.js）。
import { h, get, empty, pct, num, css, mix, dir, move, md } from '../lib.js';
import { yi, quoteDay } from '../parts.js';
import scatter from './stars.js';

const MARKS = ['09:30', '10:00', '10:30', '11:00', '11:30', '13:30', '14:00', '14:30', '15:00'];
const COLORS = [['pct', '涨跌幅', .04], ['ret5', '近 5 日涨跌', .08], ['ret20', '近 20 日涨跌', .2], ['ret60', '近 60 日涨跌', .4], ['ytd', '今年以来', .6], ['turn', '换手率', .1]];      // 第三项：颜色打满的幅度
const AREAS = [['cap', '流通市值'], ['amount', '成交额'], ['equal', '等大（看家数）']];
const BOARD = { sh: [0, 3], sz: [1, 2], main: [0, 1], chinext: [2], star: [3] };       // atlas.py 的 BOARDS：0 沪市主板、1 深市主板、2 创业板、3 科创板
const HEAD = 18, STEPS = 32;
const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
const minuteOf = t => { const m = +t.slice(0, 2) * 60 + +t.slice(3, 5); return m <= 570 ? 0 : m <= 690 ? m - 570 : m < 780 ? 120 : m <= 900 ? m - 660 : 240; };       // 交易日里的第几分钟，午休不算
const quoteUrl = c => `https://quote.eastmoney.com/${c[0] === '6' ? 'sh' : 'sz'}${c}.html`;
// 方块树图的排法（squarify）：vals 从大到小，依次沿短边排成一条条，尽量让每块接近正方形。返回和 vals 同序的 [x, y, w, h]
function squarify(vals, x, y, w, h) {
  const n = vals.length, out = new Array(n); let total = 0; for (const v of vals) total += v;
  if (!(total > 0) || w <= 0 || h <= 0) return out.fill([x, y, 0, 0]);
  const unit = w * h / total;
  for (let i = 0; i < n;) {
    const short = Math.min(w, h); let j = i, sum = 0, worst = Infinity, hi = 0, lo = Infinity;
    for (; j < n; j++) { const v = vals[j] * unit, t = sum + v, a = Math.max(hi, v), b = Math.min(lo, v), bad = Math.max(short * short * a / (t * t), t * t / (short * short * b)); if (j > i && bad > worst) break; worst = bad; sum = t; hi = a; lo = b; }
    const thick = short > 0 ? sum / short : 0; let off = 0;
    for (let k = i; k < j; k++) { const len = thick > 0 ? vals[k] * unit / thick : 0; out[k] = w >= h ? [x, y + off, thick, len] : [x + off, y, len, thick]; off += len; }
    if (w >= h) { x += thick; w -= thick; } else { y += thick; h -= thick; }
    i = j;
  }
  return out;
}

export default async function (root, ctx) {
  if (ctx.args?.[0] === 'scatter') return scatter(root, { ...ctx, args: ctx.args.slice(1) });
  const page = h('div', { class: 'starmap' }); root.append(page);
  let a = await get('/api/atlas').catch(() => null);
  if (!a?.available) return page.append(h('h1', {}, '星图'), empty('实时采集还没有算出全市场的数据。服务器上的采集进程启动几分钟后这里就有内容。'));
  const small = innerWidth < 900, state = { scope: 'all', color: 'pct', area: 'cap', group: 'l2', focus: null, watch: false, words: '', replay: null, day: null, chosen: null };      // day：复盘条上选的那一天
  const C = Object.fromEntries(['ink', 'ink-2', 'ink-3', 'accent', 'calm', 'ground', 'up', 'down', 'hot', 'text'].map(k => [k, css(k)])), font = (px, bold) => `${bold ? '600 ' : ''}${px}px ${C.text}`;
  const ramp = to => Array.from({ length: STEPS + 1 }, (_, k) => mix(C.calm, to, (k / STEPS) ** .8)), fills = { up: ramp(C.up), down: ramp(C.down), hot: ramp(C.hot) };
  const canvas = h('canvas'), tip = h('div', { class: 'startip' }), g = canvas.getContext('2d');
  const map = h('div', { class: 'stars tiles', role: 'img', 'aria-label': '全市场个股的色块图：每块是一只股票，按行业分组，颜色是涨跌' }, canvas, tip);
  let S, R = { days: [] }, P = [], rp = null, mine = new Set(), W = 0, H = 0, L = null, hover = -1, over = null, raf = 0, playing = 0;
  const files = new Map(), view = { k: 1, x: 0, y: 0 };

  // ---- 数据 ----
  const prep = () => { const s = a.stocks; g.font = font(10); S = { s, n: s.symbol.length, at: new Map(s.symbol.map((c, i) => [c, i])), wide: Float32Array.from(s.name, t => g.measureText(t).width), mark: null, marked: 0 };
    if (state.focus && !(state.focus.level === 'l1' ? a.l1 : a.l2)[state.focus.id]) state.focus = null; if (state.chosen && !S.at.has(state.chosen)) state.chosen = null; if (!scopes().some(x => x[0] === state.scope)) state.scope = 'all'; };
  const scopes = () => [['all', '全部沪深'], ...(a.stocks.board ? [['sh', '上证'], ['sz', '深证'], ['main', '主板'], ['chinext', '创业板'], ['star', '科创板']] : []), ...(a.stocks.idx ? (a.indexes || []).map((name, k) => ['i' + k, name]) : [])];
  const inScope = i => state.scope === 'all' || (BOARD[state.scope] ? BOARD[state.scope].includes(S.s.board[i]) : (S.s.idx[i] >> +state.scope.slice(1) & 1) === 1);
  // 复盘：把那个时点的涨跌幅、成交额按代码对到现在这份名单上；没有那个时点就回到实时
  const bind = () => { rp = null; const r = state.replay, f = r && files.get(r.day), m = f?.marks[r.mark]; if (!m) { state.replay = null; return; }
    const pos = f.pos ||= new Map(f.symbols.map((c, i) => [c, i])); rp = { pct: S.s.symbol.map(c => m.pct[pos.get(c)] ?? null), amount: S.s.symbol.map(c => m.amount[pos.get(c)] ?? null) }; };
  const pctOf = i => rp ? rp.pct[i] : S.s.pct[i], amountOf = i => rp ? rp.amount[i] : S.s.amount[i];
  const turnOf = i => { const v = amountOf(i), c = S.s.cap[i]; return v > 0 && c > 0 ? v / c : null; };
  const colorOf = i => state.color === 'pct' ? pctOf(i) : state.color === 'turn' ? turnOf(i) : S.s[state.color]?.[i] ?? null;
  const areaOf = i => state.area === 'equal' ? 1 : state.area === 'amount' ? amountOf(i) || 0 : S.s.cap[i] || 0;
  const usable = k => k === 'pct' || k === 'turn' || (!state.replay && (a.stocks[k] || []).some(x => x != null));       // 复盘只有当时的涨跌和成交
  const full = () => COLORS.find(c => c[0] === state.color)[2], say = v => v == null ? '—' : state.color === 'turn' ? pct(v, 1, false) : pct(v, Math.abs(v) >= .1 ? 1 : 2);
  const tone = v => { if (v == null) return [C.calm, false]; const k = Math.round(Math.min(1, Math.abs(v) / full()) * STEPS); return [(state.color === 'turn' ? fills.hot : v >= 0 ? fills.up : fills.down)[k], k > 20]; };       // [底色, 字用深色]
  const remark = () => { const s = S.s, terms = state.words.toUpperCase().split(/[\s,，、;；]+/).filter(Boolean); S.mark = new Uint8Array(S.n); S.marked = 0;
    for (let i = 0; i < S.n; i++) if ((state.watch && mine.has(s.symbol[i])) || terms.some(t => s.symbol[i] === t || (/^\d{3,5}$/.test(t) ? s.symbol[i].startsWith(t) : t.length >= 2 && s.name[i].toUpperCase().includes(t)))) { S.mark[i] = 1; S.marked++; } };

  // ---- 排版：先排行业，再在每个行业里排个股；缩放时按放大后的尺寸重排，行业名的高度不跟着放大 ----
  const layout = () => { if (!W || !H) return; const s = S.s, f = state.focus, key = f ? 'l2' : state.group, names = key === 'l1' ? a.l1 : a.l2, buckets = new Map();
    for (let i = 0; i < S.n; i++) { if (!inScope(i) || (f && s[f.level][i] !== f.id)) continue; const v = areaOf(i); if (!(v > 0)) continue; const id = s[key][i]; let b = buckets.get(id); if (!b) buckets.set(id, b = { id, level: key, name: names[id] ?? '未分类', idx: [], total: 0 }); b.idx.push(i); b.total += v; }
    const groups = [...buckets.values()].sort((p, q) => q.total - p.total), rect = new Float32Array(S.n * 4), shown = [];
    squarify(groups.map(b => b.total), 0, 0, W * view.k, H * view.k).forEach((r, j) => { const b = groups[j]; [b.x, b.y, b.w, b.h] = r; b.head = b.w >= 46 && b.h >= 44 ? HEAD : 0;
      b.idx.sort(state.area === 'equal' ? (p, q) => (colorOf(q) ?? -9) - (colorOf(p) ?? -9) : (p, q) => areaOf(q) - areaOf(p));       // 等大时按颜色排，一眼看出涨的占多少
      squarify(b.idx.map(areaOf), b.x + 1, b.y + b.head + 1, Math.max(0, b.w - 2), Math.max(0, b.h - b.head - 2)).forEach((t, k) => { rect.set(t, b.idx[k] * 4); shown.push(b.idx[k]); }); });
    L = { rect, shown, groups }; weigh(); };
  // 行业名后面的数：成分按流通市值加权（换手率是成交额合计 ÷ 流通市值合计）
  const weigh = () => { for (const b of L.groups) { let w = 0, sum = 0, am = 0; for (const i of b.idx) { const c = S.s.cap[i] || 0, v = colorOf(i); am += amountOf(i) || 0; if (state.color === 'turn') w += c; else if (v != null && c > 0) { sum += v * c; w += c; } } b.value = !(w > 0) ? null : state.color === 'turn' ? am / w : sum / w; } };

  // ---- 画 ----
  const headY = b => Math.min(Math.max(b.y - view.y, 0), b.y - view.y + b.h - b.head);       // 行业名画在哪：放大后贴着上边，直到这个行业滚出去
  function draw() {
    raf = 0; if (!L || !W) return;
    const r = Math.min(devicePixelRatio || 1, 2), s = S.s, { rect } = L, ox = view.x, oy = view.y, any = S.marked > 0, chosen = S.at.get(state.chosen), labels = [];
    g.setTransform(r, 0, 0, r, 0, 0); g.clearRect(0, 0, W, H); g.textBaseline = 'middle'; g.textAlign = 'center';
    for (const i of L.shown) { const o = i * 4, w = rect[o + 2], hh = rect[o + 3], x = rect[o] - ox, y = rect[o + 1] - oy; if (x >= W || y >= H || x + w <= 0 || y + hh <= 0) continue;
      const v = colorOf(i), [fill, dark] = tone(v), gap = w > 3 && hh > 3 ? .5 : 0, dim = any && !S.mark[i]; g.globalAlpha = dim ? .2 : 1; g.fillStyle = fill; g.fillRect(x + gap, y + gap, w - gap * 2, hh - gap * 2);
      if (w >= 28 && hh >= 13 && !dim) labels.push(i, v, dark); }
    g.globalAlpha = 1;
    for (let q = 0; q < labels.length; q += 3) { const i = labels[q], o = i * 4, w = rect[o + 2], hh = rect[o + 3], x = rect[o] - ox, y = rect[o + 1] - oy, cx = (Math.max(x, 0) + Math.min(x + w, W)) / 2, cy = (Math.max(y, 0) + Math.min(y + hh, H)) / 2;       // 够大写名字和数，小一些只写名字，再小不写
      let fs = Math.min((w - 6) / S.wide[i] * 10, (hh - 4) / 2.5, 26); const two = fs >= 10; if (!two) fs = Math.min((w - 4) / S.wide[i] * 10, hh - 3, 12.5); if (fs < 9.5) continue; fs = Math.round(fs * 2) / 2;
      g.fillStyle = labels[q + 2] ? C.ground : C.ink; g.font = font(fs, fs >= 15); if (!two) { g.fillText(s.name[i], cx, cy + .5); continue; }
      g.fillText(s.name[i], cx, cy - fs * .56); g.font = font(Math.max(9.5, Math.round(fs * 1.7) / 2)); g.fillText(say(labels[q + 1]), cx, cy + fs * .64); }
    g.textAlign = 'left';
    for (const b of L.groups) { if (!b.head) continue; const x = b.x - ox, top = b.y - oy, y = headY(b); if (x >= W || y >= H || x + b.w <= 0 || top + b.h <= 0) continue;       // 放大后行业名贴在上边不滚走
      g.save(); g.beginPath(); g.rect(x + 1, y, b.w - 2, b.head); g.clip(); if (y !== top) { g.fillStyle = C.ground; g.globalAlpha = .82; g.fillRect(x, y, b.w, b.head); g.globalAlpha = 1; }
      g.font = font(12.5, true); g.fillStyle = b === over ? C.accent : C['ink-2']; const nw = g.measureText(b.name).width, tx = Math.max(x, 0) + 4; g.fillText(b.name, tx, y + b.head / 2 + 1);
      if (nw + 58 <= b.w) { g.font = font(12); g.fillStyle = state.color === 'turn' ? C['ink-3'] : C[dir(b.value) || 'ink-3']; g.fillText(say(b.value), tx + nw + 8, y + b.head / 2 + 1); }
      g.restore(); }
    const frame = (i, width) => { if (i == null || i < 0 || !rect[i * 4 + 2]) return; const o = i * 4; g.strokeStyle = C.accent; g.lineWidth = width; g.strokeRect(rect[o] - ox + .5, rect[o + 1] - oy + .5, Math.max(1, rect[o + 2] - 1), Math.max(1, rect[o + 3] - 1)); };
    if (any) for (const i of L.shown) if (S.mark[i]) frame(i, 1.2);
    frame(hover, 1.5); frame(chosen, 2.4);
  }
  const paint = () => { raf ||= requestAnimationFrame(draw); };
  const measure = () => { W = map.clientWidth; H = map.clientHeight; if (!W || !H) return false; const r = Math.min(devicePixelRatio || 1, 2); canvas.width = W * r; canvas.height = H * r; view.x = clamp(view.x, 0, W * (view.k - 1)); view.y = clamp(view.y, 0, H * (view.k - 1)); return true; };
  // 改了范围、面积、分组、数据：重排；只改颜色或复盘时点：面积跟成交额或颜色有关才重排
  const update = (again = true) => { if (again || state.area !== 'cap') layout(); else weigh(); drawFacts(); drawWho(); draw(); };
  new ResizeObserver(() => { if (map.isConnected && (map.clientWidth !== W || map.clientHeight !== H) && measure()) update(); }).observe(map);

  // ---- 鼠标和手指：指着看、点一下选中、点行业名只看这个行业、双击打开行情页；滚轮（双指）缩放，拖动平移 ----
  const where = e => { const b = canvas.getBoundingClientRect(); return [e.clientX - b.left, e.clientY - b.top]; };
  const tileAt = (mx, my) => { if (!L) return -1; const { rect } = L, x = mx + view.x, y = my + view.y; for (const i of L.shown) { const o = i * 4; if (x >= rect[o] && x < rect[o] + rect[o + 2] && y >= rect[o + 1] && y < rect[o + 1] + rect[o + 3]) return i; } return -1; };
  const headAt = (mx, my) => L?.groups.find(b => b.head && mx >= b.x - view.x && mx < b.x - view.x + b.w && my >= headY(b) && my < headY(b) + b.head) || null;
  const card = i => { const s = S.s, now = rp ? [h('br'), `${md(state.replay.day)} ${state.replay.mark} `, h('b', { class: dir(rp.pct[i]) }, pct(rp.pct[i])), `　最新 ${pct(s.pct[i])}`] : [h('br'), '今日 ', h('b', { class: dir(s.pct[i]) }, pct(s.pct[i]))];
    return h('div', {}, h('b', {}, s.name[i]), ` ${s.symbol[i]}　${a.l1[s.l1[i]]} · ${a.l2[s.l2[i]] ?? '—'}`, ...now, h('br'), `5 日 ${pct(s.ret5[i], 1)}　20 日 ${pct(s.ret20[i], 1)}` + (s.ret60 ? `　60 日 ${pct(s.ret60[i], 1)}　今年 ${pct(s.ytd[i], 1)}` : ''),
      h('br'), `流通市值 ${yi(s.cap[i])}　成交额 ${yi(amountOf(i))}　换手 ${pct(turnOf(i), 1, false)}`); };
  const point = (i, mx = 0, my = 0, group = null) => { if (i !== hover || group !== over) { hover = i; over = group; paint(); if (i >= 0) tip.replaceChildren(card(i)); else if (group) tip.replaceChildren(h('b', {}, group.name), `　${group.idx.length} 只　${say(group.value)}`, h('br'), state.focus ? '' : '点一下只看这个行业'); }
    const on = i >= 0 || !!group; tip.style.opacity = on ? 1 : 0; canvas.style.cursor = on ? 'pointer' : view.k > 1 ? 'grab' : ''; if (!on) return;
    tip.style.left = clamp(mx + 16, 4, Math.max(4, W - tip.offsetWidth - 4)) + 'px'; tip.style.top = (my + 24 + tip.offsetHeight > H ? Math.max(4, my - tip.offsetHeight - 14) : my + 24) + 'px'; };
  const zoom = (k, mx, my, px = mx, py = my) => { k = clamp(k, 1, 16); const f = k / view.k; view.x = (view.x + px) * f - mx; view.y = (view.y + py) * f - my; view.k = k; view.x = clamp(view.x, 0, W * (k - 1)); view.y = clamp(view.y, 0, H * (k - 1));       // 原来在 (px, py) 下面的那一点移到 (mx, my)
    canvas.style.touchAction = k > 1 ? 'none' : 'pan-y'; reset.hidden = k === 1; layout(); paint(); };
  let drag = null, dragged = false, fade = 0; const fingers = new Map();
  canvas.addEventListener('wheel', e => { const k = clamp(view.k * Math.exp(-e.deltaY * .0016), 1, 16); if (k === view.k) return; e.preventDefault(); point(-1); zoom(k, ...where(e)); }, { passive: false });      // 缩到头就放手，让页面照常滚动
  canvas.addEventListener('pointerdown', e => { const [mx, my] = where(e); if (e.pointerType === 'touch') { fingers.set(e.pointerId, [mx, my]); if (fingers.size === 2) drag = null; }
    if (fingers.size < 2) drag = { x: mx, y: my, ox: view.x, oy: view.y }; dragged = false; });
  canvas.addEventListener('pointermove', e => { const [mx, my] = where(e);
    if (fingers.size === 2 && fingers.has(e.pointerId)) { const mid = () => { const [p, q] = [...fingers.values()]; return [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2, Math.hypot(p[0] - q[0], p[1] - q[1])]; }, was = mid(); fingers.set(e.pointerId, [mx, my]); const now = mid();
      dragged = true; if (was[2] > 0) zoom(view.k * now[2] / was[2], now[0], now[1], was[0], was[1]); return; }
    if (drag && (e.buttons || e.pointerType === 'touch')) { if (!dragged && Math.hypot(mx - drag.x, my - drag.y) < 5) return; dragged = true; if (view.k === 1) return; point(-1); canvas.style.cursor = 'grabbing';
      view.x = clamp(drag.ox - (mx - drag.x), 0, W * (view.k - 1)); view.y = clamp(drag.oy - (my - drag.y), 0, H * (view.k - 1)); return paint(); }
    if (e.pointerType !== 'touch') { const b = headAt(mx, my); point(b ? -1 : tileAt(mx, my), mx, my, b); } });
  for (const name of ['pointerup', 'pointercancel']) canvas.addEventListener(name, e => { fingers.delete(e.pointerId); drag = null; });
  canvas.addEventListener('pointerleave', e => { if (e.pointerType !== 'touch') point(-1); });
  canvas.addEventListener('click', e => { if (dragged) return; const [mx, my] = where(e), b = headAt(mx, my); if (b) { point(-1); return focus({ level: b.level, id: b.id }); }
    const i = tileAt(mx, my); state.chosen = i >= 0 ? S.s.symbol[i] : null; drawWho(); point(i, mx, my); clearTimeout(fade); if (e.pointerType === 'touch') fade = setTimeout(() => point(-1), 4000); });
  canvas.addEventListener('dblclick', e => { const i = tileAt(...where(e)); if (i >= 0) window.open(quoteUrl(S.s.symbol[i]), '_blank', 'noopener'); });

  // ---- 左边：范围、颜色、面积、高亮、行业、数字、选中的股票 ----
  const pick = (options, value, change, label) => { const el = h('select', { 'aria-label': label, onchange: e => change(e.target.value) }, options); el.value = value; return h('span', { class: 'dropdown' }, el); };
  const option = ([value, text], off) => h('option', { value, disabled: !!off }, text), field = (label, ...kids) => h('div', { class: 'field' }, h('h3', {}, label), ...kids);
  const side = h('aside', { class: 'side' }), facts = h('div', { class: 'facts2' }), who = h('div', { class: 'chosen' }), reset = h('button', { class: 'link', type: 'button', hidden: true, onclick: () => zoom(1, 0, 0) }, '还原缩放');
  const focus = f => { state.focus = f; view.k = 1; view.x = view.y = 0; canvas.style.touchAction = 'pan-y'; reset.hidden = true; drawSide(); update(); };
  const drawSide = () => { const list = scopes(), f = state.focus, order = [...a.groups.industry].sort((x, y) => (y.pct ?? -9) - (x.pct ?? -9));
    const setScope = k => { state.scope = k; drawSide(); update(); };
    side.replaceChildren(
      h('div', { class: 'tools' }, document.fullscreenEnabled ? h('button', { class: 'link', type: 'button', onclick: () => document.fullscreenElement ? document.exitFullscreen() : deck.requestFullscreen() }, document.fullscreenElement ? '退出全屏' : '全屏') : '',
        h('a', { class: 'link', href: '#/stars/scatter' }, '散点版'), reset), facts,
      field('范围', small ? pick(list.map(x => option(x)), state.scope, setScope, '范围') : h('div', { class: 'pile' }, list.map(([k, name]) => h('button', { type: 'button', 'aria-pressed': String(k === state.scope), onclick: () => setScope(k) }, name)))),
      field('色彩代表', pick(COLORS.map(c => option(c, !usable(c[0]))), state.color, k => { state.color = k; drawBar(); update(false); }, '色彩代表')),
      field('面积代表', pick(AREAS.map(x => option(x)), state.area, k => { state.area = k; update(); }, '面积代表')),
      field('高亮', h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: state.watch, onchange: e => { state.watch = e.target.checked; remark(); drawSide(); paint(); } }), `我的自选股（${mine.size} 只）`),
        h('input', { type: 'text', value: state.words, placeholder: '代码或名字，空格隔开', 'aria-label': '高亮的代码或名字', onchange: e => { state.words = e.target.value; remark(); drawSide(); paint(); } }),
        S.marked ? h('p', { class: 'sub' }, `亮着 ${S.marked} 只，其余变暗`) : state.watch && !mine.size ? h('p', { class: 'sub' }, '自选股是空的，在模拟盘页添加') : ''),
      field('板块选择', pick([['l2', '申万二级行业'], ['l1', '申万一级行业']].map(x => option(x)), state.group, k => { state.group = k; update(); }, '按哪一级行业分组'),
        pick([h('option', { value: '' }, '所有行业'), f?.level === 'l2' ? h('option', { value: 'l2:' + f.id }, a.l2[f.id]) : '', h('optgroup', { label: '申万一级（从强到弱）' }, order.map(x => h('option', { value: 'l1:' + x.id }, `${x.name} ${pct(x.pct, 1)}`)))],
          f ? f.level + ':' + f.id : '', v => focus(v ? { level: v.slice(0, 2), id: +v.slice(3) } : null), '只看一个行业')),
      who);
  };
  // 成交额和上一个交易日同一时刻比（盘中走势里有每分钟的累计成交额）；只有全市场才比
  const versus = (day, minute) => { const rows = P.filter(r => r.amount), days = [...new Set(rows.map(r => r.taken_at.slice(0, 10)))].sort(), k = days.indexOf(day);
    const at = d => { let best = null; for (const r of rows) if (r.taken_at.slice(0, 10) === d && r.minute <= minute + 2 && (!best || r.minute > best.minute)) best = r; return best && minute - best.minute <= 8 ? best : null; };
    const now = k >= 0 ? at(day) : null, before = k > 0 ? at(days[k - 1]) : null; return now && before ? now.amount - before.amount : null; };
  const drawFacts = () => { let up = 0, down = 0, flat = 0, amount = 0; for (const i of L?.shown || []) { const x = pctOf(i); if (x > 0) up++; else if (x < 0) down++; else if (x === 0) flat++; amount += amountOf(i) || 0; }
    const r = state.replay, gap = state.scope === 'all' && !state.focus ? versus(r ? r.day : a.day, minuteOf(r ? r.mark : a.quote_time.slice(11, 16))) : null;
    facts.replaceChildren(h('div', { class: 'tally' }, h('div', {}, h('span', {}, '上涨'), h('b', { class: 'up' }, num(up))), h('div', {}, h('span', {}, '平盘'), h('b', {}, num(flat))), h('div', {}, h('span', {}, '下跌'), h('b', { class: 'down' }, num(down)))),
      h('p', {}, '成交额 ', h('b', {}, yi(amount)), gap == null ? '' : [h('br'), '比上一日同时', h('b', { class: gap >= 0 ? 'up' : 'down' }, `${gap >= 0 ? '放量' : '缩量'} ${yi(Math.abs(gap) / 1e8)}`)]));
    say0.textContent = `${quoteDay(a.quote_time)}` + (r ? `，正在看 ${md(r.day)} ${r.mark} 的盘面` : '') + (a.gap_days.length ? `；清洗库缺 ${a.gap_days.map(md).join('、')}，跨日的涨跌暂时算不了` : ''); };
  const drawWho = () => { const s = S.s, i = S.at.get(state.chosen); who.replaceChildren(...(i == null ? [] : [h('h3', {}, '选中'), h('b', {}, s.name[i]), h('span', { class: 'code' }, s.symbol[i]), h('p', { class: 'sub' }, `${a.l1[s.l1[i]]} · ${a.l2[s.l2[i]] ?? '—'}`),
    h('p', {}, rp ? `${state.replay.mark} ` : '今日 ', move(pctOf(i)), `　换手 ${pct(turnOf(i), 1, false)}`), h('p', {}, `市值 ${yi(s.cap[i])}　成交 ${yi(amountOf(i))}`),
    h('p', {}, h('button', { class: 'link', type: 'button', onclick: () => focus({ level: 'l2', id: s.l2[i] }) }, '只看这个行业'), h('a', { class: 'link', href: quoteUrl(s.symbol[i]), target: '_blank', rel: 'noopener noreferrer' }, '行情页 ↗'))])); };

  // ---- 下面：复盘的日期和时点，颜色的刻度 ----
  const bar = h('div', { class: 'under' }), legend = h('div', { class: 'ladder' });
  const marksOf = day => R.days.find(d => d.day === day)?.marks || [];
  const show = async (day, mark, byPlay) => {                           // mark 为空：回到实时。用户自己点的会停掉正在播放的
    if (!byPlay) playing = 0; state.day = day;
    if (mark) { const have = files.get(day); if (!have?.marks[mark]) { const body = await get('/api/replay?day=' + day).catch(() => null); if (body) files.set(day, body); } }
    state.replay = mark && files.get(day)?.marks[mark] ? { day, mark } : null; bind(); if (!usable(state.color)) state.color = 'pct';
    drawSide(); drawBar(); update(false); };
  const play = async () => { const day = state.day || a.day, token = ++playing; for (const m of marksOf(day)) { await show(day, m, true); if (token !== playing) return; await new Promise(r => setTimeout(r, 1100)); if (token !== playing) return; } playing = 0; drawBar(); };
  const drawBar = () => { const day = state.day || a.day, have = marksOf(day), r = state.replay, days = R.days.some(d => d.day === a.day) ? R.days : [{ day: a.day, marks: [] }, ...R.days], lv = full(), turn = state.color === 'turn';
    legend.replaceChildren(...(turn ? [0, .25, .5, .75, 1] : [-1, -.75, -.5, -.25, 0, .25, .5, .75, 1]).map(t => { const [fill, dark] = tone(t * lv); return h('span', { style: { background: fill, color: dark ? C.ground : C.ink } }, turn ? pct(t * lv, 1, false) + (t === 1 ? '+' : '') : pct(t * lv, Math.abs(t * lv * 100 - Math.round(t * lv * 100)) < 1e-6 ? 0 : 1)); }));
    bar.replaceChildren(h('span', { class: 'dim' }, '复盘'),
      pick(days.map(d => option([d.day, d.day === a.day ? `今天 ${md(d.day)}` : md(d.day)])), day, d => show(d, d === a.day ? null : marksOf(d).at(-1)), '复盘哪一天'),
      h('div', { class: 'marks' }, MARKS.map(m => h('button', { type: 'button', disabled: !have.includes(m), 'aria-pressed': String(r?.day === day && r.mark === m), title: have.includes(m) ? '' : '这个时点没有记录', onclick: () => show(day, m) }, m)),
        h('button', { type: 'button', class: 'live', 'aria-pressed': String(!r), onclick: () => show(a.day, null) }, '实时'),
        have.length > 1 ? h('button', { type: 'button', class: 'live', onclick: () => playing ? (playing = 0, drawBar()) : play() }, playing ? '■ 停' : '▶ 播放') : ''),
      h('span', { class: 'dim hint' }, '滚轮缩放 · 拖动平移 · 点行业名只看这个行业 · 双击色块打开行情页'), legend); };

  // ---- 页面 ----
  const say0 = h('p', { class: 'meta' }), indices = h('div', { class: 'indices' }), board = h('div', { class: 'board' }, map, bar), deck = h('div', { class: 'deck' }, side, board);
  const drawIndices = v => indices.replaceChildren(...(v?.indices || []).map(i => h('div', {}, h('span', {}, i.name), h('b', {}, num(i.price, 2)), h('em', { class: dir(i.pct) }, pct(i.pct)))));
  page.append(h('header', { class: 'mapHead' }, h('div', {}, h('h1', {}, '星图'), say0), indices), deck);
  const full2 = () => { if (!map.isConnected) return document.removeEventListener('fullscreenchange', full2); drawSide(); };
  document.addEventListener('fullscreenchange', full2);
  const extras = async () => { const [index, pulse, watch] = await Promise.all([get('/api/replay').catch(() => null), get('/api/pulse?days=5').catch(() => null), get('/api/watchlist').catch(() => null)]);
    if (index?.days) R = index; if (Array.isArray(pulse)) P = pulse; if (Array.isArray(watch)) mine = new Set(watch.map(x => x.symbol)); };
  prep(); remark(); await extras(); remark(); drawSide(); drawBar();
  const asked = ctx.args?.[0] ? decodeURIComponent(ctx.args[0]).match(/^(l[12]):(\d+)$/) : null;       // #/stars/l1:12：进来就只看这个行业
  if (asked && (asked[1] === 'l1' ? a.l1 : a.l2)[+asked[2]]) { state.focus = { level: asked[1], id: +asked[2] }; drawSide(); }

  let seen = a.quote_time, last = Date.now();
  await ctx.onLive(async v => {                                         // 指数跟着实时采集走；全市场数据报价更新了才重新取，最多三分钟一次
    drawIndices(v); if (Date.now() - last < 170000) return; last = Date.now();
    const next = await get('/api/atlas').catch(() => null); await extras();
    if (next?.available && next.quote_time !== seen) { a = next; seen = a.quote_time; hover = -1; over = null; tip.style.opacity = 0; prep(); remark(); bind(); }
    drawSide(); drawBar(); if (L) update();
  });
}
