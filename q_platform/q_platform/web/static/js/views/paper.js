import { h, get, post, sheet, empty, stats, table, stock, move, pct, num, dir, md, lineColors, segmented } from '../lib.js';
import { curves, ripple, alertList } from '../parts.js';
import { masthead } from '../scene.js';

export default async function (root, ctx) {
  const accounts = await get('/api/paper');
  const body = h('div', { class: 'wrap' }), a0 = accounts[0], moved = (a0?.positions || []).filter(p => p.pct != null);
  root.append(await masthead('模拟盘', a0 ? `${a0.label}，本金 ${num(a0.capital)} 元，${a0.created_at.slice(0, 10)} 开户` : '', { sky: 'rose', main: moved.length > 2 ? { values: moved.map(p => p.pct), peaked: true, label: i => `${moved[i].name}\n今日 ${pct(moved[i].pct)}` } : null }, moved.length > 2 ? '每座山峰是一只持仓，越高表示今天涨得越多' : null), body);
  const draw = list => { const a = list[0]; if (!a) { body.replaceChildren(empty('还没有模拟账户。')); return; }
    const nav = a.live?.nav ?? a.nav, created = a.created_at.slice(0, 10), after = a.dates.filter(d => d >= created).length;
    body.replaceChildren(stats([['当前估值', num(nav), a.live ? '按实时价' : a.date + ' 收盘'], ['累计', pct(nav / a.capital - 1), null, dir(nav / a.capital - 1)], a.live ? ['今日', pct(nav / a.nav - 1), null, dir(nav / a.nav - 1)] : null, ['现金', num(a.cash)], ['持仓', a.positions.length, '只'], ['累计成本', num(a.cost)], ['下一个信号', md(a.next_signal), '收盘后']]),
      ripple(a.positions),
      h('div', { class: 'grid' },
        sheet('c8', '净值', after ? `开户以后的事前检验已有 ${after} 个交易日` : '开户以后的事前检验还没有数据，目前都是补录', a.dates.length > 1 ? curves(a.dates, a.curves, lineColors, { height: 330 }) : empty('记账满两天后开始画线。')),
        a.plan ? plan(a.plan) : sheet('c4', '调仓信号', null, h('p', { class: 'lead' }, `下一个信号在 ${a.next_signal || '本周最后一个交易日'} 收盘后产生，下个交易日开盘成交。成交前更新数据，这里会列出买卖计划。`), h('table', { style: { marginTop: '14px' } }, h('tbody', {}, a.signals.slice(0, 6).map(s => h('tr', {}, h('td', {}, md(s.signal_date) + ' 信号'), h('td', {}, md(s.exec_date) + ' 成交'), h('td', { class: 'r' }, h('span', { class: 'tag ' + (s.timely ? 'good' : 'warn') }, s.timely ? '事前' : '补录')))))))),
      h('div', { class: 'grid' }, sheet('c12', '持仓', `${a.live ? '实时价约 3 分钟更新一次' : a.date + ' 收盘'}`, holdings(a, nav))),
      h('div', { class: 'grid' }, sheet('c12', '要留意', '持仓和自选股的涨跌停、大幅波动、偏空公告和相关快讯；只列事实', alertList(ctx.live()?.alerts || []))),
      h('div', { class: 'grid' }, sheet('c7', '成交记录', '最近 300 笔', trades(a.trades)), sheet('c5', '策略规则', null, h('p', { class: 'lead' }, a.description), h('ul', { class: 'rules', style: { marginTop: '12px' } }, a.rules.split('；').map(r => h('li', {}, r)))))); };
  root.append(h('div', { class: 'band' }, h('div', { class: 'wrap', style: { paddingBottom: 0 } }, await watchlist(ctx))));
  let first = true;
  if (!ctx.live()) draw(accounts);
  await ctx.onLive(async () => { draw(first ? accounts : await get('/api/paper')); first = false; });
}
const holdings = (a, nav) => table([
  { key: 'name', label: '股票', cell: stock }, { key: 'price', label: '现价', right: true, value: p => p.price ?? p.close, cell: p => num(p.price ?? p.close, 2) },
  { key: 'pct', label: '今日', right: true, cell: p => move(p.pct) }, { key: 'gain', label: '持有收益', right: true, value: p => p.paid ? p.live_value / p.paid - 1 : null, cell: p => move(p.paid ? p.live_value / p.paid - 1 : null) },
  { key: 'shares', label: '股数', right: true, cell: p => num(p.shares) }, { key: 'live_value', label: '市值', right: true, cell: p => num(p.live_value) },
  { key: 'weight', label: '占比', right: true, value: p => p.live_value, cell: p => [h('span', { class: 'bar', style: { width: Math.min(110, p.live_value / nav * 1100) + 'px', marginRight: '9px' } }), pct(p.live_value / nav, 1, false)] },
  { key: 'since', label: '买入日', right: true, cell: p => md(p.since) }, { key: 'due', label: '', fixed: true, cell: p => p.due ? h('span', { class: 'tag warn' }, '待卖') : '' }], a.positions, { sort: ['live_value', 'desc'] });
