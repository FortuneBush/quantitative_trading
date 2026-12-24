// 山水画面：山脊由数据画成。近山是本页的主角（悬停看数值），远山默认是过去一年的市场情绪。
import { h, get, rgb } from './lib.js';

const GROUND = '#0b1524', PAD = 60;
// 天色：天顶、上空、霞光、地平线
const SKIES = {
  dusk: ['#13203a', '#3f5078', '#a98494', '#f1bf98'], glow: ['#152440', '#45597f', '#b98a8c', '#f8c89b'], deep: ['#0a1130', '#232f66', '#6b6397', '#e0b2a6'], dawn: ['#162743', '#4a6388', '#c58f86', '#ffcf9c'], teal: ['#0e2033', '#28566c', '#7fa39f', '#ecd0a2'], rose: ['#1b1d3b', '#574d7c', '#b67e93', '#f3b9a0'],
  violet: ['#11122c', '#363769', '#8270a3', '#dcabb6'], ice: ['#0a1730', '#214269', '#6289a9', '#c9d6d2'], night: ['#080f1e', '#172c4e', '#405e83', '#93a9bb'],
};
const calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
const ease = t => 1 - (1 - t) ** 4, clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const blend = (a, b, t, alpha = 1) => { const x = rgb(a), y = rgb(b); return `rgba(${x.map((v, i) => Math.round(v + (y[i] - v) * t)).join(',')},${alpha})`; };
export const smooth = (v, w) => v.map((_, i) => { const a = v.slice(Math.max(0, i - w), i + w + 1).filter(Number.isFinite); return a.length ? a.reduce((s, x) => s + x, 0) / a.length : 0; });
const norm = v => { const lo = Math.min(...v), d = Math.max(...v) - lo; return v.map(x => d ? (x - lo) / d : .5); };
const thin = (v, n) => v.length <= n ? v : Array.from({ length: n }, (_, i) => v[Math.round(i * (v.length - 1) / (n - 1))]);
// 少量条目各成一峰：峰高 = 数值，两峰之间是山谷
const peaks = v => {
  const sorted = [...v].sort((a, b) => a - b), a = norm(v).map((x, i) => .22 + .39 * x + .39 * sorted.indexOf(v[i]) / Math.max(1, v.length - 1)), n = a.length;      // 掺入名次，免得一个极端值把其他山压平；高低顺序不变
  return Array.from({ length: n * 12 }, (_, k) => { const x = k / 12 - .5 + 1 / 24; return Math.max(0, ...a.map((y, i) => y - Math.abs(x - i) ** .9 * (.34 + .2 * Math.sin(i * 2.4) * Math.sign(x - i)))); }); };

let moodCache;
export const yearMood = () => (moodCache ||= get('/api/mood').catch(() => null)).then(m => { if (!m) moodCache = null; return m; });
const FALLBACK = Array.from({ length: 120 }, (_, i) => Math.sin(i / 7) + Math.sin(i / 17 + 1) * 1.4 + Math.sin(i / 2.7) * .3);
const farFrom = m => m ? [smooth(m.mood.amount, 9), smooth(m.mood.up_ratio, 7), smooth(m.mood.limit_up, 4)] : [FALLBACK, [...FALLBACK].reverse(), smooth(FALLBACK, 2)];

