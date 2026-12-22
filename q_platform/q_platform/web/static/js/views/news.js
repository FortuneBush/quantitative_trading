import { h, get, sheet, empty, segmented, md } from '../lib.js';
import { newsItem } from '../parts.js';
import { masthead } from '../scene.js';

export default async function (root, ctx) {
  let items = await get('/api/news'), kind = 'key', text = '', source = '', shown = 60;
  const list = h('div'), side = h('div', { class: 'c4 stack' }), count = h('span', { class: 'meta' });
  const search = h('input', { type: 'search', placeholder: '搜索标题、正文或股票', 'aria-label': '搜索快讯', oninput: e => { text = e.target.value.trim(); shown = 60; draw(); } });
  const draw = () => {
    const hit = items.filter(n => (kind === 'all' || (kind === 'key' ? n.key : kind === 'mine' ? n.mine.length : kind === 'neg' ? n.tone < 0 : n.tone > 0)) && (!source || n.sources.includes(source)) && (!text || (n.title + n.content + n.symbols.map(s => s.name + s.symbol).join('') + n.themes.join('')).includes(text)));
    count.textContent = `${hit.length} 条`;
    const out = []; let day = '';
    for (const n of hit.slice(0, shown)) { if (n.time.slice(0, 10) !== day) { day = n.time.slice(0, 10); out.push(h('div', { class: 'day' }, day), h('ul', { class: 'feedlist' })); } out.at(-1).append(newsItem(n)); }
    list.replaceChildren(...(out.length ? out : [empty(kind === 'mine' ? '最近 36 小时没有提到你的持仓或自选股。' : '没有符合条件的快讯，换个筛选试试。')]), hit.length > shown ? h('button', { class: 'link', type: 'button', onclick: () => { shown += 60; draw(); } }, `再显示 60 条`) : '');
  };
  root.append(await masthead('资讯', '财联社、东方财富、同花顺、富途，最近 36 小时，同一条消息已合并', { sky: 'teal', main: flow(items) }, '近山是每半小时的快讯条数'),
    h('div', { class: 'wrap', style: { paddingTop: '40px' } }, h('div', { class: 'grid' }, h('section', { class: 'sheet c8' }, h('header', { style: { alignItems: 'center' } }, segmented([['key', '重要'], ['mine', '持仓自选'], ['pos', '偏多'], ['neg', '偏空'], ['all', '全部']], kind, k => { kind = k; shown = 60; draw(); }), count, h('span', { class: 'right' }, search)), list), side)));
  draw();
  let first = true;
  await ctx.onLive(async v => {
    side.replaceChildren(
      sheet('', '反复提到的题材', '近 3 小时', v.heating.length ? h('div', { class: 'tags' }, v.heating.map(x => h('button', { class: 'tag good', type: 'button', onclick: () => { search.value = text = x.name.replace(/概念$/, ''); kind = 'all'; root.querySelectorAll('.seg button').forEach((b, i) => b.setAttribute('aria-pressed', String(i === 4))); draw(); } }, `${x.name} ${x.count}`))) : empty('暂时没有。')),
      sheet('', '持仓与自选公告', '近 10 天', notices(v.watch)));
    if (!first && !text) { items = await get('/api/news'); draw(); } first = false;
  });
}
function flow(items) {
  const at = s => new Date(s.replace(' ', 'T')).getTime() / 1800000, times = items.map(n => at(n.time)).filter(Number.isFinite); if (times.length < 2) return null;
  const end = Math.floor(Math.max(...times)), start = Math.max(end - 72, Math.floor(Math.min(...times))), n = Array(end - start + 1).fill(0); times.forEach(t => { const i = Math.floor(t) - start; if (i >= 0) n[i]++; });
  return n.length < 3 ? null : { values: n, label: i => { const d = new Date((start + i) * 1800000); return `${d.getMonth() + 1} 月 ${d.getDate()} 日 ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')} 起半小时\n${n[i]} 条快讯`; } };
}
function notices(watch) {
  const rows = watch.flatMap(w => w.notices.map(n => ({ ...n, name: w.name }))).sort((a, b) => b.time.localeCompare(a.time)).slice(0, 14);
  return rows.length ? h('ul', { class: 'feedlist' }, rows.map(r => h('li', { class: 'minor' }, h('time', {}, md(r.time)), h('div', {}, h('h3', {}, h('b', {}, r.name + '　'), r.title))))) : empty('没有新公告。');
}
