import { h, get, sheet, empty, table, pct, num, move, chart, base, axisX, axisY, css } from '../lib.js';
import { masthead } from '../scene.js';

export default async function (root) {
  const f = await get('/api/factors');
  const order = f?.factors || [];
  root.append(await masthead('因子', f ? `${f.start} 至 ${f.end}，每周调仓 ${f.periods} 期，平均 ${num(f.pool_size)} 只股票，未扣成本` : '', { sky: 'ice', main: f ? { values: order.map(x => Math.abs(x.ic_mean)), peaked: true, label: i => `${order[i].label}\nIC 均值 ${num(order[i].ic_mean, 3)}` } : null }, f ? '每座山峰是一个因子，越高越有效' : null));
  if (!f) return root.append(h('div', { class: 'wrap' }, empty('还没有因子评估结果。在服务器上运行 python -m q_platform.factors eval --out data/factors/latest.md。')));
  const detail = h('div', { class: 'c5 stack' }), list = [...f.factors].sort((a, b) => Math.abs(b.ic_mean) - Math.abs(a.ic_mean));
  const show = x => detail.replaceChildren(sheet('', x.label, x.family, h('p', { class: 'lead' }, (x.note ? x.note + '。' : '') + (x.ic_mean < 0 ? '数值越小，后一周收益越高（反转方向）。' : '数值越大，后一周收益越高。')), groups(x)),
    sheet('', '逐年 IC', '越远离 0 越有效，方向一致才稳定', years(x)));
  root.append(h('div', { class: 'wrap', style: { paddingTop: '34px' } }, h('div', { class: 'grid' }, sheet('c7', '有效性排名', 'IC：因子值与后一周收益的秩相关，点一行看详情', table([
    { key: 'label', label: '因子', cell: x => [h('b', {}, x.label), h('span', { class: 'code' }, x.name)] },
    { key: 'ic', label: 'IC 均值', right: true, value: x => Math.abs(x.ic_mean), cell: x => icBar(x.ic_mean) }, { key: 't', label: 't 值', right: true, value: x => Math.abs(x.ic_t), cell: x => num(x.ic_t, 1) },
    { key: 'long', label: '多头年超额', right: true, value: x => x.long_excess_ann, cell: x => move(x.long_excess_ann, 1) }, { key: 'turn', label: '周换手', right: true, value: x => x.long_turnover, cell: x => pct(x.long_turnover, 0, false) }],
    list, { sort: ['ic', 'desc'], selected: list[0].name, pick: { key: x => x.name, go: show } })), detail),
    sheet('', '逐年稳定性', '每格是该年平均 IC；颜色越亮越强，两种颜色代表两个方向', h('div', { class: 'scroll' }, h('div', { style: { minWidth: '820px' } }, heat(list)))),
    f.selection ? fundamentals(f.selection) : null, f.exclusion ? screening(f.exclusion) : null));
  show(list[0]);
}
// 质量、估值、分红因子：只用 2015-2022 年筛选，和上面的周频全区间结果口径不同，单独列
function fundamentals(s) {
  const rows = Object.entries(s.factors).map(([name, x]) => ({ name, ...x, kept: s.chosen.includes(name) }));
  return sheet('', '质量、估值与分红', `只用 ${s.years[0]} 至 ${s.years[1]} 年，每月调仓，市值中性；t 值要到 ${num(s.critical_t, 2)} 才算显著`,
    h('p', { class: 'lead' }, `${rows.filter(x => x.kept).length} 个因子入选。${s.decision ? s.decision + '。' : ''}`),
    table([{ key: 'label', label: '因子', cell: x => [h('b', {}, x.label), h('span', { class: 'code' }, x.name)] }, { key: 'ic', label: 'IC 均值', right: true, value: x => x.ic_mean, cell: x => icBar(x.ic_mean) },
      { key: 't', label: 't 值', right: true, value: x => x.t, cell: x => num(x.t, 2) }, { key: 'years', label: '有效年份', right: true, value: x => x.positive_years, cell: x => `${x.positive_years} / ${Object.keys(x.yearly).length}` },
      { key: 'net', label: '最好一组净超额', right: true, value: x => x.net_excess_ann, cell: x => move(x.net_excess_ann, 1) }, { key: 'clean', label: '剔除更正公司后 IC', right: true, value: x => x.clean_ic, cell: x => num(x.clean_ic, 3) },
      { key: 'kept', label: '结论', cell: x => x.kept ? '入选' : '未入选' }], rows, { sort: ['t', 'desc'] }));
}
// 把入选因子当排除条件加到反转策略上：只在研发段比较"加"与"不加"，判定只看 decides 那一行
function screening(e) {
  const rows = [{ label: '不加排除', ...e.base.stats }, ...e.variants.map(v => ({ label: `排除最差 ${pct(v.fraction, 0, false)}`, role: v.decides ? '判定' : '参考', ...v.stats, diff: v.paired.diff_annual, diff_ir: v.paired.info_ratio, better: `${v.paired.better_years} / ${v.paired.years}` }))];
  const dash = (v, show) => v == null ? '—' : show(v);
  return sheet('', '当作排除条件', `在周频反转组合（10 万本金版）上先挡掉基本面最差的一批；只用 ${e.period[0].slice(0, 4)} 至 ${e.period[1].slice(0, 4)} 年`,
    h('p', { class: 'lead' }, `${e.decision}。${e.reasons.length ? e.reasons.join('；') + '。' : ''}`),
    table([{ key: 'label', label: '方案', cell: x => h('span', { style: { whiteSpace: 'nowrap' } }, h('b', {}, x.label), x.role ? h('span', { class: 'code' }, x.role) : null) }, { key: 'ret', label: '年化', right: true, cell: x => move(x.annual_return, 1) },
      { key: 'dd', label: '最大回撤', right: true, cell: x => pct(x.max_drawdown, 1, false) }, { key: 'ex', label: '相对股池超额', right: true, cell: x => move(x.excess_annual, 1) },
      { key: 'diff', label: '和不加相比每年', right: true, cell: x => dash(x.diff, v => move(v, 1)) }, { key: 'ir', label: '差的信息比率', right: true, cell: x => dash(x.diff_ir, v => num(v, 2)) },
      { key: 'better', label: '更好的年份', right: true, cell: x => x.better || '—' }], rows));
}
const icBar = v => h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: '10px' } }, h('span', { style: { display: 'inline-block', width: '90px', height: '7px', position: 'relative', background: 'linear-gradient(var(--rule),var(--rule)) center/1px 100% no-repeat' } }, h('i', { style: { position: 'absolute', top: 0, height: '7px', borderRadius: '3px', width: Math.min(45, Math.abs(v) * 560) + 'px', [v < 0 ? 'right' : 'left']: '45px', background: v < 0 ? 'var(--cold)' : 'var(--hot)' } })), num(v, 3));
const groups = x => chart(250, () => ({ ...base({ grid: { top: 30 } }), tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => `${p[0].name}<br>后一周平均 <b>${pct(p[0].value)}</b>` },
  xAxis: { ...axisX(['最小 20%', '2', '3', '4', '最大 20%'], { label: { interval: 0 } }), boundaryGap: true }, yAxis: axisY({ axis: { scale: false, splitNumber: 3 }, label: { formatter: v => pct(v, 1) } }),
  series: [{ type: 'bar', barWidth: '52%', data: x.group_returns.map(v => ({ value: v, itemStyle: { color: css('cold'), borderRadius: 8 } })), label: { show: true, position: 'top', color: css('ink-2'), fontSize: 14, formatter: p => pct(p.value) } }] }));