/* main: {values, peaked, label(i)}；far: 三条序列；moon: {x, y, r, text}（x、y 是占画面的比例）；starry: 星星比平常多几倍 */
export async function scene({ sky = 'dusk', full = false, main, far, moon = {}, starry = 1 }, ...kids) {
  const mood = far && main ? null : await yearMood(), tones = SKIES[sky], c = h('canvas', { 'aria-hidden': 'true' }), tip = h('div', { class: 'ridge' });
  const badge = moon.text ? h('div', { class: 'moon' }, moon.text) : null, el = h('div', { class: 'scene' + (full ? ' full' : '') }, c, badge, kids, tip), g = c.getContext('2d');
  const WIDE = full ? [[.60, .20, 6], [.69, .22, 12], [.78, .20, 22], [.85, .17, 36]] : [[.74, .17, 6], [.82, .19, 12], [.90, .18, 22], [.955, .20, 34]], TALL = [[.57, .09, 4], [.63, .10, 8], [.685, .09, 14], [.735, .09, 20]];       // 竖屏的山要矮，给下方指数留地方
  let geo = WIDE;
  let W = 0, H = 0, layers = [], stars = [], mist, pan = 0, aim = 0, born = 0, before = 0, seen = true, shown = false, frame = 0, seed = 7;
  const rgbHex = (a, b, t) => '#' + rgb(a).map((v, i) => Math.round(v + (rgb(b)[i] - v) * t).toString(16).padStart(2, '0')).join('');
  // 由远及近：霞光色 → 天色 → 地色，越近越冷越暗
  const shades = [[rgbHex(tones[2], tones[1], .12), rgbHex(tones[3], tones[2], .35)], [rgbHex(tones[2], tones[1], .62), rgbHex(tones[2], tones[1], .15)], [rgbHex(tones[1], GROUND, .28), rgbHex(tones[2], tones[1], .72)], [rgbHex(tones[1], GROUND, .82), GROUND]];
  const rnd = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  let near = main || { values: mood ? smooth(mood.mood.temperature, 3) : FALLBACK }, back = far || farFrom(mood);

  function ridge(values, i) {
    const r = Math.min(devicePixelRatio || 1, 2), last = i === 3, [base, amp] = geo[i], v = norm(values), n = v.length, wide = W + PAD * 2, o = document.createElement('canvas'), steps = Math.max(2, Math.round(1150 / n)), pts = [];
    o.width = wide * r; o.height = H * r; const k = o.getContext('2d'); k.scale(r, r);
    const Y = x => { const a = clamp(Math.floor(x), 0, n - 1), b = Math.min(a + 1, n - 1); return H * (base - amp * (v[a] + (v[b] - v[a]) * (x - a))); };
    const knots = Array.from({ length: 141 }, () => rnd() - .5), rough = last && (near.peaked || n < 150) ? .055 : 0;                       // 数据点少时补上岩石的起伏
    for (let q = 0; q <= (n - 1) * steps; q++) { const x = q / steps, u = x / (n - 1), z = u * 139.99, j = Math.floor(z); pts.push([u * wide, Y(x) + (rnd() - .5) * H * .006 + (knots[j] + (knots[j + 1] - knots[j]) * (z - j)) * H * rough]); }
    const outline = () => { k.beginPath(); k.moveTo(0, H); pts.forEach(p => k.lineTo(p[0], p[1])); k.lineTo(wide, H); k.closePath(); };
    const f = k.createLinearGradient(0, H * (base - amp), 0, last ? H : H * (base + .1)); const [hi, lo] = shades[i]; f.addColorStop(0, hi); f.addColorStop(1, lo); outline(); k.fillStyle = f; k.fill();
    k.save(); outline(); k.clip(); k.globalAlpha = last ? .75 : .42; const tone = last ? '#050b14' : blend(tones[1], GROUND, .45).replace(/,1\)$/, ')').replace('rgba', 'rgb'), clear = last ? '#050b1400' : tone.replace('rgb', 'rgba').replace(')', ',0)');
    const w = 9; let edge = 0;                                                                   // 背光面：从峰顶沿左坡退到山谷，再折线下来
    for (let q = w; q < pts.length - w; q++) {
      const [x, y] = pts[q]; let top = true; for (let j = 1; j <= w && top; j++) top = pts[q - j][1] >= y && pts[q + j][1] > y; if (!top) continue;
      let b = q; while (b > edge && !(pts[b][1] > y + H * .012 && pts[Math.max(0, b - 5)][1] < pts[b][1] - 1)) b--;
      const drop = Math.max(H * .05, (pts[b][1] - y) * 1.5), span = Math.max(12, x - pts[b][0]);
      k.beginPath(); k.moveTo(pts[b][0], pts[b][1]); for (let j = b; j <= q; j++) k.lineTo(pts[j][0], pts[j][1]);
      for (const [dx, dy] of [[.10, .22], [-.04, .38], [.16, .60], [.02, .78], [.12, 1]]) k.lineTo(x + dx * span, y + dy * drop); k.lineTo(pts[b][0] - span * .15, pts[b][1] + drop * .55); k.closePath();
      const s = k.createLinearGradient(0, y, 0, y + drop); s.addColorStop(0, tone); s.addColorStop(1, clear); k.fillStyle = s; k.fill(); edge = q;
    }
    k.restore(); k.beginPath(); pts.forEach((p, q) => q ? k.lineTo(p[0], p[1]) : k.moveTo(p[0], p[1])); k.strokeStyle = blend(tones[3], '#ffffff', .3, last ? .42 : .3); k.lineWidth = 1.2; k.stroke();
    return { o, Y, n };
  }
  const fit = v => W < 700 && v.length > 100 ? thin(smooth(v, 3), 100) : thin(v, 420);
  const front = () => ridge(near.peaked ? peaks(near.values) : fit(near.values), 3);
  function build() {
    const r = Math.min(devicePixelRatio || 1, 2); W = c.clientWidth; H = c.clientHeight; if (!W || !H) return false; geo = full && W < 700 ? TALL : WIDE;
    c.width = W * r; c.height = H * r; g.setTransform(r, 0, 0, r, 0, 0); seed = 7;
    layers = [...back.map((v, i) => ridge(fit(v), i)), front()];
    mist = document.createElement('canvas'); mist.width = 900; mist.height = 160; const m = mist.getContext('2d');
    for (let i = 0; i < 26; i++) { const R = 70 + rnd() * 90; m.save(); m.translate(120 + rnd() * 660, 80); m.scale(1.5, .42); const f = m.createRadialGradient(0, 0, 0, 0, 0, R); f.addColorStop(0, blend(tones[3], '#ffffff', .4, .12)); f.addColorStop(1, blend(tones[3], '#ffffff', .4, 0)); m.fillStyle = f; m.fillRect(-R, -R, R * 2, R * 2); m.restore(); }
    stars = Array.from({ length: Math.round(W / 20 * starry) }, () => [rnd() * W, rnd() * H * (full ? .3 : starry > 1 ? .58 : .42), rnd() * 1.1 + .3, rnd() * 6]);
    return true;
  }
  const place = () => W < 700 ? (full ? [W * .77, H * .405, 60] : [W * .86, 122, 24]) : [W * (moon.x ?? .82), H * (moon.y ?? .36), moon.r ?? 46];
  function paint(t) {
    born ||= t; const age = calm ? 99 : (t - born) / 1000, s = g.createLinearGradient(0, 0, 0, H * (full ? .72 : .86));
    s.addColorStop(0, tones[0]); s.addColorStop(.38, tones[1]); s.addColorStop(.72, tones[2]); s.addColorStop(1, tones[3]); g.fillStyle = s; g.fillRect(0, 0, W, H);
    g.fillStyle = '#fff'; for (const [x, y, r, p] of stars) { g.globalAlpha = .35 + .35 * Math.sin(t / 900 + p); g.beginPath(); g.arc(x, y, r, 0, 7); g.fill(); } g.globalAlpha = 1;
    pan += (aim - pan) * .1; let [x, y, r] = place(); y += (1 - ease(clamp(age / 2.2, 0, 1))) * H * .3; x -= pan * 4;
    const glow = g.createRadialGradient(x, y, r * .8, x, y, r * 4); for (let i = 0; i <= 10; i++) glow.addColorStop(i / 10, `rgba(255,222,176,${(.42 * (1 - i / 10) ** 2.6).toFixed(3)})`); g.fillStyle = glow; g.fillRect(x - r * 4, y - r * 4, r * 8, r * 8);
    const f = g.createRadialGradient(x - r * .3, y - r * .35, r * .1, x, y, r); f.addColorStop(0, '#fff6e2'); f.addColorStop(1, '#ffd9a1'); g.fillStyle = f; g.beginPath(); g.arc(x, y, r, 0, 7); g.fill();
    if (badge) { badge.style.left = x + 'px'; badge.style.top = y + 'px'; }
    layers.forEach((l, i) => {
      g.drawImage(l.o, -PAD - pan * geo[i][2], (1 - ease(clamp((age - i * .12) / 1.6, 0, 1))) * H * .2, W + PAD * 2, H);
      if (i < 3) for (let j = 0; j < 3; j++) { const w = W * .9; g.drawImage(mist, (t / (150 - i * 30) + j * W * .75 + i * 260) % (W + w * 1.4) - w, H * (geo[i][0] - .06), w, H * .17); }
    });
    const foot = g.createLinearGradient(0, H * .84, 0, H); foot.addColorStop(0, 'rgba(11,21,36,0)'); foot.addColorStop(1, GROUND); g.fillStyle = foot; g.fillRect(0, H * .84, W, H * .16 + 1);        // 画面底边融进地面
  }
  function loop(t) {
    frame = 0; if (!el.isConnected) { if (shown) stop(); return; }                             // 还没挂上页面就先等着，挂上时尺寸变化会再唤醒
    shown = true; if (t - before > 30) { before = t; if (W || build()) paint(t); } if (seen && !calm) frame = requestAnimationFrame(loop); }
  const wake = () => { frame ||= requestAnimationFrame(loop); };
  const size = new ResizeObserver(() => { if (c.clientWidth !== W || c.clientHeight !== H) { if (build()) paint(performance.now()); } wake(); });
  const sight = new IntersectionObserver(e => { seen = e.at(-1).isIntersecting; if (seen) wake(); });      // 滚出视野就停，不白费电
  const stop = () => { size.disconnect(); sight.disconnect(); };
  size.observe(c); sight.observe(c);
  el.addEventListener('pointermove', e => {
    const b = el.getBoundingClientRect(), x = e.clientX - b.left, y = e.clientY - b.top; if (!calm) aim = x / W * 2 - 1; if (!near.label || !layers[3]) return;
    const l = layers[3], at = clamp((x + PAD + pan * geo[3][2]) / (W + PAD * 2), 0, 1), ry = l.Y(at * (l.n - 1)), count = near.values.length, i = near.peaked ? clamp(Math.floor(at * count), 0, count - 1) : Math.round(at * (count - 1)), show = y > ry - 70 && (!full || y < H * .84);
    tip.style.opacity = show ? 1 : 0; if (show) { tip.textContent = near.label(i); tip.style.left = clamp(x + 14, 8, W - tip.offsetWidth - 8) + 'px'; tip.style.top = Math.max(76, ry - tip.offsetHeight - 14) + 'px'; } });
  el.addEventListener('pointerleave', () => { aim = 0; tip.style.opacity = 0; });
  el.change = (next, others) => { near = next; if (others) back = others; if (W) { build(); paint(performance.now()); } wake(); };
  return el;
}
// 内页页首：标题写在天上，近山是本页的数据
const MOON = { glow: [.61, .52], deep: [.635, .485], dawn: [.66, .45], teal: [.71, .37], rose: [.76, .31], violet: [.81, .28], ice: [.86, .31], night: [.90, .38] };        // 逐页沿弧线西行
export const masthead = (title, sub, options, note) => scene({ moon: { x: MOON[options.sky][0], y: MOON[options.sky][1] }, ...options }, h('div', { class: 'say' }, h('h1', {}, title), sub ? h('p', {}, sub) : null), note ? h('p', { class: 'legend' }, note) : null);
