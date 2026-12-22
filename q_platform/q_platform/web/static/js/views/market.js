import { h, get, sheet, empty, pct, num, stats, segmented, table, chart, base, axisX, axisY, css, clock, move, md, stage } from '../lib.js';
import { distribution, themeList, moodBand, indexRow, headline, when } from '../parts.js';
import { masthead, yearMood, smooth } from '../scene.js';

export default async function (root, ctx) {
  const mood = await yearMood(), v0 = ctx.live(), limits = mood?.mood.limit_up;
  const top = h('div', { class: 'wrap' }), board = h('div', { class: 'grid' });
  root.append(await masthead('行情与热点', v0?.pulse ? `${when(v0)}，${headline(v0.pulse)}` : '实时盘面、题材热度和下一个交易日的关注名单', { sky: 'dawn', main: mood ? { values: smooth(limits, 2), label: i => `${mood.dates[i]}\n涨停 ${limits[i]} 家，跌停 ${mood.mood.limit_down[i]} 家` } : null }, '近山是过去一年每天的涨停家数'), top,
    h('div', { class: 'wrap', style: { paddingTop: '64px' } }, board, mood ? sheet('', '市场情绪', `过去一年，${mood.day} 收盘 ${Math.round(mood.mood.temperature.at(-1))} 度，${stage(mood.mood.temperature.at(-1))}`, moodBand(mood)) : null));
  if (mood) root.append(h('div', { class: 'band' }, h('div', { class: 'wrap', style: { paddingBottom: 0 } }, forecast(mood))));
  let days = 1;
  const trace = h('div'), draw = async () => {
    const want = days, rows = await get('/api/pulse?days=' + want);
    if (want === days) trace.replaceChildren(rows.length > 1 ? intraday(rows, want) : empty('积累几次统计后开始画线。'));
  };
  const range = segmented([[1, '当日'], [5, '近 5 日']], days, k => { days = k; draw().catch(e => trace.replaceChildren(empty(e.message))); });
  await ctx.onLive(async v => {
    const p = v.pulse;
    await draw();
    top.replaceChildren(h('div', { style: { paddingTop: '26px' } }, indexRow(v)), p ? stats([['上涨占比', pct(p.up_ratio, 0, false)], ['涨跌中位数', pct(p.median), null, p.median > 0 ? 'up' : 'down'], ['涨停', p.limit_up, '炸板 ' + p.broken], ['跌停', p.limit_down], ['成交额', (p.amount / 1e12).toFixed(2), '万亿'], ]) : '');
    board.replaceChildren(
      sheet('c12', '盘中走势', ['上涨占比', h('span', { class: 'right' }, range)], trace),
      p ? sheet('c7', '涨跌分布', `${num(p.up_count + p.down_count + p.flat_count)} 只股票`, distribution(v, 290)) : sheet('c7', '涨跌分布', null, empty('全市场报价还没有凑齐。')),
      sheet('c5', '消息升温', '近 3 小时提及次数', v.heating.length ? h('table', {}, h('tbody', {}, v.heating.slice(0, 7).map(x => h('tr', {}, h('td', {}, x.name), h('td', { class: 'r' }, x.count + ' 条'), h('td', { class: 'r dim' }, x.ratio == null ? '积累中' : x.ratio.toFixed(1) + ' 倍'))))) : empty('最近 3 小时没有题材被反复提到。')),
      sheet('c12', '实时题材', '成分平均涨幅，走势同步的已合并', v.hot.length ? themeList(v.hot, 10) : empty('交易时段才有实时题材。')));
  });
}
// 横轴是完整的交易时段（每天 240 分钟，午休不占位置），没到的时间留白；中间缺了 15 分钟以上就断开，不连线
const DAY = 240, TIMES = ['9:30', '10:00', '10:30', '11:00', '11:30/13:00', '13:30', '14:00', '14:30', '15:00'];
function intraday(rows, days) {
  const dates = [...new Set(rows.map(r => r.taken_at.slice(0, 10)))], many = days > 1, end = DAY * (many ? dates.length : 1), points = [];
  let last = null;
  rows.forEach((r, i) => {
    const day = dates.indexOf(r.taken_at.slice(0, 10)), x = day * DAY + r.minute;
    if (last && (last.day !== day || x - last.x >= 15)) points.push([x, null, i]);
    points.push([x, r.up_ratio, i]); last = { day, x };
  });
  const line = { symbol: 'none', silent: true, label: { show: false }, lineStyle: { color: css('rule'), type: 'solid', width: 1 } };
  return chart(340, () => { const small = innerWidth < 700; return { ...base({ grid: { top: 20 } }),
    xAxis: { type: 'value', min: 0, max: end, interval: many ? DAY / 2 : small ? 60 : 30, splitLine: { show: false }, axisTick: { show: false }, axisLine: { lineStyle: { color: css('rule') } },
      axisLabel: { color: css('ink-3'), fontSize: 13, hideOverlap: true, formatter: x => many ? (x / DAY % 1 ? md(dates[Math.floor(x / DAY)]) : '') : TIMES[x / 30] } },
    yAxis: [axisY({ axis: { min: 0, max: 1, scale: false, axisLine: { show: false }, axisTick: { show: false } }, label: { formatter: v => Math.round(v * 100) + '%' } })],
    tooltip: { ...base().tooltip, formatter: p => { const r = rows[p[0].data[2]]; return `${many ? md(r.taken_at) + ' ' : ''}${clock(r.taken_at)}<br>上涨占比 <b>${pct(r.up_ratio, 0, false)}</b>，中位数 ${pct(r.median)}<br>涨停 ${r.limit_up}，跌停 ${r.limit_down}，炸板 ${r.broken}`
      + (r.amount ? `<br>成交额 ${(r.amount / 1e12).toFixed(2)} 万亿` : '') + (r.filled ? '<br>由 5 分钟线补算' : ''); } },
    series: [{ name: '上涨占比', type: 'line', data: points, showSymbol: rows.length < 12, symbolSize: 6, color: css('moon'), lineStyle: { width: many ? 2.2 : 2.8 }, areaStyle: { color: css('moon-wash') },
      markLine: many ? { ...line, data: dates.slice(1).map((_, i) => ({ xAxis: (i + 1) * DAY })) } : undefined }] }; });
}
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
