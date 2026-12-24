// 明日参考：历史上和今天最像的交易日第二天怎么走（判断）、今天的各项读数、收盘以来的消息、下一个交易日的关注名单，以及这套判断历史上准不准。
// 判断和成绩单由实时采集算好放在 /api/live 的 outlook 里（见 sentiment/outlook.py）；消息只列事实，不参与判断。只是研究参考，不给买卖建议。
import { h, get, sheet, empty, pct, num, chart, base, axisX, axisY, css, dir, move, md } from '../lib.js';
import { pageHead, briefList, newsItem, yearMood } from '../parts.js';

const TONE = { '偏多': 'up', '偏空': 'down', '中性': '' }, WORD = { '偏多': '偏多', '偏空': '偏空', '中性': '看不出倾向' };
const dayName = d => { const t = new Date(d + 'T00:00:00'); return `${t.getMonth() + 1} 月 ${t.getDate()} 日周${'日一二三四五六'[t.getDay()]}`; };
const tv = x => x == null ? '—' : x.toFixed(1).replace('-', '−');
const cells = (tag, items) => items.map(x => h(tag, x?.r ? { class: 'r' } : {}, x?.r ?? x));

export default async function (root, ctx) {
  const [mood, news] = await Promise.all([yearMood(), get('/api/news').catch(() => [])]);
  const head = pageHead('明日参考', '历史上类似的日子第二天怎么走，加上今天的读数和收盘以来的消息。只是研究参考，不是买卖建议。'), body = h('div', { class: 'wrap', style: { paddingTop: '40px' } });
  root.append(head, body);
  let seen;
  const draw = v => {
    const o = v?.outlook, key = o ? [o.quote_time, o.for, o.label, o.available, o.record?.length, o.news?.count, o.record?.[0]?.actual].join(' ') : 'none';
    if (key === seen) return;                                           // 判断和消息都没变：不重画
    seen = key;
    const old = [...body.querySelectorAll('.chart')];
    head.querySelector('p').textContent = !o ? '实时采集还没有算出今天的盘面。' : `为 ${dayName(o.for)}准备，依据 ${dayName(o.made_on)}${o.final ? '收盘' : ` ${o.quote_time.slice(11, 16)} `}的盘面${o.final ? '' : '（盘中是临时的，收盘后才算数）'}。只是研究参考，不是买卖建议。`;
    const fresh = o?.news ? news.filter(n => n.key && n.time >= o.news.since) : [], shown = fresh.length ? fresh.slice(0, 8) : (v?.headlines || []).slice(0, 6);
    body.replaceChildren(h('div', { class: 'grid' },
      sheet('c5', '判断', o?.available ? `${o.estimated ? '按实时报价估算' : '按库里的收盘数据'}` : null, verdict(o)),
      o?.available ? sheet('c7', '相似日的第二天', '个股涨跌幅中位数落在各档的比例', odds(o)) : sheet('c7', '相似日的第二天', null, empty('有了判断才有这张图。')),
      o?.notes ? sheet('c7', '依据', null, briefList([...o.notes, ...(o.news ? [{ label: '消息', text: o.news.text + '消息只列在这里，没有参与判断。' }] : [])])) : null,
      o?.features ? sheet('c5', '今天的读数', '右边是它在过去 250 个交易日里的分位', readings(o)) : null),
      h('div', { class: 'band' }, h('div', { class: 'wrap', style: { paddingBottom: 0 } }, h('div', { class: 'grid' },
        sheet('c7', '消息面', o?.news ? (fresh.length ? `${o.news.since.slice(5, 16)} 以来的重要快讯` : '收盘后还没有重要快讯，下面是稍早的') : null, shown.length ? h('ul', { class: 'feedlist' }, shown.map(n => newsItem(n, { body: false }))) : empty('最近没有重要快讯。'),
          h('p', { style: { margin: '14px 0 0' } }, h('a', { class: 'link', href: '#/news' }, '全部资讯 ›'))),
        h('div', { class: 'c5 stack' }, v?.heating?.length ? sheet('', '反复提到的题材', '近 3 小时', h('div', { class: 'tags' }, v.heating.slice(0, 10).map(x => h('span', { class: 'tag' }, `${x.name} ${x.count}`)))) : null,
          o?.analogs ? sheet('', '最像的几天', '和它们的第二天', h('table', {}, h('tbody', {}, o.analogs.map(x => h('tr', {}, h('td', {}, x.day), h('td', { class: 'r' }, move(x.next))))))) : null)))),
      mood ? watch(mood, o) : null,
      h('div', { class: 'grid' }, o?.study ? sheet('c7', '这套判断准不准', `规则先定好，再从 ${o.study.from.slice(0, 4)} 年起逐日走一遍，每天只用当天以前的数据`, score(o.study), facts(o.study)) : null,
        o?.record ? sheet('c5', '每天记下的判断', '收盘后记一次，第二天行情到了对答案', record(o.record)) : null),
      h('p', { class: 'sub', style: { maxWidth: '62em' } }, '怎么用：这一页说的是"历史上类似情形之后发生了什么"，不是对明天的保证。八成以上的日子看不出倾向，那就是没有可说的；有倾向时也只是比例高一些。它不知道明天会出什么消息，也不针对任何一只股票，买卖由你自己决定。'));
    old.forEach(el => el.chart?.drop());
  };
  if (!ctx.live()) draw(null);
  await ctx.onLive(draw);
}

