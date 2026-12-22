// 多个页面共用的组成部分。
import { h, pct, move, num, dir, css, chart, base, axisX, axisY, clock, md, empty, heatColor, stage } from './lib.js';

export function moodBand(mood, height = 176) {
  const n = 250, dates = mood.dates.slice(-n), t = mood.mood.temperature.slice(-n), up = mood.mood.limit_up.slice(-n), ratio = mood.mood.up_ratio.slice(-n);
  return chart(height, () => ({ ...base({ grid: { left: 0, right: 40, top: 8 } }),
    tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: p => { const i = p[0].dataIndex; return `${dates[i]}<br><b>${Math.round(t[i])} 度 · ${stage(t[i])}</b><br>涨停 ${up[i]} 家，上涨占比 ${Math.round(ratio[i] * 100)}%`; } },
    xAxis: { ...axisX(dates, { label: { formatter: d => d.slice(0, 7), interval: i => i > 0 && dates[i].slice(5, 7) !== dates[i - 1].slice(5, 7) && +dates[i].slice(5, 7) % 2 === 1 } }), boundaryGap: true, axisLine: { show: false } },
    yAxis: { type: 'value', min: 0, max: 100, show: false },
    series: [{ type: 'bar', data: t.map(v => ({ value: v, itemStyle: { color: heatColor(v), borderRadius: [2, 2, 0, 0] } })), barCategoryGap: '22%', markLine: { silent: true, symbol: 'none', lineStyle: { color: css('ink-3'), type: 'dashed', width: 1, opacity: .5 }, label: { position: 'end', color: css('ink-3'), fontSize: 11, formatter: p => p.value === 80 ? '亢奋' : '冰点' }, data: [{ yAxis: 80 }, { yAxis: 20 }] } }] }));
}
export function distribution(live, height = 210) {
  const p = live.pulse;
  return chart(height, () => ({ ...base({ grid: { left: 0, right: 0, top: 24, bottom: 0 } }),
    tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, formatter: x => `${x[0].name}<br><b>${x[0].value} 只</b>` },
    xAxis: { ...axisX(live.bins, { label: { interval: 0, fontSize: 11, lineHeight: 14, formatter: s => s.replace('~', '\n至') } }), boundaryGap: true }, yAxis: { type: 'value', show: false },
    series: [{ type: 'bar', barCategoryGap: '18%', label: { show: true, position: 'top', color: css('ink-2'), fontSize: 11 }, data: p.dist.map((v, i) => ({ value: v, itemStyle: { color: i < 5 ? css('down') : i > 5 ? css('up') : css('mid'), opacity: i === 5 ? 1 : .55 + .45 * Math.abs(i - 5) / 5, borderRadius: [3, 3, 0, 0] } })) }] }));
}
export function themeList(items, count) {
  const list = items.slice(0, count), top = Math.max(...list.map(t => Math.abs(t.pct)), .01);
  return h('ul', { class: 'themes' }, list.map(t => h('li', {},
    h('div', {}, h('b', {}, t.name), t.same.length ? h('span', { class: 'sub', title: t.same.join('、') }, t.same.join('、')) : null),
    h('div', { class: 'track', title: pct(t.pct) }, h('i', { style: { left: 0, width: Math.abs(t.pct) / top * 100 + '%', background: `var(--${t.pct >= 0 ? 'up' : 'down'})` } })),
    h('div', { class: 'num ' + dir(t.pct), style: { textAlign: 'right' } }, pct(t.pct)),
    h('div', { class: 'lead2', title: t.leaders.map(l => l.name + ' ' + pct(l.pct, 1)).join('  ') }, t.limits ? h('span', { class: 'tag pos', style: { marginRight: '7px' } }, t.limits + ' 涨停') : null, t.leaders.slice(0, 2).map(l => l.name).join('、')))));
}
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
export const TIME_GRID = (top, bottom = 24) => ({ left: 46, right: 14, top, bottom, containLabel: false });
export const years = dates => axisX(dates, { label: { hideOverlap: false, formatter: d => d.slice(0, 4), interval: i => i > 0 && dates[i].slice(0, 4) !== dates[i - 1].slice(0, 4) } });
export function curves(dates, series, colors, { height = 320, log = false, area } = {}) {
  return chart(height, () => { const c = colors();
    return { ...base({ grid: log ? TIME_GRID(34) : { top: 34 } }), legend: { top: 0, left: 0, icon: 'roundRect', itemWidth: 16, itemHeight: 3, textStyle: { color: css('ink-2'), fontSize: 12.5 }, inactiveColor: css('ink-3'), inactiveBorderColor: css('rule'), selected: { '中证1000': false, '中证全指': false } },
      tooltip: { ...base().tooltip, order: 'valueDesc', valueFormatter: v => v == null ? '—' : pct(v - 1, 1) }, xAxis: log ? years(dates) : axisX(dates), yAxis: axisY({ axis: log ? { type: 'log', logBase: 2 } : {}, label: { formatter: v => log ? String(+v.toFixed(3)) : pct(v - 1, dates.length > 60 ? 0 : 1) } }),
      series: Object.entries(series).map(([name, data], i) => ({ name, type: 'line', data, showSymbol: dates.length < 12, symbolSize: 6, color: c[name], lineStyle: { width: i ? 1.4 : 2.4 }, z: i ? 2 : 5, connectNulls: true,
        markArea: i || !area ? undefined : { silent: true, itemStyle: { color: css('wash') }, label: { color: css('ink-3'), fontSize: 12, position: 'insideTop' }, data: [[{ name: area[1], xAxis: area[0] }, { xAxis: dates.at(-1) }]] } })) }; });
}
