// 总览：今天和最近二十个交易日的盘面归纳。句子和序列由实时采集算好放在 /api/live 的 brief 里（见 sentiment/brief.py）。
import { h, sheet, empty, pct, num, move, stage, countUp, chart, base, axisX, axisY, css, heatColor, md, dir, esc } from '../lib.js';
import { distribution, themeList, newsItem, indexRow, headline, when, briefList, swing, yearMood } from '../parts.js';

const wan = x => (x / 1e12).toFixed(2);
const bar = (x, on = 1) => ({ value: x, itemStyle: { color: css(x >= 0 ? 'up' : 'down'), opacity: on, borderRadius: x >= 0 ? [4, 4, 0, 0] : [0, 0, 4, 4] } });
const shadow = () => ({ type: 'shadow', shadowStyle: { color: css('shade') } });

export default async function (root, ctx) {
  const mood = await yearMood();
  const now = mood?.mood.temperature.at(-1), title = h('h1'), line = h('p'), day = h('p'), number = h('b'), next = h('a', { class: 'link', href: '#/outlook', hidden: true });
  let row = h('div', { class: 'indices' });
  const text = v => {
    const p = v?.pulse; day.textContent = p ? when(v) : mood ? `${mood.day} 收盘` : ''; title.textContent = headline(p) || (mood ? `市场情绪${stage(now)}` : '量化研究台');
    line.textContent = p ? `${num(p.down_count)} 只下跌，${num(p.up_count)} 只上涨，两市成交 ${wan(p.amount)} 万亿` : '全市场报价还没有凑齐，稍等几分钟。'; const fresh = indexRow(v); row.replaceWith(fresh); row = fresh;
    const o = v?.outlook; next.hidden = !o?.available; if (o?.available) next.textContent = `明日参考：${o.label === '中性' ? '看不出倾向' : o.label}${o.final ? '' : '（盘中临时）'} ›`;
  };
  text(ctx.live());
  // 页首：时间、一句话盘面、家数和成交额；右边是上一个收盘的情绪温度（一条冷到热的刻度）；下面一排指数
  const gauge = now == null ? null : h('div', { class: 'gauge' }, h('span', {}, `市场情绪 · ${mood.day.slice(5)} 收盘`), h('p', {}, number, h('em', {}, `度 · ${stage(now)}`)),
    h('div', { class: 'meter', title: '0 冰点 ～ 100 亢奋' }, h('i', { style: { left: Math.max(0, Math.min(100, now)) + '%' } })));
  root.append(h('header', { class: 'head hero' }, h('div', { class: 'lede' }, day, title, line, next), gauge, row));
  if (now != null) countUp(number, now, x => String(Math.round(x)));

  const today = h('div', { class: 'wrap', style: { paddingTop: '64px' } }), near = h('div'), feed = h('div', { class: 'wrap', style: { paddingTop: '64px' } });
  root.append(today, near, feed);
  let seen;
  const draw = v => {
    text(v); const p = v?.pulse, b = v?.brief, key = v ? `${v.quote_time} ${b?.quote_time} ${b?.base_day}` : '';
    feed.replaceChildren(h('div', { class: 'grid' },
      sheet('c6', '实时题材', h('a', { class: 'meta right', href: '#/market' }, '全部题材'), v?.hot.length ? themeList(v.hot, 7) : empty('交易时段才有实时题材。')),
      sheet('c6', '要闻', h('a', { class: 'meta right', href: '#/news' }, '全部资讯'), v?.headlines.length ? h('ul', { class: 'feedlist' }, v.headlines.slice(0, 6).map(n => newsItem(n, { body: false }))) : empty('最近没有重要快讯。'))));
    if (key === seen) return;                                           // 报价没变：归纳和图不用重画
    seen = key;
    const old = [...today.querySelectorAll('.chart'), ...near.querySelectorAll('.chart')];          // 换下来的旧图要释放（此时新图可能还没接进页面，不能整体清扫）
    const waiting = v ? '全市场报价凑齐后，这里会把今天的盘面归纳成几句话。' : '实时采集没有启动。在服务器上运行 scripts/live.sh start。';
    today.replaceChildren(h('div', { class: 'grid' },
      sheet('c7', '今日归纳', b ? stamp(b.quote_time) : null, b?.today.length ? briefList(b.today) : empty(waiting)),
      p ? sheet('c5', '涨跌分布', `涨停 ${p.limit_up}，炸板 ${p.broken}，跌停 ${p.limit_down}`, distribution(v, 330)) : sheet('c5', '涨跌分布', null, empty('全市场报价还没有凑齐，稍等几分钟。')),
      b?.industries.length ? sheet('c12', '行业一览', [`${b.industries.length} 个申万一级行业今天的涨跌幅，按流通市值加权`, h('a', { class: 'meta right', href: '#/atlas' }, '看热力图和成分股')], industries(b.industries)) : null));
    near.className = b ? 'band' : ''; near.replaceChildren(b ? h('div', { class: 'wrap', style: { paddingBottom: 0 } }, recent(b, v)) : '');
    old.forEach(el => el.chart?.drop());
  };
  if (!ctx.live()) draw(null);
  await ctx.onLive(draw);
}
const stamp = t => `${+t.slice(5, 7)} 月 ${+t.slice(8, 10)} 日` + (t.slice(11, 16) >= '15:00' ? '收盘' : ` ${t.slice(11, 16)}`);

