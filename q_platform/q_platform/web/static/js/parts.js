// 多个页面共用的组成部分。
import { h, get, pct, num, dir, css, mix, chart, base, axisX, axisY, clock, empty, heatColor, stage } from './lib.js';

// 页首：一行标题、一句话
export const pageHead = (title, sub, ...more) => h('header', { class: 'head' }, h('h1', {}, title), sub ? h('p', {}, sub) : null, ...more);
// 过去一年每天的市场情绪（/api/mood）：几个页面共用一次请求
let moodCache;
export const yearMood = () => (moodCache ||= get('/api/mood').catch(() => null)).then(m => { if (!m) moodCache = null; return m; });
export const indexRow = live => h('div', { class: 'indices' }, (live?.indices || []).map(i => h('div', {}, h('span', {}, i.name), h('b', {}, num(i.price, 2)), h('em', { class: dir(i.pct) }, pct(i.pct)))));
// 一句话概括盘面：只陈述涨跌家数
export function headline(p) {
  if (!p) return null;
  const all = p.up_count + p.down_count + p.flat_count, say = (n, word) => { const t = n / all * 10, k = Math.round(t); return `${Math.abs(t - k) < .08 ? '' : t < k ? '近' : '超'}${'零一两三四五六七八九十'[k]}成个股${word}`; };
  return p.down_count / all >= .55 ? say(p.down_count, '下跌') : p.up_count / all >= .55 ? say(p.up_count, '上涨') : '个股涨跌互现';
}
// 大盘、星图共用：亿元，和 /api/atlas 里报价时间的说法
export const yi = x => x == null ? '—' : num(x, x >= 100 ? 0 : 1) + ' 亿';
export const quoteDay = t => `${+t.slice(5, 7)} 月 ${+t.slice(8, 10)} 日` + (t.slice(11, 16) >= '15:00' ? '收盘' : ` ${t.slice(11, 16)} 盘中`);
export const when = v => { const t = v.quote_time || ''; return !t ? '' : `${+t.slice(0, 2)} 月 ${+t.slice(3, 5)} 日` + (t.slice(6) >= '15:00' ? '收盘' : ` ${t.slice(6)} 盘中`); };
// 每根柱是一只持仓，从涨到跌排开，悬停看名字
export function ripple(positions) {
  const list = positions.filter(p => p.pct != null).sort((a, b) => b.pct - a.pct); if (!list.length) return empty('交易时段会显示持仓的实时涨跌。');
  const high = Math.max(0, ...list.map(p => p.pct)), low = Math.max(0, ...list.map(p => -p.pct)), range = high + low || .01, mid = high / range * 92 + 4;
  const who = h('p', { class: 'who' }), show = p => who.replaceChildren(h('b', {}, p.name), h('span', { class: 'code' }, p.symbol), `　现价 ${num(p.price, 2)}　`, h('span', { class: dir(p.pct) }, pct(p.pct)));
  show(list.reduce((a, b) => Math.abs(b.pct) > Math.abs(a.pct) ? b : a));
  return h('div', {}, h('div', { class: 'rip', style: { '--mid-y': mid + '%' } }, list.map((p, i) => h('div', { tabindex: 0, 'aria-label': `${p.name} ${pct(p.pct)}`, onpointerenter: () => show(p), onfocus: () => show(p) },
    h('i', { style: { '--i': i, height: Math.max(1.5, Math.abs(p.pct) / range * 92) + '%', [p.pct >= 0 ? 'bottom' : 'top']: (p.pct >= 0 ? 100 - mid : mid) + '%', transformOrigin: p.pct >= 0 ? 'bottom' : 'top', background: `var(--${dir(p.pct) || 'mid'})` } })))), who);
}
export function moodBand(mood, height = 230) {
  const n = 250, dates = mood.dates.slice(-n), t = mood.mood.temperature.slice(-n), up = mood.mood.limit_up.slice(-n), ratio = mood.mood.up_ratio.slice(-n);
  return chart(height, () => ({ ...base({ grid: { left: 0, right: 44, top: 8 } }),
    tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => { const i = p[0].dataIndex; return `${dates[i]}<br><b>${Math.round(t[i])} 度 · ${stage(t[i])}</b><br>涨停 ${up[i]} 家，上涨占比 ${Math.round(ratio[i] * 100)}%`; } },
    xAxis: { ...axisX(dates, { label: { formatter: d => d.slice(0, 7), interval: i => i > 0 && dates[i].slice(5, 7) !== dates[i - 1].slice(5, 7) && +dates[i].slice(5, 7) % 2 === 1 } }), boundaryGap: true, axisLine: { show: false } },
    yAxis: { type: 'value', min: 0, max: 100, show: false },
    series: [{ type: 'bar', data: t.map(v => ({ value: v, itemStyle: { color: heatColor(v), borderRadius: 3 } })), barCategoryGap: '22%', markLine: { silent: true, symbol: 'none', lineStyle: { color: css('ink-3'), type: 'dashed', width: 1, opacity: .5 }, label: { position: 'end', color: css('ink-3'), fontSize: 13, formatter: p => p.value === 80 ? '亢奋' : '冰点' }, data: [{ yAxis: 80 }, { yAxis: 20 }] } }] }));
}
export function distribution(live, height = 300) {
  const p = live.pulse;
  return chart(height, () => ({ ...base({ grid: { left: 0, right: 0, top: 28, bottom: 0 } }),
    tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: x => `${x[0].name}<br><b>${x[0].value} 只</b>` },
    xAxis: { ...axisX(live.bins, { label: { interval: 0, fontSize: 13, lineHeight: 17, formatter: s => s.replace('~', '\n至') } }), boundaryGap: true }, yAxis: { type: 'value', show: false },
    series: [{ type: 'bar', barCategoryGap: '18%', label: { show: true, position: 'top', color: css('ink-2'), fontSize: 14 }, data: p.dist.map((v, i) => ({ value: v, itemStyle: { color: i < 5 ? css('down') : i > 5 ? css('up') : css('mid'), opacity: i === 5 ? 1 : .55 + .45 * Math.abs(i - 5) / 5, borderRadius: 9 } })) }] }));
}
export function themeList(items, count) {
  const list = items.slice(0, count), top = Math.max(...list.map(t => Math.abs(t.pct)), .01);
  return h('ul', { class: 'themes' }, list.map(t => h('li', {},
    h('div', {}, h('b', {}, t.name), t.same.length ? h('span', { class: 'sub', title: t.same.join('、') }, t.same.join('、')) : null),
    h('div', { class: 'track', title: pct(t.pct) }, h('i', { style: { left: 0, width: Math.abs(t.pct) / top * 100 + '%', background: `var(--${t.pct >= 0 ? 'up' : 'down'})` } })),
    h('div', { class: 'r ' + dir(t.pct) }, pct(t.pct)),
    h('div', { class: 'lead2', title: t.leaders.map(l => l.name + ' ' + pct(l.pct, 1)).join('  ') }, t.limits ? h('span', { class: 'tag pos', style: { marginRight: '7px' } }, t.limits + ' 涨停') : null, t.leaders.slice(0, 2).map(l => l.name).join('、')))));
}
// 居中的涨跌条（top 是打满的幅度）和上涨 / 平 / 下跌家数条
export const swing = (x, top) => h('span', { class: 'swing', title: pct(x) }, x == null ? null : h('i', { style: { [x >= 0 ? 'left' : 'right']: '50%', width: Math.min(50, Math.abs(x) / top * 50) + '%', background: `var(--${x >= 0 ? 'up' : 'down'})`, transformOrigin: x >= 0 ? 'left' : 'right' } }));
export const breadth = g => h('span', { class: 'breadth', title: `上涨 ${g.up}，下跌 ${g.down}，平 ${g.count - g.up - g.down}` }, h('i', { style: { width: g.up / g.count * 100 + '%' } }), h('u', { style: { width: (g.count - g.up - g.down) / g.count * 100 + '%' } }));
// 归纳的句子：其中的 +1.23% / −1.23% 上色，文字照样作为文本节点插入
export const signed = text => text.split(/([+−]\d[\d,.]*%)/).map((s, i) => i % 2 ? h('span', { class: 'num ' + (s[0] === '+' ? 'up' : 'down') }, s) : s);
export const briefList = items => h('ul', { class: 'brief' }, items.map(x => h('li', {}, h('b', {}, x.label), h('p', {}, signed(x.text)))));
export const alertList = (alerts, count = 6) => alerts.length ? h('ul', { class: 'alerts' }, alerts.slice(0, count).map(a => h('li', { class: a.level }, h('b', {}, a.title), h('span', {}, a.detail)))) : empty('目前没有触发提醒。持仓和自选股大幅波动、偏空公告、普跌时会出现在这里。');
export function newsItem(n, { body = true, tags = true } = {}) {
  const same = n.content.startsWith(n.title.replace(/…$/, '')), title = same && n.content.length <= 110 ? n.content : n.title;       // 没有标题的电报：正文就是标题
  const long = n.content && title !== n.content;
  const p = long && body ? h('p', {}, n.content.length > 150 ? n.content.slice(0, 150) + '…' : n.content) : null;
  const more = p && n.content.length > 150 ? h('button', { class: 'link', type: 'button', onclick: e => { p.textContent = n.content; e.currentTarget.remove(); } }, '展开') : null;
  return h('li', { class: n.key ? '' : 'minor' }, h('time', {}, clock(n.time)), h('div', {}, h('h3', {}, title), p, more, tags ? h('div', { class: 'tags' },
    n.tone > 0 ? h('span', { class: 'tag pos' }, '偏多') : n.tone < 0 ? h('span', { class: 'tag neg' }, '偏空') : null, n.mine.length ? h('span', { class: 'tag warn' }, '持仓或自选') : null,
    n.symbols.slice(0, 4).map(s => h('span', { class: 'tag good' }, s.name)), n.themes.slice(0, 3).map(t => h('span', { class: 'tag' }, t)), h('span', { class: 'sub' }, n.sources.join('、'))) : null));
}
export const TIME_GRID = (top, bottom = 26) => ({ left: 52, right: 14, top, bottom, containLabel: false });
export const years = dates => axisX(dates, { label: { hideOverlap: false, formatter: d => d.slice(0, 4), interval: i => i > 0 && dates[i].slice(0, 4) !== dates[i - 1].slice(0, 4) } });
export function curves(dates, series, colors, { height = 320, log = false, area } = {}) {
  return chart(height, () => { const c = colors(), off = mix(css('ground'), css('ink-3'), .6);       // 图例里没选中的那几条：比次要文字再暗一些
    return { ...base({ grid: log ? TIME_GRID(44) : { top: 44 } }), legend: { top: 0, left: 0, icon: 'roundRect', itemWidth: 16, itemHeight: 3, textStyle: { color: css('ink-2'), fontSize: 14.5 }, itemGap: 22, inactiveColor: off, inactiveBorderColor: off, selected: { '中证1000': false, '中证全指': false } },
      tooltip: { ...base().tooltip, order: 'valueDesc', valueFormatter: v => v == null ? '—' : pct(v - 1, 1) }, xAxis: log ? years(dates) : axisX(dates, { label: { formatter: d => d.slice(5) } }), yAxis: axisY({ axis: log ? { type: 'log', logBase: 2 } : {}, label: { formatter: v => log ? String(+v.toFixed(3)) : pct(v - 1, dates.length > 60 ? 0 : 1) } }),
      series: Object.entries(series).map(([name, data], i) => ({ name, type: 'line', data, showSymbol: dates.length < 12, symbolSize: 6, color: c[name], lineStyle: { width: i ? 1.5 : 2.8, type: name.startsWith('中证') ? 'dashed' : 'solid' }, areaStyle: i || !log ? undefined : { origin: 'start', opacity: .3, color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: css('accent') }, { offset: 1, color: css('accent') + '00' }] } }, z: i ? 2 : 5, connectNulls: true,
        markArea: i || !area ? undefined : { silent: true, itemStyle: { color: css('shade') }, label: { color: css('ink-2'), fontSize: 14, position: 'insideTop' }, data: [[{ name: area[1], xAxis: area[0] }, { xAxis: dates.at(-1) }]] } })) }; });
}
