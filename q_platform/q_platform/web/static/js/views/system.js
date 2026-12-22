import { h, get, sheet, empty, table, num } from '../lib.js';
import { masthead } from '../scene.js';
const span = s => s == null ? '' : s < 90 ? s + ' 秒' : s < 5400 ? Math.round(s / 60) + ' 分钟' : (s / 3600).toFixed(1) + ' 小时', size = b => b > 1e9 ? (b / 1e9).toFixed(2) + ' GB' : (b / 1e6).toFixed(1) + ' MB';
const STATE = { ok: '完成', partial: '部分完成', failed: '失败', running: '进行中' };

export default async function (root) {
  const s = await get('/api/system'), u = s.update;
  const kinds = s.coverage.filter(r => r.count > 0);
  root.append(await masthead('数据与系统', '采集、清洗和计算都在服务器上完成', { sky: 'night', main: kinds.length > 2 ? { values: kinds.map(r => Math.log10(r.count)), peaked: true, label: i => `${kinds[i].label}\n${num(kinds[i].count)} ${kinds[i].unit}` } : null }, kinds.length > 2 ? '每座山峰是一类数据，越高数量越多（按数量级）' : null),
    h('div', { class: 'wrap', style: { paddingTop: '34px' } }, h('div', { class: 'grid' },
      sheet('c5', '行情更新', u ? `目标日 ${u.target}，${u.running ? '还在进行' : '已结束'}` : null, u ? h('ol', { class: 'steps' }, u.steps.map(x => h('li', { class: x.state }, h('i'), h('div', {}, h('b', {}, x.label), x.progress != null ? h('div', { class: 'progress', title: Math.round(x.progress * 100) + '%' }, h('i', { style: { width: x.progress * 100 + '%' } })) : null),
        h('span', { class: 'sub' }, x.progress != null ? Math.round(x.progress * 100) + '%' : [STATE[x.state], span(x.seconds)].filter(Boolean).join('，'))))) : empty('没有更新记录。')),
      h('div', { class: 'c7 stack' },
        sheet('', '数据覆盖', null, table([{ key: 'label', label: '数据', cell: r => [r.label, r.note ? h('div', { class: 'sub' }, r.note) : null] }, { key: 'count', label: '数量', right: true, cell: r => `${num(r.count)} ${r.unit}` }, { key: 'first', label: '最早', right: true, cell: r => (r.first || '—').slice(0, 10) }, { key: 'last', label: '最新', right: true, cell: r => (r.last || '—').slice(0, 10) }], s.coverage)),
        sheet('', '实时来源', s.live_at ? '更新于 ' + s.live_at.slice(5, 16) : null, Object.keys(s.sources).length ? h('dl', { class: 'kv' }, Object.entries(s.sources).flatMap(([k, v]) => [h('dt', {}, k), h('dd', {}, h('span', { class: 'tag ' + (v.includes('失败') ? 'warn' : 'good') }, / 失败/.test(v) ? '失败' : v.includes('失败') ? '部分' : '正常'), '　', h('span', { class: 'sub' }, v.replace(/ 正常| 失败/, ' ')))])) : empty('实时采集没有启动。'))),
    sheet('c5', '存储', null, h('table', {}, h('tbody', {}, s.files.map(f => h('tr', {}, h('td', {}, f.label, h('span', { class: 'code' }, f.name)), h('td', { class: 'r' }, size(f.bytes))))))),
      sheet('c7', '常用操作', '在服务器的 /root/quant/q_platform 下运行', h('span', { class: 'sub' }, '更新行情（之后模拟盘自动记账，生成情绪日报）'), h('pre', {}, 'nohup scripts/daily_update.sh > data/logs/nohup.out 2>&1 &'), h('span', { class: 'sub' }, '重跑全部回测'), h('pre', {}, 'python -m q_platform.strategy --cache data/cache run --all'), h('span', { class: 'sub' }, '重启实时采集和本界面'), h('pre', {}, 'scripts/live.sh restart')))));
}
