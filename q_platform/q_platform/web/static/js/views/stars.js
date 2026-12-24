// 星图的散点版（#/stars/scatter，从色块星图 starmap.js 进来）：全市场每只股票是一颗星。横向永远是今天的涨跌幅（左跌右涨），纵向可以换成行业、流通市值、成交额、换手率、近 20 日涨跌；
// 星的大小是成交额（纵向已经是成交额时换成流通市值），颜色越浓涨跌越大，四角星是涨停或跌停。
// 数据和"大盘"页是同一份 /api/atlas（见 sentiment/atlas.py 里的 stocks）。
// 星空是自己在画布上画的：五千多颗星交给图表库，重画一帧要 0.1 秒，换视角时没法让每颗星滑到新位置。
import { h, get, sheet, empty, pct, num, stats, segmented, css, rgb, dir, move, md, fresh } from '../lib.js';
import { yi, quoteDay } from '../parts.js';
import { masthead, smooth } from '../scene.js';

const VIEWS = [['industry', '行业'], ['cap', '流通市值', '市值'], ['amount', '成交额', '成交'], ['turn', '换手率', '换手'], ['ret20', '近 20 日', '20 日']];      // 第三项是手机上的短名
const KIND = { board: 'board', size: 'size', industry: 'l1' };          // 可以点亮的分组：groups 里的名字 -> stocks 里的列
const EDGE = .1, FAR = .2, SQUEEZE = .25;                               // 涨跌幅超过 ±10% 的部分横向压窄，最远画到 ±20%
const fx = x => { const m = Math.min(Math.abs(x), FAR); return Math.sign(x) * (m <= EDGE ? m : EDGE + (m - EDGE) * SQUEEZE); }, XM = fx(FAR);
const STEP = .002, BINS = 70, LEVELS = 12;                              // 页首的山：涨跌幅每 0.2% 一格，−7% ~ +7%，更远的并到两端
const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
// 行内的上下位置：由代码算出的固定"随机"数（−0.5 ~ 0.5，中间密两边疏），刷新后每颗星还在原处
const spread = code => { let x = (+String(code).slice(0, 6) || 1) * 2654435761 % 4294967296; const u = x / 4294967296; x = (x * 69069 + 1) % 4294967296; return (u + x / 4294967296) / 2 - .5; };
const sorted = v => v.filter(x => x != null && Number.isFinite(x)).sort((x, y) => x - y);
const quantile = (v, q) => { const s = sorted(v); return s.length ? s[Math.min(s.length - 1, Math.floor(q * s.length))] : null; };
const median = v => { const s = sorted(v), n = s.length; return n ? (s[(n - 1) >> 1] + s[n >> 1]) / 2 : null; };
const blend = (x, y, t) => x.map((v, i) => Math.round(v + (y[i] - v) * t)), paint = (c, alpha = 1) => `rgba(${c.join(',')},${alpha})`;
const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x)), ease = t => t < .5 ? 4 * t ** 3 : 1 - (-2 * t + 2) ** 3 / 2;