const years = x => chart(220, () => ({ ...base({ grid: { top: 12 } }), tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, valueFormatter: v => num(v, 3) }, xAxis: { ...axisX(Object.keys(x.yearly)), boundaryGap: true }, yAxis: axisY({ axis: { scale: false, splitNumber: 3 }, label: { formatter: v => v.toFixed(2) } }),
  series: [{ name: 'IC', type: 'bar', barWidth: '56%', data: Object.values(x.yearly).map(v => ({ value: v, itemStyle: { color: v < 0 ? css('cold') : css('hot'), borderRadius: 5 } })) }] }));
function heat(list) {
  const ys = Object.keys(list[0].yearly);
  return chart(list.length * 33 + 44, () => ({ ...base({ grid: { top: 26, bottom: 0 } }), tooltip: { ...base().tooltip, trigger: 'item', formatter: p => `${list[p.value[1]].label}，${ys[p.value[0]]} 年<br>IC <b>${num(p.value[2], 3)}</b>` },
    xAxis: { type: 'category', position: 'top', data: ys, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: css('ink-3'), fontSize: 14 } }, yAxis: { type: 'category', inverse: true, data: list.map(x => x.label), axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: css('ink-2'), fontSize: 14.5 } },
    visualMap: { show: false, min: -.12, max: .12, inRange: { color: [css('cold'), '#14243d', css('hot')] } }, series: [{ type: 'heatmap', data: list.flatMap((x, i) => ys.map((y, j) => ({ value: [j, i, x.yearly[y]], label: { color: Math.abs(x.yearly[y]) > .085 ? '#0b1524' : css('ink') } }))), itemStyle: { borderColor: css('ground'), borderWidth: 3, borderRadius: 7 }, label: { show: true, fontSize: 13, color: css('ink-2'), formatter: p => num(p.value[2], 2) } }] }));
}
