import { h, get, pct, num, dir, clock, sweepCharts, fresh } from './lib.js';
import overview from './views/overview.js';
import outlook from './views/outlook.js';
import atlas from './views/atlas.js';
import stars from './views/starmap.js';
import market from './views/market.js';
import news from './views/news.js';
import paper from './views/paper.js';
import strategies from './views/strategies.js';
import factors from './views/factors.js';
import system from './views/system.js';

const PAGES = [['overview', '总览', overview], ['outlook', '明日参考', outlook], ['atlas', '大盘', atlas], ['stars', '星图', stars], ['market', '行情与热点', market], ['news', '资讯', news], ['paper', '模拟盘', paper], ['strategies', '策略', strategies], ['factors', '因子', factors], ['system', '数据与系统', system]];
const nav = document.getElementById('nav'), view = document.getElementById('view'), feed = document.getElementById('feed');
nav.append(...PAGES.map(([id, label]) => h('a', { href: '#/' + id, 'data-id': id }, label)));

const ctx = { live: null, listeners: new Set(), onLive(fn) { this.listeners.add(fn); if (this.live) return fn(this.live); } };
let turn = 0, settle;
async function route() {
  const [id, ...rest] = (location.hash.replace(/^#\//, '') || 'overview').split('/');
  const page = PAGES.find(p => p[0] === id) || PAGES[0], mine = ++turn;
  nav.querySelectorAll('a').forEach(a => { if (a.dataset.id !== page[0]) return a.removeAttribute('aria-current'); a.setAttribute('aria-current', 'page'); nav.scrollTo({ left: a.offsetLeft - nav.offsetLeft - 40 }); });
  document.title = page[1] + ' · 量化研究台';
  ctx.listeners.clear(); fresh.on = true;
  const root = h('div', { class: 'fresh' });
  try { await page[2](root, { live: () => ctx.live, onLive: fn => mine === turn ? ctx.onLive(fn) : null, args: rest }); }
  catch (e) { console.error(e); root.replaceChildren(h('div', { class: 'wrap', style: { paddingTop: '46px' } }, h('p', { class: 'notice' }, '这一页没有加载出来：' + e.message))); }
  if (mine !== turn) return;
  view.replaceChildren(root); sweepCharts(); window.scrollTo(0, 0);
  clearTimeout(settle); settle = setTimeout(() => { fresh.on = false; root.classList.remove('fresh'); }, 3200);
}
async function poll() {
  const say = (state, text) => { feed.className = 'feed ' + state; feed.title = text; feed.replaceChildren(h('i'), h('span', {}, text)); };
  try {
    const v = await get('/api/live'), late = !v.available || v.age > 600, gone = v.down || [];                 // gone：该在却不在的常驻进程
    say(late || gone.length ? 'late' : 'on', gone.length ? `${gone.join('、')}没有在运行` : !v.available ? '实时采集没有启动' : late ? `采集已停 ${Math.round(v.age / 60)} 分钟` : `实时采集 ${clock(v.at)}`);
    if (v.available) { ctx.live = v; for (const fn of ctx.listeners) Promise.resolve(fn(v)).catch(e => console.error(e)); }
  } catch { say('late', '连不上服务器'); }
}
addEventListener('hashchange', route);
poll().then(route); setInterval(poll, 30000);
