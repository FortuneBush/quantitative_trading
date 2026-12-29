import { h, get, post, sheet, empty, table, num, md, clock, segmented } from '../lib.js';
import { pageHead } from '../parts.js';
const span = s => s == null ? '' : s < 90 ? s + ' 秒' : s < 5400 ? Math.round(s / 60) + ' 分钟' : (s / 3600).toFixed(1) + ' 小时', size = b => b > 1e9 ? (b / 1e9).toFixed(2) + ' GB' : (b / 1e6).toFixed(1) + ' MB';
const STATE = { ok: '完成', partial: '部分完成', failed: '失败', denied: '被数据源拒绝', running: '进行中' };
// 自动更新：状态对应的圆点样式、可选的检查间隔（分钟）
const DOT = { idle: 'ok', running: 'running', waiting: 'running', partial: 'partial', failed: 'failed', blocked: 'failed', down: 'failed', off: 'off' }, PACES = [15, 30, 60, 120];
const every = m => m % 60 ? m + ' 分钟' : m / 60 + ' 小时';
const when = (s, today) => s.slice(0, 10) === today ? clock(s) : md(s) + ' ' + clock(s);

export default async function (root) {
  let [s, a] = await Promise.all([get('/api/system'), get('/api/auto')]);
  const left = h('div', { class: 'c5 stack' }), hint = h('p', { class: 'sub', role: 'status', style: { margin: '10px 0 0' } });
  const change = async pace => {
    try { a = await post('/api/auto', pace === 'off' ? { enabled: false, minutes: a.minutes } : { enabled: true, minutes: pace }); hint.textContent = pace === 'off' ? '已关闭。已经在跑的更新会跑完。' : `已保存，每 ${every(pace)}检查一次。`; }
    catch (e) { hint.textContent = '没有保存：' + e.message; }
    draw();
  };
  const draw = () => left.replaceChildren(...[automatic(a, change, hint), progress(s.update), guarded(s.guard)].filter(Boolean));
  draw();
  root.append(pageHead('数据与系统', '采集、清洗和计算都在服务器上完成'),
    h('div', { class: 'wrap', style: { paddingTop: '34px' } }, h('div', { class: 'grid' }, left,
      h('div', { class: 'c7 stack' },
        sheet('', '数据覆盖', null, table([{ key: 'label', label: '数据', cell: r => [r.label, r.note ? h('div', { class: 'sub' }, r.note) : null] }, { key: 'count', label: '数量', right: true, cell: r => `${num(r.count)} ${r.unit}` }, { key: 'first', label: '最早', right: true, cell: r => (r.first || '—').slice(0, 10) }, { key: 'last', label: '最新', right: true, cell: r => (r.last || '—').slice(0, 10) }], s.coverage)),
        sheet('', '实时来源', s.live_at ? '更新于 ' + s.live_at.slice(5, 16) : null, Object.keys(s.sources).length ? h('dl', { class: 'kv' }, Object.entries(s.sources).flatMap(([k, v]) => [h('dt', {}, k), h('dd', {}, h('span', { class: 'tag ' + (v.includes('失败') ? 'warn' : 'good') }, / 失败/.test(v) ? '失败' : v.includes('失败') ? '部分' : '正常'), '　', h('span', { class: 'sub' }, v.replace(/ 正常| 失败/, ' ')))])) : empty('实时采集没有启动。'))),
    sheet('c5', '存储', null, h('table', {}, h('tbody', {}, s.files.map(f => h('tr', {}, h('td', {}, f.label, h('span', { class: 'code' }, f.name)), h('td', { class: 'r' }, size(f.bytes))))))),
      sheet('c7', '常用操作', '在服务器的 /root/quant/q_platform 下运行', h('span', { class: 'sub' }, '手动更新行情（自动更新关着时用；之后模拟盘自动记账，生成情绪日报）'), h('pre', {}, 'nohup scripts/daily_update.sh > data/logs/nohup.out 2>&1 &'), h('span', { class: 'sub' }, '重跑全部回测'), h('pre', {}, 'python -m q_platform.strategy --cache data/cache run --all'), h('span', { class: 'sub' }, '重启实时采集、自动更新和本界面'), h('pre', {}, 'scripts/live.sh restart')))));
  // 每半分钟看一次进度；离开这一页就停
  const timer = setInterval(async () => { if (!root.isConnected) return clearInterval(timer); try { [s, a] = await Promise.all([get('/api/system'), get('/api/auto')]); draw(); } catch { /* 下一轮再试 */ } }, 30000);
}

