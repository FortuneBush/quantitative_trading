import { h, get, sheet, empty, segmented, md } from '../lib.js';
import { newsItem } from '../parts.js';

export default async function (root, ctx) {
  let items = await get('/api/news'), kind = 'key', text = '', source = '', shown = 60;
  const list = h('div'), side = h('div', { class: 'c4', style: { display: 'grid', gap: '16px', alignContent: 'start' } }), count = h('span', { class: 'meta' });
  const search = h('input', { type: 'search', placeholder: '搜索标题、正文或股票', 'aria-label': '搜索快讯', oninput: e => { text = e.target.value.trim(); shown = 60; draw(); } });
  const draw = () => {
    const hit = items.filter(n => (kind === 'all' || (kind === 'key' ? n.key : kind === 'mine' ? n.mine.length : kind === 'neg' ? n.tone < 0 : n.tone > 0)) && (!source || n.sources.includes(source)) && (!text || (n.title + n.content + n.symbols.map(s => s.name + s.symbol).join('') + n.themes.join('')).includes(text)));
    count.textContent = `${hit.length} 条`;
    const out = []; let day = '';
    for (const n of hit.slice(0, shown)) { if (n.time.slice(0, 10) !== day) { day = n.time.slice(0, 10); out.push(h('div', { class: 'day' }, day), h('ul', { class: 'feedlist' })); } out.at(-1).append(newsItem(n)); }
    list.replaceChildren(...(out.length ? out : [empty(kind === 'mine' ? '最近 36 小时没有提到你的持仓或自选股。' : '没有符合条件的快讯，换个筛选试试。')]), hit.length > shown ? h('button', { class: 'link', type: 'button', onclick: () => { shown += 60; draw(); } }, `再显示 60 条`) : '');
  };
  root.append(h('div', { class: 'pagehead' }, h('h1', {}, '资讯'), h('p', {}, '财联社、东方财富、同花顺、富途，最近 36 小时，同一条消息已合并')),
    h('div', { class: 'grid' }, h('section', { class: 'sheet c8' }, h('header', { style: { alignItems: 'center' } }, segmented([['key', '重要'], ['mine', '持仓自选'], ['pos', '偏多'], ['neg', '偏空'], ['all', '全部']], kind, k => { kind = k; shown = 60; draw(); }), count, h('span', { class: 'right' }, search)), list), side));
  draw();
  let first = true;
  ctx.onLive(async v => {
    side.replaceChildren(
      sheet('', '反复提到的题材', '近 3 小时', v.heating.length ? h('div', { class: 'tags' }, v.heating.map(x => h('button', { class: 'tag good', type: 'button', style: { border: 0, cursor: 'pointer' }, onclick: () => { search.value = text = x.name.replace(/概念$/, ''); kind = 'all'; root.querySelectorAll('.seg button').forEach((b, i) => b.setAttribute('aria-pressed', String(i === 4))); draw(); } }, `${x.name} ${x.count}`))) : empty('暂时没有。')),
      sheet('', '持仓与自选公告', '近 10 天', notices(v.watch)));
    if (!first && !text) { items = await get('/api/news'); draw(); } first = false;
  });
}
function notices(watch) {
  const rows = watch.flatMap(w => w.notices.map(n => ({ ...n, name: w.name }))).sort((a, b) => b.time.localeCompare(a.time)).slice(0, 14);
  return rows.length ? h('ul', { class: 'feedlist' }, rows.map(r => h('li', { class: 'minor' }, h('time', {}, md(r.time)), h('div', {}, h('h3', {}, h('b', {}, r.name + '　'), r.title))))) : empty('没有新公告。');
}