// 行业一览：宽屏是一排柱子（点一根去大盘页看这个行业），窄屏列出最强和最弱的几个
function industries(list) {
  if (innerWidth < 700) { const top = Math.max(...list.map(x => Math.abs(x.pct)), .005), rows = list.length > 10 ? [...list.slice(0, 5), null, ...list.slice(-5)] : list;
    return h('ul', { class: 'groups' }, rows.map(x => x ? h('li', {}, h('a', { href: '#/atlas/' + x.id }, h('b', {}, x.name), h('span', { class: 'sub' }, `${x.up}/${x.count} 只上涨`)), swing(x.pct, top), h('div', { class: 'r ' + dir(x.pct) }, pct(x.pct)))
      : h('li', { style: { padding: '6px 0' } }, h('span', { class: 'sub' }, `中间 ${list.length - 10} 个行业略`)))); }
  return chart(330, () => ({ ...base({ grid: { left: 0, right: 0, top: 26, bottom: 0, containLabel: true } }),
    tooltip: { ...base().tooltip, axisPointer: shadow(), formatter: p => { const x = list[p[0].dataIndex]; return `<b>${esc(x.name)}</b>　${pct(x.pct)}<br>${x.count} 只里 ${x.up} 只上涨<br>点一下看成分股`; } },
    xAxis: { ...axisX(list.map(x => x.name), { label: { interval: 0, fontSize: 13.5, lineHeight: 16, color: css('ink-2'), formatter: s => [...s].join('\n') } }), boundaryGap: true, axisLine: { show: false, onZero: false } },
    yAxis: { type: 'value', show: false },
    series: [{ type: 'bar', barCategoryGap: '24%', cursor: 'pointer', data: list.map(x => ({ ...bar(x.pct), label: { position: x.pct >= 0 ? 'top' : 'bottom' } })),
      label: { show: true, color: css('ink-2'), fontSize: 12.5, formatter: p => pct(p.value, 1) } }] }),
    inst => inst.on('click', p => { if (list[p.dataIndex]) location.hash = '#/atlas/' + list[p.dataIndex].id; }));
}

