import { h, get, sheet, empty, pct, num, move, stage, countUp } from '../lib.js';
import { distribution, themeList, alertList, newsItem, indexRow, headline, when, ripple } from '../parts.js';
import { scene, smooth, yearMood } from '../scene.js';

export default async function (root, ctx) {
  const [mood, papers] = await Promise.all([yearMood(), get('/api/paper')]);
  const now = mood?.mood.temperature.at(-1), title = h('h1'), line = h('p'), day = h('p'), row = h('div'), number = h('b');
  const text = v => {
    const p = v?.pulse; day.textContent = p ? when(v) : mood ? `${mood.day} 收盘` : ''; title.textContent = headline(p) || (mood ? `市场情绪${stage(now)}` : '量化研究台');
    line.textContent = p ? `${num(p.down_count)} 只下跌，${num(p.up_count)} 只上涨，两市成交 ${(p.amount / 1e12).toFixed(2)} 万亿` : '全市场报价还没有凑齐，稍等几分钟。'; row.replaceChildren(indexRow(v));
  };
  text(ctx.live());
  const t = mood?.mood.temperature;
  root.append(await scene({ full: true, sky: 'dusk', main: t ? { values: smooth(t, 3), label: i => `${mood.dates[i]}\n情绪 ${Math.round(t[i])} 度，涨停 ${mood.mood.limit_up[i]} 家` } : null,
    moon: { x: .76, y: .30 + (100 - (now ?? 50)) / 1000, r: 104, text: t ? [number, h('span', {}, `${mood.day.slice(5)} 情绪 · ${stage(now)}`)] : null } }, h('div', { class: 'say' }, day, title, line), row));
  if (t) countUp(number, now, x => String(Math.round(x)));

  const account = h('div', { class: 'wrap', style: { paddingTop: '64px' } }), curve = h('div'), board = h('div', { class: 'wrap', style: { paddingTop: '64px' } }), band = h('div');
  root.append(account, board, curve, band);
  let first = true;
  const draw = (v, a) => {
    text(v); account.replaceChildren(paperRow(a)); const p = v?.pulse;
    board.replaceChildren(h('div', { class: 'grid' },
      p ? sheet('c7', '今日盘面', `涨停 ${p.limit_up}，炸板 ${p.broken}，跌停 ${p.limit_down}`, distribution(v)) : sheet('c7', '今日盘面', null, empty(v ? '全市场报价还没有凑齐，稍等几分钟。' : '实时采集没有启动。在服务器上运行 scripts/live.sh start。')),
      sheet('c5', '要留意', null, alertList(v?.alerts || []), mood ? h('p', { class: 'lead', style: { marginTop: '18px' } }, `${mood.day} 收盘情绪 ${Math.round(now)} 度，前一天 ${Math.round(t.at(-2))} 度。`, mood.advice) : null)));
    band.className = 'band'; band.replaceChildren(h('div', { class: 'wrap', style: { paddingBottom: 0 } }, h('div', { class: 'grid' },
      sheet('c6', '实时题材', h('a', { class: 'meta right', href: '#/market' }, '全部题材'), v?.hot.length ? themeList(v.hot, 7) : empty('交易时段才有实时题材。')),
      sheet('c6', '要闻', h('a', { class: 'meta right', href: '#/news' }, '全部资讯'), v?.headlines.length ? h('ul', { class: 'feedlist' }, v.headlines.slice(0, 6).map(n => newsItem(n, { body: false }))) : empty('最近没有重要快讯。')))));
  };
  if (!ctx.live()) draw(null, papers[0]);
  const ready = ctx.onLive(async v => { const a = first ? papers[0] : (await get('/api/paper'))[0]; first = false; draw(v, a); });
  await Promise.all([ready, papers[0] ? get('/api/strategies/' + papers[0].strategy).then(s => curve.replaceWith(trail(s))).catch(() => null) : null]);
}
function paperRow(a) {
  if (!a) return sheet('', '模拟盘', null, empty('还没有模拟账户。'));
  const nav = a.live?.nav ?? a.nav;
  return h('div', { class: 'grid', style: { alignItems: 'end' } },
    sheet('c5', '模拟盘', h('a', { class: 'meta', href: '#/paper' }, '看持仓明细'), countUp(h('div', { class: 'big' }), nav, x => num(x)),
      h('p', { class: 'facts' }, a.live ? h('span', {}, '今日 ', move(nav / a.nav - 1)) : null, h('span', {}, '累计 ', move(nav / a.capital - 1)), h('span', {}, `持有 ${a.positions.length} 只`))),
    h('div', { class: 'c7' }, ripple(a.positions)));
}
// 通栏的回测曲线：策略和股池等权，对数坐标
function trail(s) {
  const W = 1200, H = 330, pick = v => v.filter((_, i) => i % 5 === 0 || i === v.length - 1), a = pick(s.series['策略']), b = pick(s.series['股池等权']), all = [...a, ...b].filter(x => x > 0), lo = Math.log(Math.min(...all) * .95), hi = Math.log(Math.max(...all) * 1.05);
  const path = v => v.map((y, i) => `${i ? 'L' : 'M'}${(i / (v.length - 1) * W).toFixed(1)} ${(H - (Math.log(y) - lo) / (hi - lo) * H).toFixed(1)}`).join(''), el = (tag, o, ...kids) => { const e = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(o)) e.setAttribute(k, v); e.append(...kids); return e; };
  const years = Math.round((new Date(s.end) - new Date(s.start)) / 31557600000), all0 = s.summary['全区间'], line = (d, color, width) => el('path', { d, fill: 'none', stroke: color, 'stroke-width': width, 'vector-effect': 'non-scaling-stroke' });
  return h('section', { class: 'trail' }, h('div', { class: 'wrap', style: { paddingBottom: 0 } }, sheet('', `${years} 年回测，${num(s.capital / 1e4)} 万变 ${num(s.capital * (1 + all0.total_return) / 1e4)} 万`, h('a', { class: 'meta', href: '#/strategies/' + s.strategy }, '看策略详情'),
    h('p', { class: 'lead' }, `最大回撤 ${pct(Math.abs(all0.max_drawdown), 0, false)}，${s.verdict === '通过' ? '样本外表现已通过门槛' : `${+s.dev_end.slice(0, 4) + 1} 年以后的样本外表现还没有通过门槛`}。月色是策略，蓝色是股池等权，对数坐标。`))),
    el('svg', { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' }, el('defs', {}, el('linearGradient', { id: 'trail', x2: 0, y2: 1 }, el('stop', { 'stop-color': '#ffd89c', 'stop-opacity': .4 }), el('stop', { offset: 1, 'stop-color': '#ffd89c', 'stop-opacity': 0 }))),
      el('path', { d: path(a) + `L${W} ${H}L0 ${H}Z`, fill: 'url(#trail)' }), line(path(b), '#5b8def', 1.8), line(path(a), '#ffd89c', 2.8)));
}
