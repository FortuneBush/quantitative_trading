#!/bin/bash
# 量化研究台：实时采集 + 界面 + 自动更新的常驻进程。scripts/live.sh start | stop | restart | status
# 采集只碰快讯、公告、人气榜和盘面快照，不改行情库。界面在服务器 127.0.0.1:8899，用 SSH 端口转发查看。
# 自动更新隔一段时间检查一次，数据源发布了新交易日的行情就运行 scripts/daily_update.sh；开关和间隔在界面"数据与系统"页，
# 或 python3 -m q_platform.auto set --off | --on | --minutes 60。stop 只停检查，不打断已经在跑的更新。
# 三个进程互相守着（q_platform/guard.py）：谁不在了，另外两个会在一两分钟内用 start 把它拉起来。
# stop 会留下 data/live/stopped 标记，表示是人停的，谁也不要拉；start 时去掉。容器重启后三个都没了，要手动 start。
set -u
cd "$(dirname "$0")/.." || exit 1
mkdir -p data/live
[[ -f data/proxy.env ]] && source data/proxy.env
export PYTHONPATH="/root/quant/pylib:$PWD" PYTHONWARNINGS=ignore OMP_NUM_THREADS=8
running() { local f="data/live/$1.pid"; [[ -f $f ]] && kill -0 "$(cat "$f")" 2>/dev/null && grep -q "q_platform" "/proc/$(cat "$f")/cmdline"; }
launch() {   # launch <名字> <说明> <参数…>
    local name="$1" label="$2"; shift 2
    if running "$name"; then echo "$label 已在运行"; return; fi
    setsid nohup python3 -m "$@" >> "data/live/$name.log" 2>&1 < /dev/null 8>&- &      # 8>&-：别把下面排队用的锁带进常驻进程
    echo $! > "data/live/$name.pid"; sleep 1.5
    running "$name" && echo "$label 已启动" || { echo "$label 启动失败"; tail -5 "data/live/$name.log"; }
}
halt() { if running "$1"; then kill "$(cat "data/live/$1.pid")"; echo "$2 已停止"; fi; rm -f "data/live/$1.pid"; }
start() {
    exec 8>"data/live/.start.lock"; flock 8          # 人和守护可能同时来启动：排队，后来的会看到"已在运行"，不会起两份
    rm -f data/live/stopped
    launch live 采集 q_platform.sentiment --cache data/cache live; launch web 界面 q_platform.web --port 8899; launch auto 自动更新 q_platform.auto run
}
stop() { touch data/live/stopped; halt live 采集; halt web 界面; halt auto 自动更新; }
case "${1:-status}" in
start) start ;;
stop) stop ;;
restart) stop; sleep 1; start ;;
status) for x in "live 采集" "web 界面" "auto 自动更新"; do set -- $x; running "$1" && echo "$2 运行中" || echo "$2 没有在运行"; done; cat data/live/heartbeat.json 2>/dev/null; echo; python3 -m q_platform.guard | tail -n +2; python3 -m q_platform.auto status ;;
*) echo "用法：$0 start | stop | restart | status"; exit 2 ;;
esac