const SIDE = { buy: '买入', sell: '卖出', add: '加仓', trim: '减仓', delisted: '退市了结' };
const trades = rows => rows.length ? h('div', { class: 'tall' }, table([{ key: 'date', label: '日期', cell: t => md(t.date) }, { key: 'side', label: '方向', cell: t => SIDE[t.side] }, { key: 'name', label: '股票', cell: stock },
  { key: 'shares', label: '股数', right: true, cell: t => num(t.shares) }, { key: 'price', label: '价格', right: true, cell: t => num(t.price, 2) }, { key: 'amount', label: '金额', right: true, cell: t => num(t.amount) }, { key: 'cost', label: '费用', right: true, cell: t => num(t.cost, 2) }], rows)) : empty('还没有成交。');
const plan = p => sheet('c4', `${md(p.exec_date)} 开盘计划`, `按 ${md(p.signal_date)} 信号`, h('p', { class: 'soft', style: { margin: '0 0 8px' } }, `继续持有 ${p.hold.length} 只`),
  h('h3', {}, `卖出 ${p.sell.length} 只`), p.sell.length ? h('p', { style: { margin: '0 0 10px' } }, p.sell.map(s => s.name).join('、')) : empty('无'),
  h('h3', {}, `买入 ${p.buy.length} 只`), table([{ key: 'name', label: '股票', cell: stock }, { key: 'close', label: '收盘', right: true, cell: b => num(b.close, 2) }, { key: 'shares', label: '估算股数', right: true, cell: b => num(b.shares) }], p.buy));
async function watchlist(ctx) {
  let items = await get('/api/watchlist');
  const list = h('div'), hint = h('p', { class: 'sub', role: 'status', style: { margin: '8px 0 0' } }), box = h('ul', { hidden: true });
  const change = async (action, symbol) => { try { items = await post('/api/watchlist', { action, symbol }); hint.textContent = action === 'add' ? '已加入，下一轮采集（约 3 分钟）开始跟踪它的行情、快讯和公告。' : '已移除。'; draw(); } catch (e) { hint.textContent = '没有保存：' + e.message; } };
  const draw = () => { const live = Object.fromEntries((ctx.live()?.watch || []).map(w => [w.symbol, w]));
    list.replaceChildren(items.length ? table([{ key: 'name', label: '股票', cell: stock }, { key: 'price', label: '现价', right: true, value: s => live[s.symbol]?.price, cell: s => num(live[s.symbol]?.price, 2) }, { key: 'pct', label: '今日', right: true, value: s => live[s.symbol]?.pct, cell: s => move(live[s.symbol]?.pct) },
      { key: 'notice', label: '最近公告', fixed: true, cell: s => live[s.symbol]?.notices?.[0] ? md(live[s.symbol].notices[0].time) + ' ' + live[s.symbol].notices[0].title : '—' }, { key: 'x', label: '', fixed: true, right: true, cell: s => h('button', { class: 'link', type: 'button', 'aria-label': '移除 ' + s.name, onclick: () => change('remove', s.symbol) }, '移除') }], items) : empty('还没有自选股。加入你实际持有或想关注的股票，它们的异动、快讯和公告会一起提醒。')); };
  let timer; const input = h('input', { type: 'text', placeholder: '输入代码或名称添加', 'aria-label': '添加自选股', oninput: () => { clearTimeout(timer); timer = setTimeout(async () => { const q = input.value.trim(); const hits = q ? await get('/api/search?q=' + encodeURIComponent(q)) : [];
    box.hidden = !hits.length; box.replaceChildren(...hits.map(s => h('li', {}, h('button', { type: 'button', onclick: () => { box.hidden = true; input.value = ''; change('add', s.symbol); } }, stock(s))))); }, 180); }, onkeydown: e => { if (e.key === 'Escape') box.hidden = true; if (e.key === 'Enter') box.querySelector('button')?.click(); } });
  draw(); ctx.onLive(draw);
  return sheet('c12', '自选股', h('div', { class: 'suggest right' }, input, box), list, hint);
}
