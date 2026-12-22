import { h, get, sheet, empty, pct, num, stats, segmented, table, chart, base, axisX, axisY, css, clock, move, md, stage } from '../lib.js';
import { distribution, themeList, moodBand, indexRow, headline, when } from '../parts.js';
import { masthead, yearMood, smooth } from '../scene.js';

export default async function (root, ctx) {
  const mood = await yearMood(), v0 = ctx.live(), limits = mood?.mood.limit_up;
  const top = h('div', { class: 'wrap' }), board = h('div', { class: 'grid' });
  root.append(await masthead('行情与热点', v0?.pulse ? `${when(v0)}，${headline(v0.pulse)}` : '实时盘面、题材热度和下一个交易日的关注名单', { sky: 'dawn', main: mood ? { values: smooth(limits, 2), label: i => `${mood.dates[i]}\n涨停 ${limits[i]} 家，跌停 ${mood.mood.limit_down[i]} 家` } : null }, '近山是过去一年每天的涨停家数'), top,
    h('div', { class: 'wrap', style: { paddingTop: '64px' } }, board, mood ? sheet('', '市场情绪', `过去一年，${mood.day} 收盘 ${Math.round(mood.mood.temperature.at(-1))} 度，${stage(mood.mood.temperature.at(-1))}`, moodBand(mood)) : null));
  if (mood) root.append(h('div', { class: 'band' }, h('div', { class: 'wrap', style: { paddingBottom: 0 } }, forecast(mood))));
  let trace = null;
  await ctx.onLive(async v => {
    trace = await get('/api/pulse');
    const p = v.pulse;
    top.replaceChildren(h('div', { style: { paddingTop: '26px' } }, indexRow(v)), p ? stats([['上涨占比', pct(p.up_ratio, 0, false)], ['涨跌中位数', pct(p.median), null, p.median > 0 ? 'up' : 'down'], ['涨停', p.limit_up, '炸板 ' + p.broken], ['跌停', p.limit_down], ['成交额', (p.amount / 1e12).toFixed(2), '万亿'], ]) : '');
    board.replaceChildren(
      p ? sheet('c6', '涨跌分布', `${num(p.up_count + p.down_count + p.flat_count)} 只股票`, distribution(v, 290)) : sheet('c6', '涨跌分布', null, empty('全市场报价还没有凑齐。')),
      sheet('c6', '盘中走势', '上涨占比', trace.length > 1 ? intraday(trace) : empty('积累几次统计后开始画线。')),
      sheet('c8', '实时题材', '成分平均涨幅，走势同步的已合并', v.hot.length ? themeList(v.hot, 10) : empty('交易时段才有实时题材。')),
      sheet('c4', '消息升温', '近 3 小时提及次数', v.heating.length ? h('table', {}, h('tbody', {}, v.heating.slice(0, 12).map(x => h('tr', {}, h('td', {}, x.name), h('td', { class: 'r' }, x.count + ' 条'), h('td', { class: 'r dim' }, x.ratio == null ? '积累中' : x.ratio.toFixed(1) + ' 倍'))))) : empty('最近 3 小时没有题材被反复提到。')));
  });
}
const intraday = rows => chart(290, () => ({ ...base({ grid: { top: 20 } }),
  xAxis: axisX(rows.map(r => clock(r.taken_at))), yAxis: [axisY({ axis: { min: 0, max: 1, scale: false }, label: { formatter: v => v * 100 + '%' } })],
  tooltip: { ...base().tooltip, formatter: p => { const r = rows[p[0].dataIndex]; return `${clock(r.taken_at)}<br>上涨占比 <b>${pct(r.up_ratio, 0, false)}</b><br>涨停 ${r.limit_up}，跌停 ${r.limit_down}，炸板 ${r.broken}`; } },
  series: [{ name: '上涨占比', type: 'line', data: rows.map(r => r.up_ratio), showSymbol: rows.length < 12, symbolSize: 6, color: css('moon'), lineStyle: { width: 2.8 }, areaStyle: { color: css('moon-wash') } }] }));
function forecast(m) {
  const kinds = [['theme', '题材'], ['industry', '申万行业']].filter(([k]) => m.forecast[k]?.length), body = h('div');
  const show = k => body.replaceChildren(table([
    { key: 'name', label: k === 'theme' ? '题材' : '行业', cell: r => [h('b', {}, r.name), r.same?.length ? h('div', { class: 'sub' }, '同一主线：' + r.same.join('、')) : null] },
    { key: 'p', label: '走强概率', right: true, cell: r => [h('span', { class: 'bar', style: { width: r.p * 130 + 'px', marginRight: '10px' } }), pct(r.p, 0, false)] },
    { key: 'ret1', label: '当日', right: true, cell: r => move(r.ret1) }, { key: 'ret5', label: '5 日', right: true, cell: r => move(r.ret5) },
    { key: 'limits', label: '涨停', right: true, cell: r => `${r.limits}/${r.count}` },
    { key: 'leaders', label: '领头股', fixed: true, cell: r => r.leaders.map(l => l[1] + (l[2] > 1 ? `（${l[2]} 连板）` : '')).join('、') }], m.forecast[k], { sort: ['p', 'desc'] }));
  if (kinds.length) show(kinds[0][0]);
  const score = m.scoreboard.length ? table([{ key: 'kind', label: '类型', cell: r => r.kind === 'theme' ? '题材' : '行业' }, { key: 'timely', label: '性质', cell: r => r.timely ? '事前' : '补录' }, { key: 'days', label: '天数', right: true }, { key: 'hit', label: '命中率', right: true, cell: r => pct(r.hit, 0, false) },
    { key: 'expected', label: '模型预期', right: true, cell: r => pct(r.expected, 0, false) }, { key: 'excess', label: '开盘追入超额', right: true, cell: r => move(r.excess) }], m.scoreboard)
    : empty('还没有到期的预测。目标日收盘并更新数据后，这里会自动记分。');
  return h('div', { class: 'grid' },
    sheet('c8', `${md(m.for)} 关注名单`, ['随机水平是 20%', h('span', { class: 'right' }, segmented(kinds, kinds[0]?.[0], show))], body),
    h('div', { class: 'c4 stack' }, sheet('', '预测成绩单', null, score),
      sheet('', '怎么看这份名单', null, h('p', { class: 'lead' }, '它回答"明天哪里会热"，不回答"该不该买"。样本外选 5 个行业的命中率是 32.6%，但次日开盘追进去，1 天平均跑输其他板块 0.14%，情绪高时跑输 0.26%。'))));
}