// 近期：最近二十个交易日
function recent(b, v) {
  const r = b.recent, m = r.mood, has = m.temperature.some(x => x != null);
  return h('div', { class: 'grid' },
    sheet('c12', '近期', `最近 ${r.dates.length} 个交易日`, r.notes.length ? briefList(r.notes) : empty('积累几个交易日的数据后，这里会归纳近期的走势。'),
      b.gap_days.length ? h('p', { class: 'notice' }, `清洗库停在 ${b.base_day}，${b.gap_days.map(md).join('、')} 的行情还没入库：跨这几天的累计涨跌、指数和行业的近 5 日 / 近 20 日暂时算不了，数据更新后自动补上。`) : null),
    sheet('c6', '全市场走势', '流通市值加权；柱是每天的涨跌，线是累计', marketChart(r)),
    sheet('c6', '情绪温度', has ? `截至 ${md(m.dates.at(-1))} 收盘；80 度以上亢奋，20 度以下冰点` : null, has ? moodChart(m) : empty('情绪温度每天收盘后计算。')),
    sheet('c6', '成交额', '万亿；虚线是这段时间的日均', m.amount.length ? amountChart(m, b, v) : empty('还没有成交额序列。')),
    sheet('c6', '指数与行业', null, indexTable(r.indices), leaders(r.leaders)));
}
function marketChart(r) {
  const n = r.dates.length;
  return chart(300, () => ({ ...base({ grid: { top: 16 } }),
    tooltip: { ...base().tooltip, axisPointer: shadow(), formatter: p => { const i = p[0].dataIndex; return `${r.dates[i]}<br>当日 <b>${pct(r.market[i])}</b><br>这 ${n} 天累计 ${pct(r.cumulative[i])}`; } },
    xAxis: { ...axisX(r.dates, { label: { formatter: md } }), boundaryGap: true },
    yAxis: [axisY({ axis: { scale: false }, label: { formatter: x => pct(x, 0) } }), axisY({ axis: { scale: true, splitLine: { show: false } }, label: { formatter: x => pct(x, 0), color: css('accent') } })],
    series: [{ name: '当日', type: 'bar', barCategoryGap: '30%', data: r.market.map(x => x == null ? null : bar(x, .8)) },
      { name: '累计', type: 'line', yAxisIndex: 1, data: r.cumulative, showSymbol: false, color: css('accent'), lineStyle: { width: 2.6 }, z: 5 }] }));
}
function moodChart(m) {
  return chart(300, () => ({ ...base({ grid: { top: 26, right: 44 } }),
    tooltip: { ...base().tooltip, axisPointer: shadow(), formatter: p => { const i = p[0].dataIndex, x = m.temperature[i]; return x == null ? m.dates[i] : `${m.dates[i]}<br><b>${Math.round(x)} 度 · ${stage(x)}</b><br>涨停 ${m.limit_up[i] ?? '—'} 家，跌停 ${m.limit_down[i] ?? '—'} 家`; } },
    xAxis: { ...axisX(m.dates, { label: { formatter: md } }), boundaryGap: true }, yAxis: { type: 'value', min: 0, max: 100, show: false },
    series: [{ type: 'bar', barCategoryGap: '26%', data: m.temperature.map(x => x == null ? null : { value: x, itemStyle: { color: heatColor(x), borderRadius: [4, 4, 0, 0] } }),
      label: { show: innerWidth >= 700, position: 'top', color: css('ink-2'), fontSize: 12.5, formatter: p => Math.round(p.value) },
      markLine: { silent: true, symbol: 'none', lineStyle: { color: css('ink-3'), type: 'dashed', width: 1, opacity: .5 }, label: { position: 'end', color: css('ink-3'), fontSize: 13, formatter: p => p.value === 80 ? '亢奋' : '冰点' }, data: [{ yAxis: 80 }, { yAxis: 20 }] } }] }));
}
// 成交额：库里的二十天；今天已经收盘而库里还没有时，把今天的实时数接在最后（主色）
function amountChart(m, b, v) {
  const dates = [...m.dates], values = m.amount.map(x => ({ value: x, itemStyle: { color: css('mid'), opacity: .75, borderRadius: [4, 4, 0, 0] } }));
  const live = v?.pulse?.amount, closed = b.quote_time.slice(11, 16) >= '15:00';
  if (live && closed && b.day > dates.at(-1)) { dates.push(b.day); values.push({ value: live, itemStyle: { color: css('accent'), borderRadius: [4, 4, 0, 0] } }); }
  const known = m.amount.filter(Boolean), mean = known.reduce((s, x) => s + x, 0) / Math.max(1, known.length);
  return chart(300, () => ({ ...base({ grid: { top: 16, right: 40 } }),
    tooltip: { ...base().tooltip, axisPointer: shadow(), formatter: p => `${p[0].name}<br><b>${wan(p[0].value)} 万亿</b>${p[0].name > m.dates.at(-1) ? '（实时采集，全部沪深股票）' : ''}<br>是这段日均的 ${Math.round(p[0].value / mean * 100)}%` },
    xAxis: { ...axisX(dates, { label: { formatter: md } }), boundaryGap: true }, yAxis: axisY({ axis: { scale: false }, label: { formatter: x => (x / 1e12).toFixed(1) } }),
    series: [{ type: 'bar', barCategoryGap: '26%', data: values, markLine: { silent: true, symbol: 'none', lineStyle: { color: css('ink-2'), type: 'dashed', width: 1 }, label: { position: 'end', color: css('ink-3'), fontSize: 13, formatter: () => wan(mean) }, data: [{ yAxis: mean }] } }] }));
}
const indexTable = rows => h('div', { class: 'scroll' }, h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, '指数'), ['今日', '近 5 日', '近 20 日'].map(x => h('th', { class: 'r' }, x)))),
  h('tbody', {}, rows.map(x => h('tr', {}, h('td', {}, h('b', {}, x.name)), h('td', { class: 'r' }, move(x.pct)), h('td', { class: 'r' }, move(x.ret5, 1)), h('td', { class: 'r' }, move(x.ret20, 1)))))));
function leaders(l) {
  const names = { ret5: '近 5 日', ret20: '近 20 日' }, keys = Object.keys(names).filter(k => l[k]);
  if (!keys.length) return h('p', { class: 'sub', style: { marginTop: '18px' } }, '行业的近 5 日、近 20 日排名要等缺的那几天行情入库后才有。');
  const say = rows => rows.map(([name, x], i) => [i ? '、' : '', h('span', {}, name + ' ', move(x, 1))]);
  return h('dl', { class: 'pairs' }, keys.flatMap(k => [h('dt', {}, names[k] + '领涨'), h('dd', {}, say(l[k].top)), h('dt', {}, names[k] + '领跌'), h('dd', {}, say(l[k].bottom))]));
}
