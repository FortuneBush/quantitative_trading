#!/bin/bash
# 量化研究台：实时采集 + 界面的常驻进程。scripts/live.sh start | stop | restart | status
# 采集只碰快讯、公告、人气榜和盘面快照，不改行情库。界面在服务器 127.0.0.1:8899，用 SSH 端口转发查看。
set -u
cd "$(dirname "$0")/.." || exit 1
mkdir -p data/live
[[ -f data/proxy.env ]] && source data/proxy.env
export PYTHONPATH="/root/quant/pylib:$PWD" PYTHONWARNINGS=ignore OMP_NUM_THREADS=8
running() { local f="data/live/$1.pid"; [[ -f $f ]] && kill -0 "$(cat "$f")" 2>/dev/null && grep -q "q_platform" "/proc/$(cat "$f")/cmdline"; }
launch() {   # launch <名字> <说明> <参数…>
    local name="$1" label="$2"; shift 2
    if running "$name"; then echo "$label 已在运行"; return; fi
    setsid nohup python3 -m "$@" >> "data/live/$name.log" 2>&1 < /dev/null &
    echo $! > "data/live/$name.pid"; sleep 1.5
    running "$name" && echo "$label 已启动" || { echo "$label 启动失败"; tail -5 "data/live/$name.log"; }
}
halt() { if running "$1"; then kill "$(cat "data/live/$1.pid")"; echo "$2 已停止"; fi; rm -f "data/live/$1.pid"; }
start() { launch live 采集 q_platform.sentiment --cache data/cache live; launch web 界面 q_platform.web --port 8899; }
stop() { halt live 采集; halt web 界面; }
case "${1:-status}" in
start) start ;;
stop) stop ;;
restart) stop; sleep 1; start ;;
status) for x in "live 采集" "web 界面"; do set -- $x; running "$1" && echo "$2 运行中" || echo "$2 没有在运行"; done; cat data/live/heartbeat.json 2>/dev/null; echo ;;
*) echo "用法：$0 start | stop | restart | status"; exit 2 ;;
esac