function verdict(o) {
  if (!o) return empty('服务器上的采集进程启动几分钟后这里就有内容。');
  if (!o.available) return h('div', { class: 'verdict' }, h('b', { class: 'dim' }, '暂时给不出'), h('p', {}, o.reason));
  const s = o.stats;
  return h('div', { class: 'verdict' }, h('b', { class: TONE[o.label] }, WORD[o.label]),
    h('dl', {}, h('dt', {}, '相似日的第二天，过半股票上涨的占'), h('dd', {}, h('b', {}, pct(s.p_up, 0, false)), h('span', { class: 'sub' }, `平时 ${pct(s.base_p, 0, false)}`)),
      h('dt', {}, '个股涨跌幅中位数平均'), h('dd', {}, h('b', { class: dir(s.mean) }, pct(s.mean)), h('span', { class: 'sub' }, `平时 ${pct(s.base_mean)}`))),
    h('p', { class: 'sub' }, `从 ${s.since.slice(0, 4)} 年以来 ${num(s.history)} 个交易日里找出最像的 ${s.k} 天。和平时的差别 t = ${tv(s.t)}，到 ±2 而且上涨的比例差 5 个百分点以上才算有倾向。`));
}
// 相似日的第二天和全部交易日的第二天，各档各占多少
const odds = o => chart(310, () => ({ ...base({ grid: { top: 44 } }), legend: { top: 0, left: 0, icon: 'roundRect', itemWidth: 14, itemHeight: 8, itemGap: 22, textStyle: { color: css('ink-2'), fontSize: 14.5 } },
  tooltip: { ...base().tooltip, axisPointer: { type: 'shadow', shadowStyle: { color: css('shade') } }, valueFormatter: x => pct(x, 0, false) },
  xAxis: { ...axisX(o.bins, { label: { interval: 0, fontSize: 12.5, hideOverlap: false, formatter: s => s.replace(' ~ ', '~') } }), boundaryGap: true }, yAxis: axisY({ axis: { scale: false }, label: { formatter: x => pct(x, 0, false) } }),
  series: [{ name: '最像的那些天', type: 'bar', barGap: '10%', barCategoryGap: '26%', data: o.near, color: css('accent'), itemStyle: { borderRadius: [4, 4, 0, 0] } },
    { name: '全部交易日', type: 'bar', data: o.base, color: css('mid'), itemStyle: { borderRadius: [4, 4, 0, 0], opacity: .55 } }] }));
const readings = o => h('ul', { class: 'readings' }, o.features.map(f => h('li', {}, h('span', {}, f.label, f.key === 'limit_down' ? h('span', { class: 'code' }, '越少越靠右') : null), h('b', {}, f.value),
  h('div', { class: 'track' }, f.pct == null ? null : h('i', { style: { width: Math.max(2, f.pct * 100) + '%', background: 'var(--accent)' } })), h('em', {}, f.pct == null ? '—' : pct(f.pct, 0, false)))));

// 下一个交易日的关注名单（夜里的日报算的）：是"哪里可能热"，不是"该买什么"
function watch(m, o) {
  const list = k => (m.forecast[k] || []).slice(0, 5), top = Math.max(.3, ...['theme', 'industry'].flatMap(k => list(k).map(r => r.p)));
  const rows = k => list(k).length ? h('ul', { class: 'themes' }, list(k).map(r => h('li', {}, h('div', {}, h('b', {}, r.name), r.same?.length ? h('span', { class: 'sub' }, r.same.join('、')) : null),
    h('div', { class: 'track', title: '走强概率 ' + pct(r.p, 0, false) }, h('i', { style: { width: r.p / top * 100 + '%', background: 'var(--accent)' } })), h('div', { class: 'r' }, pct(r.p, 0, false)),
    h('div', { class: 'lead2' }, '当日 ', move(r.ret1, 1), `　${r.leaders.slice(0, 2).map(l => l[1]).join('、')}`)))) : empty('还没有名单。');
  const stale = o && m.for !== o.for ? `这份名单是为 ${md(m.for)} 准备的，今晚数据更新后换成 ${md(o.for)} 的。` : '';
  return h('div', { class: 'grid' }, sheet('c12', '关注方向', [`${md(m.for)} 的名单：模型估计当天涨幅进前 20% 的概率，随机水平是 20%`, h('a', { class: 'meta right', href: '#/market' }, '完整名单和成绩单')],
    h('p', { class: 'lead', style: { marginBottom: '14px', maxWidth: '62em' } }, `是关注名单，不是买入名单。${m.advice || ''}${stale}`),
    h('div', { class: 'grid' }, h('div', { class: 'c6' }, h('h3', { style: { marginTop: 0 } }, '题材'), rows('theme')), h('div', { class: 'c6' }, h('h3', { style: { marginTop: 0 } }, '申万行业'), rows('industry')))));
}