export default async function (root, ctx) {
  let a = await get('/api/atlas').catch(() => null);
  if (!a?.available) return root.append(await masthead('星图', '', { sky: 'deep', starry: 3 }), h('div', { class: 'wrap', style: { paddingTop: '40px' } }, empty('实时采集还没有算出全市场的数据。服务器上的采集进程启动几分钟后这里就有内容。')));
  const small = innerWidth < 700, GLOW = small ? 7 : 9, state = { y: 'industry', lit: '', chosen: null };     // chosen：点中的那只股票的代码
  let S;                                                                // 每来一份新数据算一次
  const usable = k => k === 'ret20' ? S.range20 != null : k === 'amount' ? S.floor.amount != null : k === 'turn' ? S.floor.turn != null : true;
  const groupOf = key => { const [kind, id] = String(key || '').split(':'), g = KIND[kind] && S.s[KIND[kind]] ? a.groups[kind].find(x => String(x.id) === id) : null; return g ? { column: KIND[kind], id: g.id, g, name: g.name.split(' · ')[0] } : null; };
  const prep = () => {
    const s = a.stocks, order = [...a.groups.industry].sort((x, y) => (y.pct ?? -9) - (x.pct ?? -9)), turn = s.amount.map((v, i) => v > 0 && s.cap[i] > 0 ? v / s.cap[i] : null);
    const floor = v => { const q = quantile(v.filter(x => x > 0), .01); return q ? 10 ** Math.floor(Math.log10(q)) : null; }, lo = quantile(s.ret20, .005), hi = quantile(s.ret20, .995);
    S = { s, n: s.symbol.length, order, row: new Map(order.map((g, r) => [g.id, r])), turn, jit: s.symbol.map(spread), x: s.pct.map(v => v == null ? null : fx(v)), at: new Map(s.symbol.map((c, i) => [c, i])),
      top: { amount: quantile(s.amount, .995) || 1, cap: quantile(s.cap, .995) || 1 }, floor: { amount: floor(s.amount), turn: floor(turn) }, range20: lo == null || hi <= lo ? null : [Math.floor(lo * 20) / 20, Math.ceil(hi * 20) / 20] };
    if (!usable(state.y)) state.y = 'industry';
    if (state.lit && !groupOf(state.lit)) state.lit = '';
    if (state.chosen && !S.at.has(state.chosen)) state.chosen = null;
  };
  prep();
  const asked = ctx.args?.[0] ? decodeURIComponent(ctx.args[0]) : '';   // #/stars/industry:12 这样的链接：进来就点亮这一组
  if (groupOf(asked)) state.lit = asked;

  const inside = g => { if (!g) return () => true; const col = S.s[g.column]; return i => col[i] === g.id; };
  const yOf = i => { const s = S.s, k = state.y;
    if (k === 'industry') return S.row.has(s.l1[i]) ? S.row.get(s.l1[i]) + S.jit[i] * .78 : null;
    if (k === 'cap') return s.cap[i] > 0 ? s.cap[i] : null;
    if (k === 'amount') return s.amount[i] > 0 ? Math.max(s.amount[i], S.floor.amount) : null;          // 最小的 1% 贴在底边上
    if (k === 'turn') return S.turn[i] == null ? null : Math.max(S.turn[i], S.floor.turn);
    return s.ret20[i] == null ? null : clamp(s.ret20[i], S.range20[0], S.range20[1]); };                // 最极端的 1% 贴在上下边上
  // 直径：成交额相对今天第 99.5 百分位的大小，开平方（面积和成交额成正比）；够大的画成发光的星，要放大一点补回虚掉的边缘
  const sizeOf = i => { const s = S.s, v = state.y === 'amount' ? s.cap[i] / S.top.cap : (s.amount[i] || 0) / S.top.amount, d = Math.min(30, 2.6 + 19 * Math.sqrt(Math.max(0, v || 0))) * (small ? .72 : 1);
    return s.limit?.[i] ? Math.max(d * 1.5, small ? 8 : 10) : d >= GLOW ? d * 1.35 : d; };
  // 纵向的刻度：at(值) 给出 0（顶）~ 1（底）的位置，ticks 是要写的刻度 [位置, 文字]
  const scaleOf = () => { const s = S.s, k = state.y;
    const log = (name, min, max, say) => { const lo = Math.log10(min), hi = Math.log10(max), ticks = []; for (let e = Math.ceil(lo - 1e-9); e <= Math.floor(hi + 1e-9); e++) ticks.push([(hi - e) / (hi - lo), say(10 ** e)]); return { name, ticks, at: v => (hi - Math.log10(v)) / (hi - lo) }; };
    if (k === 'industry') return { rows: S.order.length, ticks: [], at: v => (v + .5) / S.order.length };
    if (k === 'cap') return log('流通市值', 10 ** Math.floor(Math.log10(Math.max(.1, quantile(s.cap, 0)))), quantile(s.cap, 1) * 1.3, v => v >= 1e4 ? `${num(v / 1e4)} 万亿` : `${num(v)} 亿`);
    if (k === 'amount') return log('成交额', S.floor.amount, quantile(s.amount, 1) * 1.3, v => v >= 1 ? `${num(v)} 亿` : `${num(v * 1e4)} 万`);
    if (k === 'turn') return log('换手率（成交额 ÷ 流通市值）', S.floor.turn, quantile(S.turn, 1) * 1.2, v => pct(v, Math.max(0, -Math.round(Math.log10(v)) - 2), false));
    const [lo, hi] = S.range20, step = hi - lo > .8 ? .2 : .1, ticks = []; for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + 1e-9; v += step) ticks.push([(hi - v) / (hi - lo), Math.abs(v) < 1e-9 ? '0' : pct(v, 0)]);
    return { name: '近 20 日涨跌', ticks, zero: lo < 0 && hi > 0 ? hi / (hi - lo) : null, at: v => (hi - v) / (hi - lo) }; };
  const card = i => { const s = S.s; return h('div', {}, h('b', {}, s.name[i]), ` ${s.symbol[i]}　${a.l1[s.l1[i]]} · ${a.l2[s.l2[i]] ?? '—'}`, h('br'), '今日 ', h('b', { class: dir(s.pct[i]) }, pct(s.pct[i])), `　5 日 ${pct(s.ret5[i], 1)}　20 日 ${pct(s.ret20[i], 1)}`,
    h('br'), `流通市值 ${yi(s.cap[i])}　成交额 ${yi(s.amount[i])}　换手 ${pct(S.turn[i], 1, false)}`); };

  // ---- 星空 ----
  const height = () => state.y === 'industry' ? S.order.length * (small ? 17 : 21) + 54 : small ? 520 : 660;
  const canvas = h('canvas'), tip = h('div', { class: 'startip' }), g = canvas.getContext('2d');
  const map = h('div', { class: 'stars', role: 'img', 'aria-label': '全市场个股的散点图：横向是今天的涨跌幅，每个点是一只股票', style: { height: height() + 'px' } }, canvas, tip);
  const C = Object.fromEntries(['ink', 'ink-2', 'ink-3', 'moon', 'rule', 'rule-2', 'hover', 'calm', 'ground', 'up', 'down', 'text'].map(k => [k, css(k)])), font = (px, bold) => `${bold ? '600 ' : ''}${px}px ${C.text}`;
  // 颜色分档：不涨不跌是中性的灰紫，涨跌到 5% 颜色打满；大星用预先画好的光晕贴上去
  const mid = rgb(css('mid')), tones = ['up', 'down'].flatMap(k => Array.from({ length: LEVELS + 1 }, (_, t) => blend(mid, rgb(C[k]), (t / LEVELS) ** .7)));
  const sprites = tones.map(c => { const o = document.createElement('canvas'), k = o.getContext('2d'); o.width = o.height = 64; const f = k.createRadialGradient(32, 32, 0, 32, 32, 32);
    f.addColorStop(0, paint(blend(c, [255, 255, 255], .7))); f.addColorStop(.34, paint(c)); f.addColorStop(1, paint(c, 0)); k.fillStyle = f; k.fillRect(0, 0, 64, 64); return o; });
  let W = 0, H = 0, box = null, V = null, cur = null, look = null, raf = 0, timer = 0, fade = 0, hover = -1;       // cur：每颗星现在的位置、显隐（0~1）和直径
  const X = v => box.L + (v + XM) / (2 * XM) * box.PW;
  const measure = () => { W = map.clientWidth; H = map.clientHeight; if (!W || !H) return false; const r = Math.min(devicePixelRatio || 1, 2); canvas.width = W * r; canvas.height = H * r; V = scaleOf();
    g.font = font(V.rows && !small ? 14 : 13); const wide = Math.max(0, ...(V.rows ? S.order.map(o => g.measureText(o.name).width + (small ? 0 : 62)) : V.ticks.map(t => g.measureText(t[1]).width)));
    const left = Math.ceil(wide) + 14, T = V.rows ? 16 : 36; box = { L: left, T, PW: W - left - (small ? 12 : 22), PH: H - T - (V.rows ? 38 : 32) }; return true; };
  const aim = () => { const n = S.n, x = new Float32Array(n), y = new Float32Array(n), on = new Float32Array(n), d = new Float32Array(n);
    for (let i = 0; i < n; i++) { const v = yOf(i); d[i] = sizeOf(i); if (v == null || S.x[i] == null) { x[i] = y[i] = NaN; continue; } x[i] = X(S.x[i]); y[i] = box.T + V.at(v) * box.PH; on[i] = 1; }
    return { x, y, on, d }; };
  // 怎么画每颗星：没点亮的、按颜色分档的小星、发光的大星、涨跌停的四角星；最大的几颗写名字
  const dress = to => { const s = S.s, n = S.n, group = groupOf(state.lit), on = inside(group), lim = s.limit || [], tiny = tones.map(() => []), dust = [], orbs = [], sparks = [], mine = [], bucket = new Uint8Array(n), lit = new Uint8Array(n);
    for (let i = 0; i < n; i++) { const x = s.pct[i] ?? 0; bucket[i] = (x >= 0 ? 0 : LEVELS + 1) + Math.round(Math.min(1, Math.abs(x) / .05) * LEVELS); lit[i] = on(i) ? 1 : 0;
      if (lim[i]) sparks.push(i); else if (!lit[i]) dust.push(i); else if (to.d[i] >= GLOW * 1.35) orbs.push(i); else tiny[bucket[i]].push(i);
      if (lit[i] && to.on[i]) mine.push(i); }
    const bySize = (p, q) => to.d[q] - to.d[p], corner = (sx, sy) => mine.filter(i => Math.sign(s.pct[i]) === sx && Math.sign(s.ret20[i]) === sy).length;
    look = { bucket, lit, lim, tiny, dust, sparks, orbs: orbs.sort(bySize), named: [...mine].sort(bySize).slice(0, mine.length <= 400 ? (small ? 8 : 18) : small ? 5 : 12),
      corners: state.y !== 'ret20' ? [] : [[small ? '近期涨 今天跌' : '近 20 日涨，今天回落', corner(-1, 1), 0, 0], [small ? '近期涨 今天涨' : '近 20 日涨，今天还涨', corner(1, 1), 1, 0],
        [small ? '近期跌 今天跌' : '近 20 日跌，今天还跌', corner(-1, -1), 0, 1], [small ? '近期跌 今天涨' : '近 20 日跌，今天反弹', corner(1, -1), 1, 1]] }; };
  const spark = (x, y, r) => { const c = r * .13; g.moveTo(x, y - r); g.quadraticCurveTo(x + c, y - c, x + r, y); g.quadraticCurveTo(x + c, y + c, x, y + r); g.quadraticCurveTo(x - c, y + c, x - r, y); g.quadraticCurveTo(x - c, y - c, x, y - r); };
  function render(p = 1) {                                              // p：换视角的进度，名字等星星到位了才浮现
    if (!box || !cur || !look) return;
    const r = Math.min(devicePixelRatio || 1, 2), { x, y, on, d } = cur, { L: left, T, PW, PH } = box, bottom = T + PH, right = left + PW, s = S.s, line = (x0, y0, x1, y1) => { g.moveTo(x0, y0); g.lineTo(x1, y1); }, snap = v => Math.round(v) + .5;
    g.setTransform(r, 0, 0, r, 0, 0); g.clearRect(0, 0, W, H); g.globalAlpha = 1; g.lineWidth = 1; g.textBaseline = 'middle'; g.lineJoin = 'round';
    // 底：±10% 以外的浅色带，每 2.5% 一条竖线，行或刻度的横线，中线
    g.fillStyle = C.hover; g.fillRect(left, T, X(-EDGE) - left, PH); g.fillRect(X(EDGE), T, right - X(EDGE), PH);
    g.strokeStyle = C['rule-2']; g.beginPath(); for (let m = -4; m <= 4; m++) if (m) line(snap(X(m * .025)), T, snap(X(m * .025)), bottom);
    if (V.rows) for (let k = 0; k < V.rows; k++) line(left, snap(T + (k + .5) / V.rows * PH), right, snap(T + (k + .5) / V.rows * PH)); else for (const [at] of V.ticks) line(left, snap(T + at * PH), right, snap(T + at * PH));
    g.stroke(); g.strokeStyle = C.rule; g.beginPath(); line(snap(X(0)), T, snap(X(0)), bottom); if (V.zero != null) line(left, snap(T + V.zero * PH), right, snap(T + V.zero * PH)); g.stroke();
    g.font = font(13); g.fillStyle = C['ink-3']; g.textAlign = 'center'; for (const v of small ? [-.1, 0, .1] : [-.2, -.1, -.05, 0, .05, .1, .2]) g.fillText(v ? pct(v, 0) : '0', X(fx(v)), bottom + 18);
    g.textAlign = 'right';
    if (V.rows) S.order.forEach((o, k) => { const cy = T + (k + .5) / V.rows * PH, mine = look.group?.column === 'l1' && look.group.id === o.id;
      if (!small) { g.font = font(12.5); g.fillStyle = C[dir(o.pct) || 'ink-3']; g.fillText(pct(o.pct, 1), left - 12, cy); }
      g.font = font(small ? 12.5 : 14, mine); g.fillStyle = mine ? C.moon : C['ink-2']; g.fillText(o.name, left - (small ? 10 : 66), cy); });
    else { for (const [at, text] of V.ticks) g.fillText(text, left - 10, T + at * PH); g.textAlign = 'left'; g.fillText(V.name, left, T - 18); }
    // 星：显隐靠大小（从无到有地长出来），这样同一种颜色的可以一次画完
    const dot = (i, half) => { const rr = half * on[i]; if (rr > .15) { g.moveTo(x[i] + rr, y[i]); g.arc(x[i], y[i], rr, 0, 6.2832); } };
    g.fillStyle = C.calm; g.globalAlpha = .42; g.beginPath(); for (const i of look.dust) dot(i, (d[i] >= GLOW * 1.35 ? d[i] / 1.35 : d[i]) / 2); g.fill();
    look.tiny.forEach((list, b) => { if (!list.length) return; g.fillStyle = paint(tones[b]); g.globalAlpha = .5 + .46 * (b % (LEVELS + 1)) / LEVELS; g.beginPath(); for (const i of list) dot(i, d[i] / 2); g.fill(); });
    for (const i of look.orbs) { if (!(on[i] > .02)) continue; const w = d[i] * (.4 + .6 * on[i]); g.globalAlpha = on[i]; g.drawImage(sprites[look.bucket[i]], x[i] - w / 2, y[i] - w / 2, w, w); }
    for (const i of look.sparks) { if (!(on[i] > .02)) continue; const rr = d[i] / 2 * on[i], lit = look.lit[i];
      if (lit) { g.globalAlpha = .34 * on[i]; g.drawImage(sprites[look.bucket[i]], x[i] - rr * 1.15, y[i] - rr * 1.15, rr * 2.3, rr * 2.3); }
      g.globalAlpha = lit ? 1 : .6; g.fillStyle = lit ? paint(blend(tones[look.bucket[i]], [255, 255, 255], .22)) : C.calm; g.beginPath(); spark(x[i], y[i], rr); g.fill(); }
    // 四个角各有多少颗（只在"近 20 日"）
    g.globalAlpha = p ** 3; g.textAlign = 'left';
    for (const [text, count, east, south] of look.corners) { g.font = font(small ? 12.5 : 13.5); const w = Math.max(g.measureText(text).width, 70), tx = east ? right - w - (small ? 8 : 12) : left + (small ? 8 : 12), ty = south ? bottom - 42 : T + 22;
      g.fillStyle = paint(rgb(C.ground), .74); g.fillRect(tx - 8, ty - 14, w + 16, 48); g.fillStyle = C['ink-3']; g.fillText(text, tx, ty); g.fillStyle = C['ink-2']; g.fillText(`${num(count)} 只`, tx, ty + 21); }
    // 名字：从大到小写，和已经写下的重叠就不写
    const chosen = S.at.get(state.chosen), write = (text, tx, ty, color) => { g.strokeStyle = C.ground; g.lineWidth = 3; g.strokeText(text, tx, ty); g.fillStyle = color; g.fillText(text, tx, ty); }, edge = i => d[i] / 2 * (look.lim[i] ? 1 : d[i] >= GLOW * 1.35 ? .7 : 1), taken = [];
    g.font = font(12.5);
    for (const i of look.named) { if (!(on[i] > .9) || i === chosen) continue; const w = g.measureText(s.name[i]).width, tx = x[i] < left + PW * .8 ? x[i] + edge(i) + 4 : x[i] - edge(i) - 4 - w, rect = [tx - 3, y[i] - 9, tx + w + 3, y[i] + 9];
      if (taken.some(q => rect[0] < q[2] && rect[2] > q[0] && rect[1] < q[3] && rect[3] > q[1])) continue; taken.push(rect); write(s.name[i], tx, y[i], C.ink); }
    // 鼠标指着的、点中的：月色的圈
    g.globalAlpha = 1; const ring = (i, width) => { if (i == null || i < 0 || !(on[i] > .5)) return false; g.strokeStyle = C.moon; g.lineWidth = width; g.beginPath(); g.arc(x[i], y[i], Math.max(8, edge(i) + 5), 0, 6.2832); g.stroke(); return true; };
    ring(hover, 1);
    if (ring(chosen, 1.7)) { g.font = font(13.5, true); const w = g.measureText(s.name[chosen]).width, above = y[chosen] - Math.max(8, edge(chosen) + 5) - 12; write(s.name[chosen], clamp(x[chosen] - w / 2, left + 2, right - w - 2), above < T + 8 ? y[chosen] + Math.max(8, edge(chosen) + 5) + 13 : above, C.moon); }
  }
  const stop = () => { cancelAnimationFrame(raf); clearTimeout(timer); raf = 0; };
  // 换视角：每颗星从现在的位置滑到新位置（各自略有先后）；新出现的原地长出来，没有数的原地消失
  const go = ms => { stop(); const to = aim(), n = S.n; dress(to);
    if (still || !ms || !cur || cur.x.length !== n) { cur = to; return render(); }
    const from = cur, now = { x: new Float32Array(n), y: new Float32Array(n), on: new Float32Array(n), d: new Float32Array(n) }, end = { ...to, x: to.x.slice(), y: to.y.slice() }, t0 = performance.now();
    for (let i = 0; i < n; i++) { if (!to.on[i]) { end.x[i] = from.x[i]; end.y[i] = from.y[i]; } if (!(from.on[i] > 0)) { from.x[i] = end.x[i]; from.y[i] = end.y[i]; } }
    const step = t => { const p = clamp((t - t0) / ms, 0, 1);
      for (let i = 0; i < n; i++) { const k = ease(clamp(p * 1.25 - (S.jit[i] + .5) * .25, 0, 1)); now.x[i] = from.x[i] + (end.x[i] - from.x[i]) * k; now.y[i] = from.y[i] + (end.y[i] - from.y[i]) * k; now.on[i] = from.on[i] + (to.on[i] - from.on[i]) * k; now.d[i] = from.d[i] + (to.d[i] - from.d[i]) * k; }
      cur = now; render(p); if (p < 1) raf = requestAnimationFrame(step); else { cur = to; raf = 0; clearTimeout(timer); } };
    raf = requestAnimationFrame(step); timer = setTimeout(() => { stop(); cur = to; render(); }, ms + 150);       // 页面在后台时不出帧：到点直接落到终点
  };
  const redraw = slide => { map.style.height = height() + 'px'; if (measure()) go(slide ? 900 : 0); };
  new ResizeObserver(() => { if (!map.isConnected || (map.clientWidth === W && map.clientHeight === H)) return; const first = !cur; if (!measure()) return;
    if (!first || !fresh.on || still) return go(0);
    const to = aim(); cur = { x: to.x.map(v => Number.isNaN(v) ? v : X(0)), y: to.y, on: to.on.map(v => v * .02), d: to.d }; go(1400);       // 刚进页面：星星从中线向两边散开
  }).observe(map);
  // 指着哪颗星：圆心离得最近的那颗，点亮的优先
  const where = e => { const b = canvas.getBoundingClientRect(); return [e.clientX - b.left, e.clientY - b.top]; };
  const starAt = (mx, my, slack) => { if (!cur) return -1; const { x, y, on, d } = cur; let best = -1, score = Infinity;
    for (let i = 0; i < S.n; i++) { if (!(on[i] > .5)) continue; const q = Math.hypot(x[i] - mx, y[i] - my); if (q > Math.max(d[i] / 2 * .8, 4) + slack) continue; const sc = q + (look.lit[i] ? 0 : 40); if (sc < score) { score = sc; best = i; } }
    return best; };
  const rowAt = (mx, my) => V?.rows && mx < box.L && my >= box.T && my <= box.T + box.PH ? S.order[Math.floor((my - box.T) / box.PH * V.rows)] : null;
  const point = (i, mx = 0, my = 0) => { if (i !== hover) { hover = i; if (!raf) render(); if (i >= 0) tip.replaceChildren(card(i)); } tip.style.opacity = i >= 0 ? 1 : 0; if (i < 0) return;
    tip.style.left = clamp(mx + 16, 4, Math.max(4, W - tip.offsetWidth - 4)) + 'px'; tip.style.top = (my + 24 + tip.offsetHeight > H ? my - tip.offsetHeight - 14 : my + 24) + 'px'; };
  canvas.addEventListener('pointermove', e => { if (e.pointerType === 'touch') return; const [mx, my] = where(e), i = starAt(mx, my, 3); canvas.style.cursor = i >= 0 || rowAt(mx, my) ? 'pointer' : ''; point(i, mx, my); });
  canvas.addEventListener('pointerleave', () => point(-1));
  canvas.addEventListener('click', e => { const [mx, my] = where(e), row = rowAt(mx, my); if (row) return light(state.lit === 'industry:' + row.id ? '' : 'industry:' + row.id);       // 点行业名：点亮或熄灭这一行
    const i = starAt(mx, my, 9); point(i, mx, my); choose(i >= 0 ? S.s.symbol[i] : null);
    clearTimeout(fade); if (e.pointerType === 'touch') fade = setTimeout(() => point(-1), 4000); });

  // ---- 页首下面的一行数字：全市场，或者点亮的那一组 ----
  const top = h('div', { class: 'wrap' }), who = h('p', { class: 'who' }), meta = h('span', { class: 'meta' }), notice = h('div');
  const drawTop = () => { const s = S.s, g = groupOf(state.lit), on = inside(g), v = []; let up = 0, down = 0, lu = 0, ld = 0, amount = 0;
    for (let i = 0; i < S.n; i++) if (on(i)) { const x = s.pct[i]; v.push(x); if (x > 0) up++; else if (x < 0) down++; if (s.limit?.[i] > 0) lu++; else if (s.limit?.[i] < 0) ld++; amount += s.amount[i] || 0; }
    const m = median(v), w = g ? g.g.pct : a.market.pct;
    top.replaceChildren(stats([[g ? g.name : '全市场', num(v.length), '颗星'], ['上涨', num(up), v.length ? `占 ${pct(up / v.length, 0, false)}` : null], ['下跌', num(down), `平 ${v.length - up - down}`], ['中位数', pct(m), null, dir(m)],
      small ? null : ['加权涨跌', pct(w), '流通市值加权', dir(w)], s.limit ? ['涨停 / 跌停', `${lu} / ${ld}`] : null, small ? null : ['成交额', yi(amount)]]));
    meta.textContent = `${num(S.n)} 只沪深股票，每只一颗星` + (g ? `；亮着的是${g.name}` : '');
    notice.replaceChildren(a.gap_days.length ? h('p', { class: 'notice' }, `清洗库停在 ${a.base_day}，${a.gap_days.map(md).join('、')} 的行情还没入库：近 5 日、近 20 日暂时算不了，流通市值按 ${md(a.base_day)} 收盘估算。数据更新后自动恢复。`) : ''); };
  const drawWho = () => { const s = S.s, i = S.at.get(state.chosen);
    who.replaceChildren(...(i == null ? [h('span', { class: 'dim' }, '点一颗星看它是谁，也可以按名字或代码找。')] : [h('b', {}, s.name[i]), h('span', { class: 'code' }, s.symbol[i]), `　${a.l1[s.l1[i]]} · ${a.l2[s.l2[i]] ?? '—'}　今日 `, move(s.pct[i]),
      '　近 20 日 ', move(s.ret20[i], 1), `　流通市值 ${yi(s.cap[i])}　成交额 ${yi(s.amount[i])}　换手 ${pct(S.turn[i], 1, false)}`,
      h('button', { class: 'link', type: 'button', onclick: () => light('industry:' + s.l1[i]) }, '点亮这个行业'), h('a', { class: 'link', href: '#/atlas/' + s.l1[i] }, '在热力图里看')])); };
  const choose = code => { state.chosen = code; drawWho(); if (!raf) render(); };
  const light = key => { state.lit = groupOf(key) ? key : ''; pick.value = state.lit; drawTop(); redraw(false); };

  // ---- 控件：纵向看什么、点亮哪一组、找一只股票 ----
  const pick = h('select', { 'aria-label': '点亮一组股票', onchange: e => light(e.target.value) });
  const fill = () => { const s = S.s;
    pick.replaceChildren(h('option', { value: '' }, '不点亮'), s.board ? h('optgroup', { label: '板块' }, a.groups.board.map(g => h('option', { value: 'board:' + g.id }, g.name))) : '',
      s.size ? h('optgroup', { label: '市值分层' }, a.groups.size.map(g => h('option', { value: 'size:' + g.id }, g.name.replace(' · ', '（') + '）'))) : '',
      h('optgroup', { label: '申万行业（从强到弱）' }, S.order.map(g => h('option', { value: 'industry:' + g.id }, `${g.name} ${pct(g.pct, 1)}`))));
    pick.value = state.lit; };
  const hits = h('ul', { hidden: true }), input = h('input', { type: 'text', placeholder: '找一只股票：名字或代码', 'aria-label': '找一只股票', autocomplete: 'off',
    oninput: () => { const k = input.value.trim().toUpperCase(), s = S.s, found = []; if (k) for (let i = 0; i < S.n && found.length < 8; i++) if (s.name[i].toUpperCase().includes(k) || s.symbol[i].startsWith(k)) found.push(i);
      hits.replaceChildren(...found.map(i => h('li', {}, h('button', { type: 'button', onclick: () => { choose(s.symbol[i]); input.value = ''; hits.hidden = true; } }, s.name[i], h('span', { class: 'code' }, s.symbol[i]))))); hits.hidden = !found.length; },
    onkeydown: e => { if (e.key === 'Enter') hits.querySelector('button')?.click(); else if (e.key === 'Escape') { input.value = ''; hits.hidden = true; } } });
  const views = h('div'), drawViews = () => views.replaceChildren(h('label', {}, '纵向'), segmented(VIEWS.filter(([k]) => usable(k)).map(([k, name, short]) => [k, small && short ? short : name]), state.y, k => { state.y = k; redraw(true); }));
  const controls = h('div', { class: 'controls' }, views, h('div', {}, h('label', {}, '点亮'), h('span', { class: 'pick' }, pick)), h('div', { class: 'suggest right' }, input, hits));

  // ---- 页首的山：今天个股涨跌幅的分布（高度取开方，主峰很尖时两边的坡还看得见；悬停显示的是真实家数）----
  const mountain = () => { const v = Array(BINS).fill(0), half = BINS * STEP / 2, edge = i => pct(i * STEP - half, 1); for (const x of S.s.pct) if (x != null) v[clamp(Math.floor((x + half) / STEP), 0, BINS - 1)]++;
    return { values: smooth(v.map(Math.sqrt), 1), label: i => `${i === 0 ? edge(1) + ' 以下' : i === BINS - 1 ? edge(i) + ' 以上' : edge(i) + ' ~ ' + edge(i + 1)}\n${num(v[i])} 只` }; };
  const sub = () => { const p = S.s.pct; return `${quoteDay(a.quote_time)}，${small ? '' : `${num(S.n)} 只沪深股票各是一颗星：`}${num(p.filter(x => x > 0).length)} 只上涨，${num(p.filter(x => x < 0).length)} 只下跌`; };
  const head = await masthead('星图 · 散点', sub(), { sky: 'deep', starry: 3, main: mountain() }, '近山是今天个股涨跌幅的分布：左边跌，右边涨');

  const scale = h('p', { class: 'scale sky' }, h('span', {}, '跌'), h('i'), h('span', {}, '涨'), h('span', { class: 'note' }, '星越大成交越多 · 四角星是涨停或跌停 · 两侧浅色带是 ±10% 以外，画得窄一些'));
  const guide = ['横向永远是今天的涨跌幅：中线右边是涨，左边是跌，越靠边涨跌越大。±10% 是主板的涨跌停，创业板和科创板可以到 ±20%，那一段画得窄一些。',
    '星的大小是成交额（纵向选成交额时换成流通市值），颜色越浓涨跌越大；四角星是涨停或跌停。最大的几颗写了名字。',
    '行业：每行一个申万一级行业，从强到弱排。一行的星整体偏右是普涨，只有几颗大星偏右是只涨权重；点行业名可以把这一行点亮。',
    '流通市值、成交额、换手率：看涨跌和大小、活跃程度有没有关系。比如星云往右上斜，就是大市值的比小市值的强。',
    '近 20 日：纵向是近 20 个交易日的累计涨跌，四个角分别是近期强今天还涨、近期强今天回落、近期弱今天反弹、近期弱今天还跌，角上写着各有多少只。',
    '点亮：选一个板块、市值分层或行业，这一组的星保持原色，其余的变暗，上面那行数字也换成这一组的。'];
  const body = h('div', { class: 'wrap', style: { paddingTop: '64px' } }, sheet('', '今天的星空', [meta, h('a', { class: 'link right', href: '#/stars' }, '‹ 回到色块星图')], controls, map, who, scale, notice), sheet('', '怎么看', null, h('ul', { class: 'rules' }, guide.map(t => h('li', {}, t)))));
  root.append(head, top, body);
  fill(); drawViews(); drawTop(); drawWho();

  let seen = a.quote_time, last = Date.now();
  await ctx.onLive(async () => {                                        // 和大盘页一样：报价更新了才重新取，最多三分钟一次
    if (Date.now() - last < 170000) return; last = Date.now();
    const next = await get('/api/atlas').catch(() => null);
    if (!next?.available || next.quote_time === seen) return;
    a = next; seen = a.quote_time; stop(); hover = -1; tip.style.opacity = 0; prep(); fill(); drawViews(); drawTop(); drawWho(); redraw(false);
    head.change(mountain()); const say = head.querySelector('.say p'); if (say) say.textContent = sub();
  });
}