function automatic(a, change, hint) {
  const today = (a.checked || '').slice(0, 10), paces = [...new Set([...PACES, a.minutes])].sort((x, y) => x - y);
  const times = a.started ? when(a.started, today) + ' 开始，进度见下面' : [a.checked ? '上次检查 ' + when(a.checked, today) : null, a.next ? '下次 ' + when(a.next, today) : null].filter(Boolean).join('，');
  return sheet('', '自动更新', a.enabled ? `每 ${every(a.minutes)}检查一次` : '已关闭',
    h('ol', { class: 'steps now' }, h('li', { class: DOT[a.state] || 'running' }, h('i'), h('div', {}, h('b', {}, a.message), times ? h('div', { class: 'sub' }, times) : null))),
    h('div', { class: 'pace' }, h('span', { class: 'sub' }, '检查间隔'), segmented([['off', '关闭'], ...paces.map(m => [m, every(m)])], a.enabled ? a.minutes : 'off', change)), hint,
    h('p', { class: 'sub', style: { margin: '14px 0 0', maxWidth: '34em' } }, '按这个间隔去问数据源；新一个交易日的行情发布了（一般在 18:00 以后）才开始更新，一个交易日只更新一次。日线和清洗库到了就算更新完；后面的步骤没成功的，隔一阵只重试那几步。'),
    a.history.length ? [h('h3', { style: { marginTop: '30px' } }, '最近几次更新'), table([{ key: 'target', label: '交易日', fixed: true, cell: x => md(x.target) }, { key: 'finished', label: '结束', fixed: true, right: true, cell: x => md(x.finished) + ' ' + clock(x.finished) },
      { key: 'seconds', label: '用时', fixed: true, right: true, cell: x => span(x.seconds) }, { key: 'complete', label: '', fixed: true, right: true, cell: x => [h('span', { class: 'tag ' + (x.complete && !x.failed ? 'good' : 'warn') }, x.denied ? '被数据源拒绝' : !x.complete ? '没有完成' : x.failed ? '有几步没成功' : x.only ? '补上了' : '完成'),
        x.complete && x.failed ? h('div', { class: 'sub', style: { whiteSpace: 'normal' } }, x.failed) : x.only ? h('div', { class: 'sub', style: { whiteSpace: 'normal' } }, '只重试 ' + x.only) : null] }], [...a.history].reverse())] : null);
}
// 常驻进程互相守着（q_platform/guard.py）：谁不在了，别的进程把它拉起来，这里列出最近几次
const guarded = list => list?.length ? sheet('', '进程守护', '进程不在了，另外两个会把它重新启动', h('ul', { class: 'rules' }, [...list].reverse().map(e => h('li', {}, `${md(e.at)} ${clock(e.at)}　${(e.gone || []).join('、')}不在了，由${e.by}进程重新启动`)))) : null;
const progress = u => sheet('', '行情更新', u ? `目标日 ${u.target}，${u.running ? '还在进行' : '已结束'}` : null, u ? h('ol', { class: 'steps' }, u.steps.map(x => h('li', { class: x.state === 'denied' ? 'failed' : x.state }, h('i'), h('div', {}, h('b', {}, x.label), x.progress != null ? h('div', { class: 'progress', title: Math.round(x.progress * 100) + '%' }, h('i', { style: { width: x.progress * 100 + '%' } })) : null),
  h('span', { class: 'sub' }, x.progress != null ? Math.round(x.progress * 100) + '%' : [STATE[x.state], span(x.seconds)].filter(Boolean).join('，'))))) : empty('没有更新记录。'));
