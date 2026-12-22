#!/bin/bash
# 实时情绪看板的常驻采集：scripts/live.sh start | stop | status
# 只采快讯、公告、人气榜和盘面快照，不改行情库。看板在服务器 127.0.0.1:8899，用 SSH 端口转发查看。
set -u
cd "$(dirname "$0")/.." || exit 1
PID=data/live/live.pid
running() { [[ -f $PID ]] && kill -0 "$(cat $PID)" 2>/dev/null && grep -q "q_platform.sentiment" "/proc/$(cat $PID)/cmdline"; }
case "${1:-status}" in
start)
    if running; then echo "已在运行（进程 $(cat $PID)）"; exit 0; fi
    mkdir -p data/live
    [[ -f data/proxy.env ]] && source data/proxy.env
    export PYTHONPATH="/root/quant/pylib:$PWD" PYTHONWARNINGS=ignore OMP_NUM_THREADS=8
    setsid nohup python3 -m q_platform.sentiment --cache data/cache live >> data/live/live.log 2>&1 < /dev/null &
    echo $! > $PID
    sleep 2; running && echo "已启动（进程 $(cat $PID)），日志 data/live/live.log" || { echo "启动失败"; tail -5 data/live/live.log; exit 1; } ;;
stop) if running; then kill "$(cat $PID)"; rm -f $PID; echo "已停止"; else echo "没有在运行"; fi ;;
status) if running; then echo "运行中（进程 $(cat $PID)）"; cat data/live/heartbeat.json 2>/dev/null; echo; else echo "没有在运行"; fi ;;
*) echo "用法：$0 start | stop | status"; exit 2 ;;
esac
