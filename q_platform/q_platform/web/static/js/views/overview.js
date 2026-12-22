import { h, get, sheet, empty, pct, num, move, dir, stage, md, stock, heatColor } from '../lib.js';
import { moodBand, distribution, themeList, alertList, newsItem } from '../parts.js';

export default async function (root, ctx) {
  const [mood, papers] = await Promise.all([get('/api/mood'), get('/api/paper')]);
  if (mood) {
    const t = mood.mood.temperature, now = t.at(-1), last = t.at(-2);
    root.append(h('section', { class: 'hero' },
      h('div', {}, h('div', { class: 'when' }, `市场情绪 · ${mood.day} 收盘`), h('div', { class: 'temp' }, h('b', {}, Math.round(now)), h('span', {}, stage(now), h('i', { style: { background: heatColor(now) } }))),
        h('p', { class: 'lead' }, `前一交易日 ${Math.round(last)} 度。`, mood.advice)),
      moodBand(mood)));
  }
  const spot = h('div', { class: 'grid' });
  root.append(spot);
  const draw = (v, account) => {
    const p = v.pulse;
    spot.replaceChildren(
      p ? sheet('c5', '今日盘面', `涨 ${num(p.up_count)}　跌 ${num(p.down_count)}　平 ${num(p.flat_count)}`, distribution(v),
        h('p', { class: 'soft', style: { margin: '10px 0 0' } }, `涨停 ${p.limit_up}，炸板 ${p.broken}，跌停 ${p.limit_down}，成交 ${(p.amount / 1e12).toFixed(2)} 万亿`)) : sheet('c5', '今日盘面', null, empty('全市场报价还没有凑齐，稍等几分钟。')),
      paperSheet(account), sheet('c3', '要留意', null, alertList(v.alerts)),
      sheet('c6', '实时题材', h('a', { class: 'meta right', href: '#/market' }, '全部'), v.hot.length ? themeList(v.hot, 7) : empty('交易时段才有实时题材。')),
      sheet('c6', '重要快讯', h('a', { class: 'meta right', href: '#/news' }, '全部'), v.headlines.length ? h('ul', { class: 'feedlist' }, v.headlines.slice(0, 6).map(n => newsItem(n, { body: false }))) : empty('最近没有重要快讯。')));
  };
  if (!ctx.live()) spot.append(paperSheet(papers[0]), sheet('c8', '实时盘面', null, empty('实时采集没有启动。在服务器上运行 scripts/live.sh start。')));
  let first = true;
  ctx.onLive(async v => { const account = first ? papers[0] : (await get('/api/paper'))[0]; first = false; draw(v, account); });
}
function paperSheet(a) {
  if (!a) return sheet('c4', '模拟盘', null, empty('还没有模拟账户。'));
  const nav = a.live?.nav ?? a.nav, today = a.live ? nav / a.nav - 1 : null, moved = a.positions.filter(p => p.pct != null).sort((x, y) => y.pct - x.pct);
  const row = p => h('tr', {}, h('td', {}, stock(p)), h('td', { class: 'r ' + dir(p.pct) }, pct(p.pct)));
  return sheet('c4', '模拟盘', h('a', { class: 'meta right', href: '#/paper' }, '持仓明细'),
    h('div', { class: 'big' }, num(nav)), h('p', { class: 'soft', style: { margin: '6px 0 14px' } }, a.live ? ['今日 ', move(today), '　累计 '] : '累计 ', move(nav / a.capital - 1), `　持有 ${a.positions.length} 只`),
    moved.length ? h('table', {}, h('tbody', {}, moved.slice(0, 2).map(row), moved.slice(-3).map(row))) : empty('交易时段会显示持仓的实时涨跌。'));
}
