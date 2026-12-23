// 大盘：全市场按申万行业、板块、市值分层看。数据是实时采集算好的 /api/atlas（见 sentiment/atlas.py）。
import { h, get, sheet, empty, pct, num, stats, segmented, table, chart, base, css, mix, move, dir, md } from '../lib.js';
import { indexRow } from '../parts.js';
import { masthead } from '../scene.js';

const COLOR = { today: ['pct', '今日'], d5: ['ret5', '近 5 日'], d20: ['ret20', '近 20 日'] };
const FULL = { today: [.03, .05], d5: [.07, .12], d20: [.15, .25] };          // 颜色打满的涨跌幅：[行业, 个股]
const SIZE = { cap: '流通市值', amount: '成交额' };
const yi = x => x == null ? '—' : num(x, x >= 100 ? 0 : 1) + ' 亿';
const day = t => `${+t.slice(5, 7)} 月 ${+t.slice(8, 10)} 日` + (t.slice(11, 16) >= '15:00' ? '收盘' : ` ${t.slice(11, 16)} 盘中`);
// 涨跌幅 -> 色块和字的颜色：不涨不跌是暗色，越接近上限越亮；亮色块上用深色字
function shade(x, full) {
  if (x == null) return [css('calm'), css('ink-3')];
  const t = Math.min(1, Math.abs(x) / full);
  return [mix(css('calm'), css(x >= 0 ? 'up' : 'down'), t ** .8), t > .62 ? css('ground') : css('ink')];
}
const swing = (x, top) => h('span', { class: 'swing', title: pct(x) }, x == null ? null : h('i', { style: { [x >= 0 ? 'left' : 'right']: '50%', width: Math.min(50, Math.abs(x) / top * 50) + '%', background: `var(--${x >= 0 ? 'up' : 'down'})`, transformOrigin: x >= 0 ? 'left' : 'right' } }));
const breadth = g => h('span', { class: 'breadth', title: `上涨 ${g.up}，下跌 ${g.down}，平 ${g.count - g.up - g.down}` }, h('i', { style: { width: g.up / g.count * 100 + '%' } }), h('u', { style: { width: (g.count - g.up - g.down) / g.count * 100 + '%' } }));

