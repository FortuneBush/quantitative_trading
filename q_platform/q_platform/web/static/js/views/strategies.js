import { h, get, sheet, empty, stats, table, pct, num, move, dir, chart, base, axisX, axisY, css, lineColors } from '../lib.js';
import { curves, TIME_GRID, years } from '../parts.js';
import { masthead } from '../scene.js';
const EW = 'vs 股池等权', seg = (s, k) => s.summary[k] || {};

export default async function (root, ctx) {
  const list = await get('/api/strategies');
  if (!list.length) return root.append(await masthead('策略', '', { sky: 'violet' }), h('div', { class: 'wrap' }, empty('还没有回测结果。在服务器上运行 python -m q_platform.strategy run --all。')));
  const want = ctx.args[0] || 'reversal_small_w', start = list.some(s => s.strategy === want) ? want : list[0].strategy, detail = h('div', { class: 'wrap', style: { paddingTop: '64px' } });
  // 近山是选中策略的净值，远山依次是中证1000、沪深300、股池等权（都取对数）
  const land = s => { const log = k => s.series[k].map(x => x > 0 ? Math.log(x) : NaN).map((x, i, v) => Number.isFinite(x) ? x : v.slice(0, i).findLast(Number.isFinite) ?? 0), step = Math.max(1, Math.ceil(s.dates.length / 420)), thin = v => v.filter((_, i) => i % step === 0), at = thin(s.dates), nav = thin(s.series['策略']);
    return { main: { values: thin(log('策略')), label: i => `${at[i]}\n净值 ${num(nav[i], 2)}` }, far: ['中证1000', '沪深300', '股池等权'].map(k => thin(log(k))) }; };
  const load = name => get('/api/strategies/' + name), begin = await load(start), l = land(begin);
  const head = await masthead('策略', `${list.length} 个策略的回测，已扣佣金、税费和滑点。${list[0].dev_end.slice(0, 4)} 年底以前用于研发，之后是样本外`, { sky: 'violet', ...l }, '近山是选中策略的净值');
  let asked = start;
  const fill = async s => detail.replaceChildren(await view(s));
  const show = async name => { asked = name; const s = await load(name); if (asked !== name) return; history.replaceState(null, '', '#/strategies/' + name); const n = land(s); head.change(n.main, n.far); await fill(s); };
  root.append(head, h('div', { class: 'wrap', style: { paddingTop: '26px' } }, sheet('', '对比', '点一行看详情', table([
    { key: 'label', label: '策略', cell: s => [h('b', {}, s.label), h('div', { class: 'sub' }, `本金 ${num(s.capital)}`)] },
    { key: 'verdict', label: '样本外门槛', cell: s => h('span', { class: 'tag ' + (s.verdict === '通过' ? 'good' : '') }, s.verdict) },
    { key: 'annual', label: '年化收益', right: true, value: s => seg(s, '全区间').annual_return, cell: s => move(seg(s, '全区间').annual_return, 1) },
    { key: 'sharpe', label: '夏普', right: true, value: s => seg(s, '全区间').sharpe, cell: s => num(seg(s, '全区间').sharpe, 2) },
    { key: 'dd', label: '最大回撤', right: true, value: s => seg(s, '全区间').max_drawdown, cell: s => pct(seg(s, '全区间').max_drawdown, 0) },
    { key: 'excess', label: '样本外年超额', right: true, value: s => seg(s, '留出段')[EW]?.excess_annual, cell: s => move(seg(s, '留出段')[EW]?.excess_annual, 1) },
    { key: 'ir', label: '信息比率', right: true, value: s => seg(s, '留出段')[EW]?.info_ratio, cell: s => num(seg(s, '留出段')[EW]?.info_ratio, 2) },
    { key: 't', label: 't 值', right: true, value: s => seg(s, '留出段')[EW]?.t_stat, cell: s => num(seg(s, '留出段')[EW]?.t_stat, 2) },
    { key: 'turn', label: '年换手', right: true, value: s => seg(s, '全区间').turnover, cell: s => num(seg(s, '全区间').turnover, 1) + ' 倍' },
    { key: 'cost', label: '年成本', right: true, value: s => seg(s, '全区间').cost_drag, cell: s => pct(seg(s, '全区间').cost_drag, 1, false) }], list, { sort: ['ir', 'desc'], selected: start, pick: { key: s => s.strategy, go: s => show(s.strategy) } }))), detail);
  await fill(begin);
}
async function view(s) {
  const all = seg(s, '全区间'), out = seg(s, '留出段');
  const row = (label, f) => h('tr', {}, h('td', {}, label), ['全区间', '研发段', '留出段'].map(k => h('td', { class: 'r' }, f(seg(s, k)))));
  return h('div', { class: 'grid' },
    sheet('c8', s.label, `${s.start} 至 ${s.end}，对数坐标，1 = 期初，指数含分红`, curves(s.dates, s.series, lineColors, { height: 420, log: true, area: [s.dates.find(d => d > s.dev_end), '样本外'] }), h('h3', {}, '回撤'), drawdown(s)),
    sheet('c4', '绩效', null, h('p', { class: 'lead', style: { marginBottom: '16px' } }, s.description), h('table', {}, h('thead', {}, h('tr', {}, h('th', {}), ['全区间', '研发段', '样本外'].map(x => h('th', { class: 'r' }, x)))), h('tbody', {},
      row('年化收益', x => move(x.annual_return, 1)), row('年化波动', x => pct(x.annual_vol, 1, false)), row('夏普', x => num(x.sharpe, 2)), row('最大回撤', x => pct(x.max_drawdown, 0)), row('对股池等权超额', x => move(x[EW]?.excess_annual, 1)), row('信息比率', x => num(x[EW]?.info_ratio, 2)), row('超额 t 值', x => num(x[EW]?.t_stat, 2)),
      row('对沪深300超额', x => move(x['vs 沪深300']?.excess_annual, 1)), row('年换手', x => num(x.turnover, 1) + ' 倍'), row('年成本', x => pct(x.cost_drag, 1, false)), row('平均仓位', x => pct(x.avg_exposure, 0, false)))),
      s.reasons.length ? h('p', { class: 'notice' }, '未过门槛：' + s.reasons.join('；')) : null,
      s.gate ? h('p', { class: 'sub' }, `t 值要达到 ${num(s.gate.critical_t, 2)} 才算显著，已按试过 ${s.gate.trials} 个方案修正。成本：${s.cost}`) : null),
    sheet('c8', '逐年收益', null, yearly(s)), sheet('c4', '规则与提示', null, h('ul', { class: 'rules' }, s.rules.split('；').map(r => h('li', {}, r))), s.notes.length ? h('details', { style: { marginTop: '12px' } }, h('summary', {}, '回测提示'), h('ul', { class: 'rules' }, s.notes.map(n => h('li', {}, n)))) : null),
    s.risk ? guard(s.risk) : null);
}
// 回撤控制：三种仓位规则只在研发段和满仓比。要比"回撤相同的固定仓位"收益更高才算有用
function guard(g) {
  const name = (label, tag) => h('span', { style: { whiteSpace: 'nowrap' } }, h('b', {}, label), tag ? h('span', { class: 'code' }, tag) : null);
  const rows = [{ label: '满仓', ...g.base.stats }, ...g.variants.map(v => ({ label: v.label, tag: v.decides ? '' : '参考', ...v.stats, ...v.compare, verdict: v.decides ? (v.passed ? '达标' : '不达标') : '—', rule: v.rule })),
    ...(g.static || []).map(x => ({ label: `固定 ${pct(x.share, 0, false)} 仓位`, tag: '参考线', annual_return: x.annual_return, max_drawdown: x.max_drawdown, avg_exposure: x.share * g.base.stats.avg_exposure }))];
  const dash = (v, f) => v == null ? '—' : f(v);
  return sheet('', '回撤控制', `按规则决定每周持多少只，其余不变；只用 ${g.period[0].slice(0, 4)} 至 ${g.period[1].slice(0, 4)} 年，本金 ${num(g.capital)}`,
    h('p', { class: 'lead' }, `${g.decision}。达标要两条：最大回撤至少比满仓浅 ${pct(g.rules.min_drawdown_cut, 0, false)}；并且比回撤相同的固定仓位收益更高（信息比率不低于 ${num(g.rules.min_info_ratio, 1)}）。`),
    table([{ key: 'label', label: '方案', cell: x => h('span', { title: x.rule || '' }, name(x.label, x.tag)) }, { key: 'ret', label: '年化', right: true, cell: x => move(x.annual_return, 1) },
      { key: 'dd', label: '最大回撤', right: true, cell: x => pct(x.max_drawdown, 1) }, { key: 'pos', label: '平均仓位', right: true, cell: x => pct(x.avg_exposure, 0, false) },
      { key: 'share', label: '回撤相同的固定仓位', right: true, cell: x => dash(x.static_share, v => pct(v, 0, false)) }, { key: 'static', label: '它的年化', right: true, cell: x => dash(x.static_annual, v => move(v, 1)) },
      { key: 'diff', label: '相比每年', right: true, cell: x => dash(x.diff_annual, v => move(v, 1)) }, { key: 'ir', label: '信息比率', right: true, cell: x => dash(x.info_ratio, v => num(v, 2)) },
      { key: 'verdict', label: '结论', cell: x => x.verdict || '—' }], rows),
    h('ul', { class: 'rules', style: { marginTop: '14px' } }, g.variants.filter(v => v.decides).map(v => h('li', {}, `${v.label}：${v.rule}。${v.reasons.join('；') || '两条都满足'}`)),
      g.base.deepest ? h('li', {}, `满仓版最深的一次回撤从 ${g.base.deepest.peak} 到 ${g.base.deepest.trough}。固定仓位参考线是满仓版日收益乘以比例算出来的，没有另跑回测。`) : null));
}
const drawdown = s => chart(140, () => ({ ...base({ grid: TIME_GRID(8, 8) }), tooltip: { ...base().tooltip, valueFormatter: v => pct(v, 1) }, xAxis: { ...years(s.dates), axisLabel: { show: false } }, yAxis: axisY({ axis: { max: 0, splitNumber: 2 }, label: { formatter: v => pct(v, 0) } }),
  series: [{ name: '回撤', type: 'line', data: s.drawdown, showSymbol: false, color: css('cold'), lineStyle: { width: 1.2 }, areaStyle: { color: css('cold'), opacity: .25 } }] }));
const yearly = s => chart(330, () => ({ ...base({ grid: { top: 46 } }), legend: { top: 0, left: 0, icon: 'circle', itemWidth: 10, itemHeight: 10, itemGap: 22, textStyle: { color: css('ink-2'), fontSize: 14.5 } },
  tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => { const y = s.yearly[p[0].dataIndex]; return `${y.year} 年<br>` + Object.keys(y).filter(k => k !== 'year').map(k => `${k} <b>${pct(y[k], 1)}</b>`).join('<br>'); } },
  xAxis: { ...axisX(s.yearly.map(y => y.year)), boundaryGap: true }, yAxis: axisY({ axis: { scale: false }, label: { formatter: v => pct(v, 0) } }),
  series: ['策略', '股池等权', '沪深300'].map(k => ({ name: k, type: 'bar', barGap: '12%', barCategoryGap: '30%', color: lineColors()[k], itemStyle: { borderRadius: 4 }, data: s.yearly.map(y => y[k]) })) }));
