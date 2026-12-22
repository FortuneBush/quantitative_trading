import { h, get, sheet, empty, pct, num, stats, segmented, table, chart, base, axisX, axisY, css, clock, move, md } from '../lib.js';
import { distribution, themeList, moodBand } from '../parts.js';

export default async function (root, ctx) {
  const mood = await get('/api/mood');
  const top = h('div'), board = h('div', { class: 'grid' });
  root.append(h('div', { class: 'pagehead' }, h('h1', {}, '行情与热点')), top, board);
  if (mood) root.append(forecast(mood));
  let trace = null;
  ctx.onLive(async v => {
    trace = await get('/api/pulse');
    const p = v.pulse;
    top.replaceChildren(p ? h('div', { style: { margin: '0 0 20px' } }, stats([['上涨占比', pct(p.up_ratio, 0, false)], ['涨跌中位数', pct(p.median), null, p.median > 0 ? 'up' : 'down'], ['涨停', p.limit_up, '炸板 ' + p.broken], ['跌停', p.limit_down], ['成交额', (p.amount / 1e12).toFixed(2), '万亿'], ['昨收情绪', Math.round(v.temperature), '度']])) : '');
    board.replaceChildren(
      p ? sheet('c6', '涨跌分布', `${num(p.up_count + p.down_count + p.flat_count)} 只股票`, distribution(v, 240)) : sheet('c6', '涨跌分布', null, empty('全市场报价还没有凑齐。')),
      sheet('c6', '盘中走势', '上涨占比与涨停家数', trace.length > 1 ? intraday(trace) : empty('积累几次统计后开始画线。')),
      sheet('c8', '实时题材', '成分平均涨幅，走势同步的已合并', v.hot.length ? themeList(v.hot, 12) : empty('交易时段才有实时题材。')),
      sheet('c4', '消息升温', '近 3 小时提及次数', v.heating.length ? h('table', {}, h('tbody', {}, v.heating.slice(0, 12).map(x => h('tr', {}, h('td', {}, x.name), h('td', { class: 'r' }, x.count + ' 条'), h('td', { class: 'r dim' }, x.ratio == null ? '积累中' : x.ratio.toFixed(1) + ' 倍'))))) : empty('最近 3 小时没有题材被反复提到。')));
  });
}
const intraday = rows => chart(240, () => ({ ...base({ grid: { top: 34 } }), legend: { top: 0, left: 0, icon: 'roundRect', itemWidth: 16, itemHeight: 3, textStyle: { color: css('ink-2') } },
  xAxis: axisX(rows.map(r => clock(r.taken_at))), yAxis: [axisY({ axis: { min: 0, max: 1, scale: false }, label: { formatter: v => v * 100 + '%' } })],
  tooltip: { ...base().tooltip, formatter: p => { const r = rows[p[0].dataIndex]; return `${clock(r.taken_at)}<br>上涨占比 <b>${pct(r.up_ratio, 0, false)}</b><br>涨停 ${r.limit_up}，跌停 ${r.limit_down}，炸板 ${r.broken}`; } },
  series: [{ name: '上涨占比', type: 'line', data: rows.map(r => r.up_ratio), showSymbol: rows.length < 12, symbolSize: 6, color: css('indigo'), lineStyle: { width: 2.4 }, areaStyle: { color: css('wash') } }] }));
function forecast(m) {
  const kinds = [['theme', '题材'], ['industry', '申万行业']].filter(([k]) => m.forecast[k]?.length), body = h('div');
  const show = k => body.replaceChildren(table([
    { key: 'name', label: k === 'theme' ? '题材' : '行业', cell: r => [h('b', { style: { fontWeight: 600 } }, r.name), r.same?.length ? h('div', { class: 'sub' }, '同一主线：' + r.same.join('、')) : null] },
    { key: 'p', label: '走强概率', right: true, cell: r => [h('span', { class: 'bar', style: { width: r.p * 130 + 'px', marginRight: '10px' } }), pct(r.p, 0, false)] },
    { key: 'ret1', label: '当日', right: true, cell: r => move(r.ret1) }, { key: 'ret5', label: '5 日', right: true, cell: r => move(r.ret5) },
    { key: 'limits', label: '涨停', right: true, cell: r => `${r.limits}/${r.count}` },
    { key: 'leaders', label: '领头股', fixed: true, cell: r => r.leaders.map(l => l[1] + (l[2] > 1 ? `（${l[2]} 连板）` : '')).join('、') }], m.forecast[k], { sort: ['p', 'desc'] }));
  if (kinds.length) show(kinds[0][0]);
  const score = m.scoreboard.length ? table([{ key: 'kind', label: '类型', cell: r => r.kind === 'theme' ? '题材' : '行业' }, { key: 'timely', label: '性质', cell: r => r.timely ? '事前' : '补录' }, { key: 'days', label: '天数', right: true }, { key: 'hit', label: '命中率', right: true, cell: r => pct(r.hit, 0, false) },
    { key: 'expected', label: '模型预期', right: true, cell: r => pct(r.expected, 0, false) }, { key: 'excess', label: '开盘追入超额', right: true, cell: r => move(r.excess) }], m.scoreboard)
    : empty('还没有到期的预测。目标日收盘并更新数据后，这里会自动记分。');
  return h('div', { class: 'grid', style: { marginTop: '16px' } },
    sheet('c8', `${md(m.for)} 关注名单`, ['随机水平是 20%', h('span', { class: 'right' }, segmented(kinds, kinds[0]?.[0], show))], body),
    h('div', { class: 'c4', style: { display: 'grid', gap: '16px', alignContent: 'start' } }, sheet('', '预测成绩单', null, score),
      sheet('', '怎么看这份名单', null, h('p', { class: 'lead' }, '它回答"明天哪里会热"，不回答"该不该买"。样本外选 5 个行业的命中率是 32.6%，但次日开盘追进去，1 天平均跑输其他板块 0.14%，情绪高时跑输 0.26%。'))));
}