export default async function (root, ctx) {
  let a = await get('/api/atlas').catch(() => null);
  if (!a?.available) return root.append(await masthead('大盘', '', { sky: 'glow' }), h('div', { class: 'wrap', style: { paddingTop: '40px' } }, empty('实时采集还没有算出全市场的分类数据。服务器上的采集进程启动几分钟后这里就有内容。')));
  const order = [...a.groups.industry].filter(g => g.pct != null).sort((x, y) => y.pct - x.pct), m0 = a.market;
  const state = { size: 'cap', color: 'today', level: innerWidth < 700 ? 'sector' : 'stock', focus: null, relative: true };
  const top = h('div', { class: 'wrap' }), body = h('div', { class: 'wrap', style: { paddingTop: '64px' } });
  root.append(await masthead('大盘', `${day(a.quote_time)}，按流通市值加权全市场 ${pct(m0.pct)}，${num(m0.up)} 只上涨、${num(m0.down)} 只下跌`,
    { sky: 'glow', main: order.length > 2 ? { values: order.map(g => g.pct), peaked: true, label: i => `${order[i].name}\n${pct(order[i].pct)}，${order[i].up}/${order[i].count} 只上涨` } : null }, `近山是 ${order.length} 个申万一级行业今天的涨跌幅`), top, body);

  const heat = h('div'), heatMeta = h('span', { class: 'meta' }), matrix = h('div'), list = h('div'), pair = h('div', { class: 'grid' });
  const closed = () => a.quote_time.slice(11, 16) >= '15:00';
  const drawTop = v => {
    const m = a.market, more = closed() && m.prev_amount ? `较上一日 ${pct(m.amount / m.prev_amount - 1, 0)}` : '万亿';
    top.replaceChildren(h('div', { style: { paddingTop: '26px' } }, indexRow(v || ctx.live())), stats([['加权涨跌', pct(m.pct), '流通市值加权', dir(m.pct)], ['中位数', pct(m.median), null, dir(m.median)],
      ['上涨', num(m.up), `占 ${pct(m.up / m.count, 0, false)}`], ['下跌', num(m.down), `平 ${m.flat}`], ['涨停 / 跌停', `${m.limit_up} / ${m.limit_down}`], ['成交额', (m.amount / 1e12).toFixed(2), more]]));
  };
  // ---- 热力图 ----
  const HEIGHT = innerWidth < 700 ? 540 : 680;
  // 色块上写什么由它大约有多大决定：够大写名字和涨跌幅，小一些只写名字，再小就不写（悬停或点开看）
  const words = (value, total, ink) => { const px = value / total * (map.clientWidth || 1000) * HEIGHT; return { color: ink, show: px >= 1900, lines: px >= 3600 ? 2 : 1 }; };
  const tiles = () => {
    const s = a.stocks, key = COLOR[state.color][0], full = FULL[state.color], sizeOf = i => s[state.size][i], n = s.symbol.length;
    let total = 1;
    const leaf = i => { const [color, ink] = shade(s[key][i], full[1]); return { name: s.name[i], value: sizeOf(i), stock: i, l1: s.l1[i], itemStyle: { color }, label: words(sizeOf(i), total, ink) }; };
    const rest = (rows, l1) => { if (!rows.length) return []; const w = rows.reduce((t, i) => t + (s.cap[i] || 0), 0), x = w ? rows.reduce((t, i) => t + (s[key][i] ?? 0) * (s.cap[i] || 0), 0) / w : null, [color, ink] = shade(x, full[1]);
      const value = rows.reduce((t, i) => t + (sizeOf(i) || 0), 0);
      return [{ name: `其余 ${rows.length} 只`, value, l1, rest: rows.length, shown: x, itemStyle: { color }, label: words(value, total, ink) }]; };
    const group = (g, children, l1) => { const kids = children.filter(c => c.value > 0); return { name: g.name, l1, group: g, children: kids, wide: kids.reduce((t, c) => t + c.value, 0) / total > .028, upperLabel: { color: css(dir(g[key]) || 'ink-2') } }; };
    const mine = l1 => { const rows = []; for (let i = 0; i < n; i++) if (s.l1[i] === l1 && sizeOf(i) > 0) rows.push(i); return rows.sort((x, y) => sizeOf(y) - sizeOf(x)); };
    if (state.focus != null) {                                       // 一个行业：二级行业分组，成分股全部列出
      const rows = mine(state.focus), subs = a.groups.sector.filter(g => g.parent === a.l1[state.focus]);
      total = rows.reduce((t, i) => t + sizeOf(i), 0) || 1;
      return subs.map(g => group(g, rows.filter(i => s.l2[i] === g.id).map(leaf), state.focus)).filter(g => g.children.length);
    }
    const worth = x => (state.size === 'cap' ? x.cap : x.amount) / 1e8;
    if (state.level === 'sector') { total = a.groups.sector.reduce((t, x) => t + worth(x), 0) || 1;
      return a.groups.industry.map(g => group(g, a.groups.sector.filter(x => x.parent === g.name).map(x => { const [color, ink] = shade(x[key], full[0]);
        return { name: x.name, value: worth(x), l1: g.id, group: x, itemStyle: { color }, label: words(worth(x), total, ink) }; }), g.id)).filter(g => g.children.length); }
    total = Array.from({ length: n }, (_, i) => sizeOf(i) || 0).reduce((x, y) => x + y, 0) || 1;
    const floor = total * (innerWidth < 700 ? 150 : 64) / ((map.clientWidth || 1000) * HEIGHT);                  // 小到看不清的色块并成"其余"
    return a.groups.industry.map(g => { const rows = mine(g.id), big = rows.filter(i => sizeOf(i) >= floor); return group(g, [...big.map(leaf), ...rest(rows.slice(big.length), g.id)], g.id); }).filter(g => g.children.length);
  };
  const tip = p => { const d = p.data, s = a.stocks, line = (x, y, z) => `今日 <b>${pct(x)}</b>　5 日 ${pct(y, 1)}　20 日 ${pct(z, 1)}`;
    if (d.stock != null) { const i = d.stock; return `<b>${s.name[i]}</b> ${s.symbol[i]}　${a.l2[s.l2[i]]}<br>${line(s.pct[i], s.ret5[i], s.ret20[i])}<br>流通市值 ${yi(s.cap[i])}　成交额 ${yi(s.amount[i])}`; }
    if (d.rest) return `<b>${a.l1[d.l1]}</b> 里较小的 ${d.rest} 只<br>${COLOR[state.color][1]} ${pct(d.shown)}（流通市值加权）<br>点开看全部成分股`;
    const g = d.group; if (!g) return '';
    return `<b>${g.name}</b>　${g.count} 只<br>${line(g.pct, g.ret5, g.ret20)}<br>上涨 ${g.up} 只，下跌 ${g.down} 只${g.limit_up ? `，涨停 ${g.limit_up}` : ''}${g.limit_down ? `，跌停 ${g.limit_down}` : ''}<br>流通市值 ${yi(g.cap / 1e8)}　成交额 ${yi(g.amount / 1e8)}<br>领涨 ${g.leaders.slice(0, 2).map(l => `${l[1]} ${pct(l[2], 1)}`).join('、')}`; };
  // 分组小到画不下成分时，ECharts 把整组画成一块：让它用中性色（levels[0].color），不要落到默认的彩色色板上。
  // 不能给分组节点单独设 itemStyle.color——那样这一组的文字会全部不显示。
  const map = chart(HEIGHT, () => { const key = COLOR[state.color][0], show = p => { const d = p.data, x = d.stock != null ? a.stocks[key][d.stock] : d.rest ? d.shown : d.group?.[key]; return d.label?.lines === 1 ? p.name : `${p.name}\n${pct(x, Math.abs(x) >= .1 ? 1 : 2)}`; };
    return { ...base(), tooltip: { ...base().tooltip, trigger: 'item', confine: true, formatter: tip },
      series: [{ type: 'treemap', data: tiles(), left: 0, right: 0, top: 0, bottom: 0, roam: false, nodeClick: false, breadcrumb: { show: false }, animationDurationUpdate: 500,
        label: { show: true, position: 'insideTopLeft', distance: 5, fontSize: 13, lineHeight: 17, overflow: 'truncate', formatter: show },
        upperLabel: { show: true, height: 27, fontSize: 14.5, fontWeight: 600, fontFamily: css('serif'), overflow: 'truncate', formatter: p => p.data.wide ? `${p.name}  ${pct(p.data.group?.[key], 1)}` : p.name },
        itemStyle: { borderColor: css('ground'), borderWidth: 0, gapWidth: 1 }, emphasis: { itemStyle: { borderColor: css('moon'), borderWidth: 1 }, label: { fontWeight: 600 } },
        levels: [{ itemStyle: { borderWidth: 0, gapWidth: 7 }, upperLabel: { show: false }, color: [css('calm')], colorMappingBy: 'id' }, { itemStyle: { borderColor: css('ground'), borderWidth: 0, gapWidth: 1 } }, { itemStyle: { gapWidth: 1 } }] }] }; },
    inst => inst.on('click', p => { if (state.focus == null && p.data?.l1 != null) focus(p.data.l1); }));
  const drawHeat = () => {
    const usable = k => a.stocks[COLOR[k][0]].some(x => x != null), colors = Object.keys(COLOR).filter(usable);
    if (!colors.includes(state.color)) state.color = 'today';
    const redraw = () => { map.chart.draw(); note(); }, full = () => FULL[state.color][state.level === 'sector' && state.focus == null ? 0 : 1];
    const scale = h('p', { class: 'scale' }), note = () => scale.replaceChildren(h('span', {}, pct(-full(), 0)), h('i'), h('span', {}, pct(full(), 0)),
      h('span', { class: 'note' }, state.focus != null ? '色块是成分股，按二级行业分组' : state.level === 'sector' ? '色块是申万二级行业，点一下看这个行业的成分股' : '色块是个股，较小的并成"其余"；点一下看这个行业的全部成分股'));
    heatMeta.replaceChildren(...(state.focus != null ? [h('button', { class: 'link back', type: 'button', onclick: () => focus(null) }, '‹ 全市场'), `${a.l1[state.focus]}，${a.groups.industry.find(g => g.id === state.focus)?.count ?? ''} 只`] : [`${num(a.stocks.symbol.length)} 只沪深股票`]));
    heat.replaceChildren(h('div', { class: 'controls' },
      state.focus == null ? h('div', {}, h('label', {}, '层级'), segmented([['stock', '个股'], ['sector', '行业']], state.level, k => { state.level = k; redraw(); })) : null,
      h('div', {}, h('label', {}, '面积'), segmented(Object.entries(SIZE), state.size, k => { state.size = k; redraw(); })),
      h('div', {}, h('label', {}, '颜色'), segmented(colors.map(k => [k, COLOR[k][1]]), state.color, k => { state.color = k; redraw(); }))), map, scale,
      a.gap_days.length ? h('p', { class: 'notice' }, `清洗库停在 ${a.base_day}，${a.gap_days.map(md).join('、')} 的行情还没入库：近 5 日、近 20 日暂时算不了，流通市值按 ${md(a.base_day)} 收盘估算。数据更新后自动恢复。`) : null);
    note(); if (map.chart.inst) map.chart.draw();
  };
  const focus = id => { state.focus = id; drawHeat(); if (id != null) heat.closest('section').scrollIntoView({ behavior: 'smooth', block: 'start' }); };
  // ---- 板块、市值分层 ----
  const groups = items => { const top = Math.max(...items.map(g => Math.abs(g.pct ?? 0)), .005);
    return h('ul', { class: 'groups' }, items.map(g => { const [name, sub] = g.name.split(' · '); return h('li', {}, h('div', {}, h('b', {}, name), h('span', { class: 'sub' }, `${sub ? sub + '，' : ''}${num(g.count)} 只`, h('span', { class: 'wide' }, `，成交占 ${pct(g.amount / a.market.amount, 0, false)}`))),
      swing(g.pct, top), h('div', { class: 'r ' + dir(g.pct) }, pct(g.pct)), h('div', { class: 'tail' }, breadth(g), `上涨 ${pct(g.up / g.count, 0, false)}`)); })); };
  // ---- 申万行业 ----
  const industries = () => { const rows = a.groups.industry, top = Math.max(...rows.map(g => Math.abs(g.pct ?? 0)), .005), has5 = rows.some(g => g.ret5 != null);
    return table([{ key: 'name', label: '行业', cell: g => h('span', { class: 'num' }, h('b', {}, g.name), h('span', { class: 'code' }, g.count + ' 只')) },
      { key: 'pct', label: '涨跌幅', right: true, cell: g => [swing(g.pct, top), h('span', { class: 'num ' + dir(g.pct), style: { display: 'inline-block', width: '74px' } }, pct(g.pct))] },
      { key: 'up', label: '上涨家数', right: true, value: g => g.up / g.count, cell: g => [breadth(g), `${g.up}/${g.count}`] }, { key: 'median', label: '中位数', right: true, cell: g => move(g.median) },
      { key: 'amount', label: '成交额', right: true, cell: g => [yi(g.amount / 1e8), h('span', { class: 'code' }, pct(g.amount / a.market.amount, 1, false))] },
      { key: 'limit_up', label: '涨停 / 跌停', right: true, cell: g => g.limit_up || g.limit_down ? `${g.limit_up} / ${g.limit_down}` : h('span', { class: 'dim' }, '—') },
      ...(has5 ? [{ key: 'ret5', label: '近 5 日', right: true, cell: g => move(g.ret5, 1) }, { key: 'ret20', label: '近 20 日', right: true, cell: g => move(g.ret20, 1) }] : []),
      { key: 'leaders', label: '领涨', fixed: true, cell: g => h('span', { class: 'soft num' }, g.leaders.slice(0, 2).map(l => l[1]).join('、')) }], rows, { sort: ['pct', 'desc'], pick: { key: g => g.id, go: g => focus(g.id) } }); };
  // ---- 行业轮动 ----
  const rotation = () => { const r = a.rotation, n = r.dates.length, small = innerWidth < 700, sum = v => v.reduce((t, x) => t + (x ?? 0), 0);
    const rows = r.rows.map(x => ({ name: x.name, raw: x.values, shown: x.values.map((v, i) => v == null || r.market[i] == null ? null : state.relative ? v - r.market[i] : v) })).sort((x, y) => sum(y.shown) - sum(x.shown));
    const cap = state.relative ? .025 : .035, cells = rows.flatMap((x, y) => x.shown.map((v, i) => v == null ? null : [i, y, Math.max(-cap, Math.min(cap, v)), v, x.raw[i]]).filter(Boolean));
    return chart(rows.length * (small ? 21 : 24) + 34, () => ({ ...base({ grid: { left: 0, right: small ? 16 : 6, top: 30, bottom: 0, containLabel: true } }),
      tooltip: { ...base().tooltip, trigger: 'item', confine: true, formatter: p => `<b>${rows[p.data[1]].name}</b>　${r.dates[p.data[0]]}<br>涨跌 ${pct(p.data[4])}，大盘 ${pct(r.market[p.data[0]])}<br>相对大盘 <b>${pct(p.data[4] - r.market[p.data[0]])}</b>` },
      xAxis: { type: 'category', data: r.dates, position: 'top', axisLine: { show: false }, axisTick: { show: false }, splitLine: { show: false }, axisLabel: { color: css('ink-3'), fontSize: 12.5, interval: small ? i => (n - 1 - i) % 5 === 0 : i => (n - 1 - i) % 2 === 0, formatter: md } },
      yAxis: { type: 'category', data: rows.map(x => x.name), inverse: true, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: css('ink-2'), fontSize: small ? 13 : 14.5, margin: 12 } },
      visualMap: { show: false, min: -cap, max: cap, dimension: 2, inRange: { color: [css('down'), css('calm'), css('up')] } },
      series: [{ type: 'heatmap', data: cells, itemStyle: { borderColor: css('ground'), borderWidth: small ? 1 : 2, borderRadius: 3 }, emphasis: { itemStyle: { borderColor: css('moon'), borderWidth: 1 } } }] })); };
  const drawRotation = () => matrix.replaceChildren(rotation());

  const draw = v => {
    drawTop(v); drawHeat(); drawRotation(); list.replaceChildren(industries());
    pair.replaceChildren(sheet('c6', '按板块', '流通市值加权涨跌幅', groups(a.groups.board)), sheet('c6', '按市值', '按上一交易日流通市值排名分层', groups(a.groups.size)));
  };
  body.append(sheet('', '热力图', heatMeta, heat), pair,
    sheet('', '申万行业', '点一行，在热力图里看这个行业的成分股', list),
    sheet('', '行业轮动', [`最近 ${a.rotation.dates.length} 个交易日，每格是一个行业一天的表现，按区间合计从强到弱排`, h('span', { class: 'right' }, segmented([[true, '相对大盘'], [false, '自身涨跌']], state.relative, k => { state.relative = k; drawRotation(); }))], matrix));
  draw(ctx.live());
  let seen = a.quote_time, asked = Date.now();
  await ctx.onLive(async v => {                                        // 报价更新了才重新取：一份有四百多 KB，最多三分钟取一次
    drawTop(v); if (Date.now() - asked < 170000) return; asked = Date.now();
    const next = await get('/api/atlas').catch(() => null);
    if (next?.available && next.quote_time !== seen) { a = next; seen = a.quote_time; if (state.focus != null && !a.l1[state.focus]) state.focus = null; draw(v); }
  });
}
