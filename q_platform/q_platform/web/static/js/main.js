import { h, svgIcon, get, pct, num, dir, clock, sweepCharts, redrawCharts, empty } from './lib.js';
import overview from './views/overview.js';
import market from './views/market.js';
import news from './views/news.js';
import paper from './views/paper.js';
import strategies from './views/strategies.js';
import factors from './views/factors.js';
import system from './views/system.js';

const PAGES = [
  ['overview', '总览', overview, 'M3 11.500 10 4l7 7.500M5 10v6h10v-6'],
  ['market', '行情与热点', market, 'M3 16h14M5 13V9M9 13V4M13 13V7M17 13v-3'],
  ['news', '资讯', news, 'M4 4h9v12H5a1 1 0 0 1-1-1zM13 8h3v7a1 1 0 0 1-1 1M6.500 7.500h4M6.500 10.500h4'],
  ['paper', '模拟盘', paper, 'M3 6h14v10H3zM3 9.500h14M7 6V4h6v2'],
  ['strategies', '策略', strategies, 'M3 15l4.500-5 3.500 3 6-8M13 5h4v4'],
  ['factors', '因子', factors, 'M4 5h12M4 10h12M4 15h12M7 3.500v3M13 8.500v3M9 13.500v3'],
  ['system', '数据与系统', system, 'M4 5.500C4 4 16 4 16 5.500v9C16 16 4 16 4 14.500zM4 5.500C4 7 16 7 16 5.500M4 10c0 1.500 12 1.500 12 0'],
];
const nav = document.getElementById('nav'), view = document.getElementById('view'), tape = document.getElementById('tape'), dot = document.getElementById('pulse-dot');
nav.append(...PAGES.map(([id, label, , d]) => h('a', { href: '#/' + id, 'data-id': id }, svgIcon(d), h('span', {}, label))));

const ctx = { live: null, listeners: new Set(), onLive(fn) { this.listeners.add(fn); if (this.live) fn(this.live); } };
let turn = 0;
async function route() {
  const [id, ...rest] = (location.hash.replace(/^#\//, '') || 'overview').split('/');
  const page = PAGES.find(p => p[0] === id) || PAGES[0], mine = ++turn;
  nav.querySelectorAll('a').forEach(a => a.dataset.id === page[0] ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current'));
  document.title = page[1] + ' · 量化研究台';
  ctx.listeners.clear();
  const root = h('div');
  try { await page[2](root, { live: () => ctx.live, onLive: fn => { if (mine === turn) ctx.onLive(fn); }, args: rest }); }
  catch (e) { console.error(e); root.replaceChildren(h('p', { class: 'notice' }, '这一页没有加载出来：' + e.message)); }
  if (mine !== turn) return;
  view.replaceChildren(root); sweepCharts(); window.scrollTo(0, 0);
}
async function poll() {
  try {
    const v = await get('/api/live');
    const late = !v.available || v.age > 600;
    dot.className = 'feed ' + (late ? 'late' : 'on');
    dot.replaceChildren(h('i'), h('span', {}, !v.available ? '实时采集没有启动' : late ? '采集已停 ' + Math.round(v.age / 60) + ' 分钟' : '实时采集 ' + clock(v.at)));
    if (v.available) {
      ctx.live = v;
      tape.replaceChildren(...(v.indices || []).map(i => h('div', {}, h('span', {}, i.name), h('b', { class: 'num' }, num(i.price, 2)), h('em', { class: 'num ' + dir(i.pct) }, pct(i.pct)))),
        v.quote_time ? h('div', { class: 'right' }, h('span', { class: 'dim' }, '盘面 ' + v.quote_time)) : null);
      ctx.listeners.forEach(fn => fn(v));
    }
  } catch (e) { dot.className = 'feed late'; dot.replaceChildren(h('i'), h('span', {}, '连不上服务器')); }
}
const themeButton = document.getElementById('theme'), dark = () => (document.documentElement.dataset.theme || (matchMedia('(prefers-color-scheme:dark)').matches ? 'dark' : 'light')) === 'dark';
const label = () => { themeButton.textContent = dark() ? '切换到浅色' : '切换到深色'; };
themeButton.onclick = () => { const t = dark() ? 'light' : 'dark'; document.documentElement.dataset.theme = t; try { localStorage.setItem('theme', t); } catch {} label(); redrawCharts(); };
matchMedia('(prefers-color-scheme:dark)').addEventListener('change', () => { label(); redrawCharts(); });
label();
addEventListener('hashchange', route);
poll().then(route); setInterval(poll, 30000);
