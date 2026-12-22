import { h, get, sheet, empty, stats, table, pct, num, move, dir, chart, base, axisX, axisY, css, lineColors } from '../lib.js';
import { curves, TIME_GRID, years } from '../parts.js';
const EW = 'vs 股池等权', seg = (s, k) => s.summary[k] || {};

export default async function (root, ctx) {
  const list = await get('/api/strategies');
  root.append(h('div', { class: 'pagehead' }, h('h1', {}, '策略'), h('p', {}, list.length ? `${list.length} 个策略的回测，已扣佣金、印花税和过户费；${list[0].dev_end.slice(0, 4)} 年底以前用于研发，之后是样本外` : '')));
  if (!list.length) return root.append(empty('还没有回测结果。在服务器上运行 python -m q_platform.strategy run --all。'));
  const detail = h('div', { style: { marginTop: '16px' } }), start = ctx.args[0] || 'reversal_small_w';
  const show = async name => { history.replaceState(null, '', '#/strategies/' + name); detail.replaceChildren(await view(await get('/api/strategies/' + name))); };
  root.append(h('div', { class: 'grid' }, sheet('c12', '对比', '点一行看详情', table([
    { key: 'label', label: '策略', cell: s => [h('b', { style: { fontWeight: 600 } }, s.label), h('div', { class: 'sub' }, `本金 ${num(s.capital)}`)] },
    { key: 'verdict', label: '样本外门槛', cell: s => h('span', { class: 'tag ' + (s.verdict === '通过' ? 'good' : '') }, s.verdict) },
    { key: 'annual', label: '年化收益', right: true, value: s => seg(s, '全区间').annual_return, cell: s => move(seg(s, '全区间').annual_return, 1) },
    { key: 'sharpe', label: '夏普', right: true, value: s => seg(s, '全区间').sharpe, cell: s => num(seg(s, '全区间').sharpe, 2) },
    { key: 'dd', label: '最大回撤', right: true, value: s => seg(s, '全区间').max_drawdown, cell: s => pct(seg(s, '全区间').max_drawdown, 0) },
    { key: 'excess', label: '样本外年超额', right: true, value: s => seg(s, '留出段')[EW]?.excess_annual, cell: s => move(seg(s, '留出段')[EW]?.excess_annual, 1) },
    { key: 'ir', label: '信息比率', right: true, value: s => seg(s, '留出段')[EW]?.info_ratio, cell: s => num(seg(s, '留出段')[EW]?.info_ratio, 2) },
    { key: 'turn', label: '年换手', right: true, value: s => seg(s, '全区间').turnover, cell: s => num(seg(s, '全区间').turnover, 1) + ' 倍' },
    { key: 'cost', label: '年成本', right: true, value: s => seg(s, '全区间').cost_drag, cell: s => pct(seg(s, '全区间').cost_drag, 1, false) }], list, { sort: ['ir', 'desc'], selected: start, pick: { key: s => s.strategy, go: s => show(s.strategy) } }))), detail);
  await show(list.some(s => s.strategy === start) ? start : list[0].strategy);
}
async function view(s) {
  const all = seg(s, '全区间'), out = seg(s, '留出段');
  const row = (label, f) => h('tr', {}, h('td', {}, label), ['全区间', '研发段', '留出段'].map(k => h('td', { class: 'r' }, f(seg(s, k)))));
  return h('div', {}, h('div', { class: 'grid' },
    sheet('c8', s.label, `${s.start} 至 ${s.end}，对数坐标，1 = 期初`, curves(s.dates, s.series, lineColors, { height: 340, log: true, area: [s.dates.find(d => d > s.dev_end), '样本外'] }), h('h2', { style: { margin: '14px 0 0', fontSize: '13px' } }, '回撤'), drawdown(s)),
    sheet('c4', '绩效', null, h('p', { class: 'lead', style: { marginBottom: '10px' } }, s.description), h('table', {}, h('thead', {}, h('tr', {}, h('th', {}), ['全区间', '研发段', '样本外'].map(x => h('th', { class: 'r' }, x)))), h('tbody', {},
      row('年化收益', x => move(x.annual_return, 1)), row('年化波动', x => pct(x.annual_vol, 1, false)), row('夏普', x => num(x.sharpe, 2)), row('最大回撤', x => pct(x.max_drawdown, 0)), row('对股池等权超额', x => move(x[EW]?.excess_annual, 1)), row('信息比率', x => num(x[EW]?.info_ratio, 2)),
      row('对沪深300超额', x => move(x['vs 沪深300']?.excess_annual, 1)), row('年换手', x => num(x.turnover, 1) + ' 倍'), row('年成本', x => pct(x.cost_drag, 1, false)), row('平均仓位', x => pct(x.avg_exposure, 0, false)))),
      s.reasons.length ? h('p', { class: 'notice', style: { margin: '14px 0 0' } }, '未过门槛：' + s.reasons.join('；')) : null)),
    h('div', { class: 'grid' }, sheet('c8', '逐年收益', null, yearly(s)), sheet('c4', '规则与提示', null, h('ul', { class: 'soft', style: { paddingLeft: '18px', margin: 0 } }, s.rules.split('；').map(r => h('li', {}, r))), s.notes.length ? h('details', { style: { marginTop: '12px' } }, h('summary', {}, '回测提示'), h('ul', { class: 'sub', style: { paddingLeft: '18px' } }, s.notes.map(n => h('li', {}, n)))) : null)));
}
const drawdown = s => chart(120, () => ({ ...base({ grid: TIME_GRID(8, 8) }), tooltip: { ...base().tooltip, valueFormatter: v => pct(v, 1) }, xAxis: { ...years(s.dates), axisLabel: { show: false } }, yAxis: axisY({ axis: { max: 0, splitNumber: 2 }, label: { formatter: v => pct(v, 0) } }),
  series: [{ name: '回撤', type: 'line', data: s.drawdown, showSymbol: false, color: css('ink-3'), lineStyle: { width: 1 }, areaStyle: { color: css('ink-3'), opacity: .22 } }] }));
const yearly = s => chart(260, () => ({ ...base({ grid: { top: 34 } }), legend: { top: 0, left: 0, icon: 'roundRect', itemWidth: 12, itemHeight: 8, textStyle: { color: css('ink-2') } },
  tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => { const y = s.yearly[p[0].dataIndex]; return `${y.year} 年<br>` + Object.keys(y).filter(k => k !== 'year').map(k => `${k} <b>${pct(y[k], 1)}</b>`).join('<br>'); } },
  xAxis: { ...axisX(s.yearly.map(y => y.year)), boundaryGap: true }, yAxis: axisY({ axis: { scale: false }, label: { formatter: v => pct(v, 0) } }),
  series: ['策略', '股池等权', '沪深300'].map(k => ({ name: k, type: 'bar', barGap: '12%', barCategoryGap: '30%', color: lineColors()[k], itemStyle: { borderRadius: 2 }, data: s.yearly.map(y => y[k]) })) }));