// 历史成绩单：两段时间、三种判断，第二天整体和"开盘到收盘"那一段
function score(s) {
  const segments = [...new Set(s.rows.map(r => r.segment))];
  return h('div', { class: 'scroll' }, h('table', {}, h('thead', {}, h('tr', {}, cells('th', ['', { r: '出现' }, { r: '次日过半上涨' }, { r: '中位数平均' }, { r: 't' }, { r: '开盘后那一段' }, { r: 't' }]))),
    h('tbody', {}, segments.flatMap(name => [h('tr', {}, h('td', { colspan: 7, class: 'dim', style: { paddingTop: '18px' } }, name)),
      ...s.rows.filter(r => r.segment === name).map(r => h('tr', {}, h('td', { class: 'num' }, h('b', { class: TONE[r.label] || '' }, r.label)), h('td', { class: 'r' }, `${num(r.days)} 天`, h('span', { class: 'code' }, pct(r.share, 0, false))),
        h('td', { class: 'r' }, r.up == null ? '—' : pct(r.up, 0, false)), h('td', { class: 'r' }, move(r.mean)), h('td', { class: 'r dim' }, tv(r.t)), h('td', { class: 'r' }, move(r.open_mean)), h('td', { class: 'r dim' }, tv(r.open_t))))]))));
}
// 把最近一段（规则定下之后才看的那段）的结果写成几句话
function facts(s) {
  const last = s.rows.at(-1)?.segment, row = k => s.rows.find(r => r.segment === last && r.label === k), all = row('全部'), out = [];
  for (const k of ['偏空', '偏多']) { const r = row(k); if (!r || !all || !r.days) continue;
    const later = r.open_t != null && Math.abs(r.open_t) >= 2 ? `开盘之后那一段仍然${r.open_mean < all.open_mean ? '偏弱' : '偏强'}（平均 ${pct(r.open_mean)}，全部日子 ${pct(all.open_mean)}）` : `但开盘之后那一段和平时差别不明显（平均 ${pct(r.open_mean)}，全部日子 ${pct(all.open_mean)}）——差别主要在隔夜的跳空里，收盘后才看到判断已经来不及`;
    out.push(`${last}，"${k}"出现 ${r.days} 天：第二天过半股票上涨的占 ${pct(r.up, 0, false)}（全部日子 ${pct(all.up, 0, false)}），${Math.abs(r.t ?? 0) >= 2 ? '差别明显' : '差别在统计上不算明显'}（t = ${tv(r.t)}）；${later}。`); }
  out.push(`规则：每天用 ${s.rules.features.length} 个数描述（${s.rules.features.join('、')}），找最像的 ${s.rules.k} 天，相邻 ${s.rules.gap} 个交易日内只取一天。只试过这一套，没有挑过；成绩算到 ${s.as_of}。`);
  return h('ul', { class: 'rules', style: { marginTop: '16px' } }, out.map(t => h('li', {}, t)));
}
function record(rows) {
  if (!rows.length) return empty('还没有记录。每个交易日收盘后记一次。');
  const result = r => r.actual == null ? h('span', { class: 'dim' }, '待定') : r.label === '中性' ? h('span', { class: 'dim' }, '—') : (r.label === '偏多') === (r.actual > 0) ? '对' : '错';
  return h('div', { class: 'scroll tall' }, h('table', {}, h('thead', {}, h('tr', {}, cells('th', ['目标日', '判断', { r: '相似日上涨占' }, { r: '实际中位数' }, { r: '结果' }]))),
    h('tbody', {}, rows.map(r => h('tr', {}, h('td', { class: 'num' }, md(r.for), r.timely ? null : h('span', { class: 'code' }, '补录')), h('td', { class: 'num' }, h('b', { class: TONE[r.label] || '' }, r.label)), h('td', { class: 'r' }, pct(r.p_up, 0, false)),
      h('td', { class: 'r' }, r.actual == null ? '—' : move(r.actual)), h('td', { class: 'r' }, result(r)))))));
}
