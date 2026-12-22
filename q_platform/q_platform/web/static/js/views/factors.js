import { h, get, sheet, empty, table, pct, num, move, chart, base, axisX, axisY, css, mix } from '../lib.js';

export default async function (root) {
  const f = await get('/api/factors');
  root.append(h('div', { class: 'pagehead' }, h('h1', {}, '因子'), h('p', {}, f ? `${f.start} 至 ${f.end}，每周调仓 ${f.periods} 期，平均 ${num(f.pool_size)} 只股票，未扣成本` : '')));
  if (!f) return root.append(empty('还没有因子评估结果。在服务器上运行 python -m q_platform.factors eval --out data/factors/latest.md。'));
  const detail = h('div', { class: 'c5', style: { display: 'grid', gap: '16px', alignContent: 'start' } }), list = [...f.factors].sort((a, b) => Math.abs(b.ic_mean) - Math.abs(a.ic_mean));
  const show = x => detail.replaceChildren(sheet('', x.label, x.family, h('p', { class: 'lead' }, (x.note ? x.note + '。' : '') + (x.ic_mean < 0 ? '数值越小，后一周收益越高（反转方向）。' : '数值越大，后一周收益越高。')), groups(x)),
    sheet('', '逐年 IC', '越远离 0 越有效，方向一致才稳定', years(x)));
  root.append(h('div', { class: 'grid' }, sheet('c7', '有效性排名', 'IC：因子值与后一周收益的秩相关，点一行看详情', table([
    { key: 'label', label: '因子', cell: x => [h('b', { style: { fontWeight: 600 } }, x.label), h('span', { class: 'code' }, x.name)] },
    { key: 'ic', label: 'IC 均值', right: true, value: x => Math.abs(x.ic_mean), cell: x => icBar(x.ic_mean) }, { key: 't', label: 't 值', right: true, value: x => Math.abs(x.ic_t), cell: x => num(x.ic_t, 1) },
    { key: 'long', label: '多头年超额', right: true, value: x => x.long_excess_ann, cell: x => move(x.long_excess_ann, 1) }, { key: 'turn', label: '周换手', right: true, value: x => x.long_turnover, cell: x => pct(x.long_turnover, 0, false) }],
    list, { sort: ['ic', 'desc'], selected: list[0].name, pick: { key: x => x.name, go: show } })), detail),
    h('div', { class: 'grid' }, sheet('c12', '逐年稳定性', '每格是该年平均 IC；颜色越深越强，两种颜色代表两个方向', heat(list))));
  show(list[0]);
}
const icBar = v => h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: '10px' } }, h('span', { style: { display: 'inline-block', width: '90px', height: '7px', position: 'relative', background: 'linear-gradient(var(--rule),var(--rule)) center/1px 100% no-repeat' } }, h('i', { style: { position: 'absolute', top: 0, height: '7px', borderRadius: '3px', width: Math.min(45, Math.abs(v) * 560) + 'px', [v < 0 ? 'right' : 'left']: '45px', background: v < 0 ? 'var(--indigo)' : 'var(--hot)' } })), num(v, 3));
const groups = x => chart(190, () => ({ ...base({ grid: { top: 24 } }), tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => `${p[0].name}<br>后一周平均 <b>${pct(p[0].value)}</b>` },
  xAxis: { ...axisX(['最小 20%', '2', '3', '4', '最大 20%'], { label: { interval: 0 } }), boundaryGap: true }, yAxis: axisY({ axis: { scale: false, splitNumber: 3 }, label: { formatter: v => pct(v, 1) } }),
  series: [{ type: 'bar', barWidth: '52%', data: x.group_returns.map(v => ({ value: v, itemStyle: { color: css('indigo'), borderRadius: v >= 0 ? [3, 3, 0, 0] : [0, 0, 3, 3] } })), label: { show: true, position: 'top', color: css('ink-2'), formatter: p => pct(p.value) } }] }));
const years = x => chart(170, () => ({ ...base({ grid: { top: 12 } }), tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, valueFormatter: v => num(v, 3) }, xAxis: { ...axisX(Object.keys(x.yearly)), boundaryGap: true }, yAxis: axisY({ axis: { scale: false, splitNumber: 3 }, label: { formatter: v => v.toFixed(2) } }),
  series: [{ name: 'IC', type: 'bar', barWidth: '56%', data: Object.values(x.yearly).map(v => ({ value: v, itemStyle: { color: v < 0 ? css('indigo') : css('hot'), borderRadius: 2 } })) }] }));
function heat(list) {
  const ys = Object.keys(list[0].yearly);
  return chart(list.length * 25 + 40, () => ({ ...base({ grid: { top: 26, bottom: 0 } }), tooltip: { ...base().tooltip, trigger: 'item', formatter: p => `${list[p.value[1]].label}，${ys[p.value[0]]} 年<br>IC <b>${num(p.value[2], 3)}</b>` },
    xAxis: { type: 'category', position: 'top', data: ys, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: css('ink-3') } }, yAxis: { type: 'category', inverse: true, data: list.map(x => x.label), axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: css('ink-2'), fontSize: 12.5 } },
    visualMap: { show: false, min: -.12, max: .12, inRange: { color: [css('indigo'), css('sheet'), css('hot')] } }, series: [{ type: 'heatmap', data: list.flatMap((x, i) => ys.map((y, j) => ({ value: [j, i, x.yearly[y]], label: { color: css(Math.abs(x.yearly[y]) > .055 ? 'sheet' : 'ink-2') } }))), itemStyle: { borderColor: css('sheet'), borderWidth: 2, borderRadius: 4 }, label: { show: true, fontSize: 11, color: css('ink-2'), formatter: p => num(p.value[2], 2) } }] }));
}
