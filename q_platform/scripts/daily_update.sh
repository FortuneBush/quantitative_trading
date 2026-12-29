#!/bin/bash
# 收盘后数据更新（在 8x-5090 服务器上，由 q_platform.auto 在数据发布后自动运行，也可以手动运行）：沪深行情 / 指数 / ST → 清洗 → 模拟盘记账 → 北交所和 ETF → 再清洗 → 报告；
# 上次周度步骤做完之后满 5 个交易日（或 WEEKLY=1）再加估值、财报、分红、股池复核和因子评估。
#
#   scripts/daily_update.sh                # 目标日 = 最近一个已收盘（上海时间 15:30 之后）的交易日
#   scripts/daily_update.sh 2026-12-15     # 指定目标日
#   WEEKLY=1 scripts/daily_update.sh       # 强制跑周度步骤；WEEKLY=0 这次不跑
#   ONLY="paper universe" scripts/daily_update.sh 2026-12-28   # 只重跑这几步（自动更新重试没成功的步骤时用），结果并进原来的摘要
#
# 每一步失败只记录，不中断后面的步骤；同一目标日已经更新完会直接退出（FORCE=1 重跑）。
# "更新完"看核心数据：行情、指数、ST 与成分快照、清洗这几步都成功、清洗库到了目标日就算（q_platform/auto/updater.py 的 judge）；
# 其余步骤（含 baostock 补充）没成功记在摘要的 failed 里。
# 日志：data/logs/daily-<目标日>.log；结果摘要：data/logs/status-<目标日>.json

set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="/root/quant/pylib:$ROOT"
export PYTHONWARNINGS=ignore
# 代理地址属于内网配置，不入库：写在 data/proxy.env（data/ 不入 git），例如
#   export http_proxy=http://<代理主机>:<端口>
#   export https_proxy=$http_proxy
if [[ -f data/proxy.env ]]; then
    source data/proxy.env
fi
PY=python3
DB=data/market.db
mkdir -p data/logs data/factors

# 同一时间只允许一个更新在跑（SQLite 只能有一个写入者）
exec 9>"data/logs/daily_update.lock"
if ! flock -n 9; then
    echo "另一个 daily_update 正在运行，退出" >&2
    exit 3
fi

TARGET="${1:-$($PY - <<'EOF'
import sqlite3
from datetime import datetime
from q_platform.data.reference import SHANGHAI, trading_days
now = datetime.now(SHANGHAI)
today, clock = now.date().isoformat(), now.strftime("%H:%M")
days = [d for d in trading_days(sqlite3.connect("file:data/market.db?mode=ro", uri=True))
        if d < today or (d == today and clock >= "15:30")]
print(days[-1])
EOF
)}"
if [[ ! "$TARGET" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    echo "无法确定目标交易日: $TARGET" >&2
    exit 1
fi
LOG="data/logs/daily-$TARGET.log"
STATUS="data/logs/status-$TARGET.json"
# 只重跑几步时：重跑了名单要接着补漏，重跑了补漏（或 baostock 补充、分红等）后面的再次清洗和质量报告也要跟着重跑；重跑了题材或快讯，情绪日报也要
ONLY="${ONLY:-}"
if [[ -n "$ONLY" ]]; then
    [[ " $ONLY " == *" universe "* && " $ONLY " != *" market "* ]] && ONLY="$ONLY market"          # 名单换了，按新名单补漏
    [[ " $ONLY " =~ \ (baostock|universe|market|dividends|delisted|corrections)\  ]] && ONLY="$ONLY clean_rest report"
    [[ " $ONLY " =~ \ (themes|news)\  ]] && ONLY="$ONLY sentiment"
fi
if [[ -z "$ONLY" && -f "$STATUS" && "${FORCE:-0}" != "1" ]] && grep -q '"complete": true' "$STATUS"; then
    echo "$TARGET 已经更新过（$STATUS），FORCE=1 可重跑"
    exit 0
fi
# 周度步骤不看星期几（更新不一定赶在周五）：上次做完之后满 5 个交易日、或从没做过就跑，见 q_platform/data/weekly.py
WEEKLY="${WEEKLY:-$($PY -m q_platform.data.weekly due --db "$DB" "$TARGET" 2>>"$LOG" || echo 0)}"

now() { date -u -d '+8 hour' '+%F %T'; }   # 上海时间（服务器没有时区数据，不能用 TZ=Asia/Shanghai）

declare -A RESULT
STEPS=()
STOPPED=""                                  # 行情这一步被数据源拒绝了：后面的步骤都不做
step() {   # step <名字> <命令…>：运行一步，记录耗时和退出码。给了 ONLY 时不在里面的跳过
    local name="$1"; shift
    if [[ -n "$ONLY" && " $ONLY " != *" $name "* ]]; then return 0; fi
    if [[ -n "$STOPPED" ]]; then return 0; fi
    STEPS+=("$name")
    local t0=$(date +%s)
    echo "[$(now)] ▶ $name" | tee -a "$LOG"
    "$@" >>"$LOG" 2>&1
    local code=$?
    RESULT[$name]="$code $(( $(date +%s) - t0 ))"
    echo "[$(now)] ◀ $name 退出码 $code，用时 $(( $(date +%s) - t0 ))s" | tee -a "$LOG"
    return 0
}

echo "== 每日更新 目标日 $TARGET（周度步骤: $WEEKLY）${ONLY:+ 只重跑: $ONLY}" | tee -a "$LOG"

# 1. 沪深股票日线、复权因子、逐日 ST：baostock 快速通道；对不上的整只留给第 5 步的新浪通道
# 只开一个连接（原来 3 个并发、约 15 分钟，现在大约慢三倍）：2026-12-29 这台服务器被 baostock 列进了黑名单，
# 原因对方没有说明，并发连接是最可能的一条，所以先收敛到最保守的用法。FAST_WORKERS=3 可以改回去
step fast $PY -m q_platform.data.fast_bars --db "$DB" --end "$TARGET" --workers "${FAST_WORKERS:-1}"
# 退出码 4：baostock 明确拒绝了这台机器（黑名单）。这一天的行情只取到一部分，不在半天的行情上清洗、记账、算情绪；
# 重试也没有用，到此为止，写下结果等人处理（自动更新会隔一阵再问一次数据源，放行了就接着跑）
if [[ -n "${RESULT[fast]:-}" && "${RESULT[fast]%% *}" == 4 ]]; then
    STOPPED=1
    echo "[$(now)] baostock 拒绝访问，这次更新到此为止，后面的步骤都没有做" | tee -a "$LOG"
fi

# 2. 宽基指数日线、当天 ST 名单（含北交所）与中证指数成分快照
step index $PY -m q_platform.data.index_bars --db "$DB" --end "$TARGET"
step snapshot $PY -m q_platform.data.reference --db "$DB" snapshot

# 3. baostock：快速通道没覆盖到的逐日 ST、新退市股票、指数成分历史（都是续查）
step baostock $PY -m q_platform.data.reference --db "$DB" history --end "$TARGET"

# 4. 清洗。到这里策略和模拟盘需要的数据就齐了
step clean $PY -m q_platform.clean build
[[ -z "$ONLY" && -z "$STOPPED" ]] && touch "data/logs/core-ready-$TARGET"
# 模拟盘：补信号、记账、写报告（没有开户时什么也不做）
step paper $PY -m q_platform.paper update
# 情绪与题材：题材成分快照、快讯，验证到期预测，生成日报 data/sentiment/<目标日>.md
step themes $PY -m q_platform.sentiment themes
step news $PY -m q_platform.sentiment news
step sentiment $PY -m q_platform.sentiment report

# 5. 其余：ETF、北交所、新股、第 1 步跳过的股票（新浪，50 次/分钟限速）；周度加估值和财报。之后再增量清洗一次
# 证券名单只在全部校验通过后才替换 CSV；北交所网站经常要重试很久，所以放在核心数据之后
step universe $PY scripts/refresh_stock_universe.py --output data/stocks_current.csv
EXTRA=(--no-valuation); [[ "$WEEKLY" == 1 ]] && EXTRA=(--financial-refresh)
step market $PY -m q_platform.data.backfill --db "$DB" --universe data/stocks_current.csv \
    --incremental --end "$TARGET" --workers 12 --passes 3 "${EXTRA[@]}"
# 周度：分红送转（刷新最近 6 个报告期）；新退市而又没有财报的股票；会计差错更正公告
if [[ "$WEEKLY" == 1 ]]; then
    step dividends $PY -m q_platform.data.dividends --db "$DB"
    step delisted $PY -m q_platform.data.delisted --db "$DB"
    step corrections $PY -m q_platform.data.corrections --db "$DB"
fi
step clean_rest $PY -m q_platform.clean build
step report bash -c "$PY -m q_platform.clean report > data/logs/clean_report-$TARGET.txt"

# 6. 周度：股池复核、因子评估
if [[ "$WEEKLY" == 1 ]]; then
    step pool bash -c "$PY scripts/check_pool.py > data/logs/pool_check-$TARGET.txt"
    step factors $PY -m q_platform.factors eval --start 2015-01-01 --freq W \
        --boards SH_MAIN,SZ_MAIN,CHINEXT,STAR --out data/factors/latest.md --checkpoint ""
    # 估值 / 财报刷新（market 这一步）没有失败才记下"做过了"；失败的话下次更新再跑一遍周度步骤
    if [[ -n "${RESULT[market]:-}" && "${RESULT[market]%% *}" =~ ^[02]$ ]]; then
        $PY -m q_platform.data.weekly done "$TARGET" 2>&1 | tee -a "$LOG"
    fi
fi

# 结果摘要
$PY - "$TARGET" "$STATUS" "$WEEKLY" "$(for s in ${STEPS[@]+"${STEPS[@]}"}; do echo "$s ${RESULT[$s]}"; done)" "$ONLY" <<'EOF' | tee -a "$LOG"
import json, sqlite3, sys
from datetime import datetime
from q_platform.auto.updater import judge
from q_platform.data.reference import SHANGHAI
target, path, weekly, lines, only = sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4], sys.argv[5].split()
steps = {}
if only:                                    # 只重跑了几步：其余步骤沿用上一次的结果
    try:
        steps = dict(json.load(open(path)).get("steps") or {})
    except (OSError, ValueError):
        steps = {}
for line in lines.strip().splitlines():
    name, code, seconds = line.split()
    steps[name] = {"exit": int(code), "seconds": int(seconds)}
raw = sqlite3.connect("file:data/market.db?mode=ro", uri=True)
jobs = dict(raw.execute("SELECT status, COUNT(*) FROM backfill_jobs WHERE target = ? GROUP BY status", (target,)).fetchall())
stocks_at_target = raw.execute(
    "SELECT COUNT(*) FROM daily_bars b JOIN instruments i USING (symbol) WHERE i.asset_type = 'stock' AND b.trade_date = ?",
    (target,)).fetchone()[0]
clean = sqlite3.connect("file:data/clean.db?mode=ro", uri=True)
clean_last = clean.execute("SELECT MAX(trade_date) FROM daily").fetchone()[0]
# 退出码 2 = 部分失败（少数证券或指数没取到，停牌、新股、网络抖动等），记下来但不算失败。
# complete：核心几步（行情、指数、快照、清洗）都过了、清洗库到了目标日；failed：没成功的步骤，自动更新之后只重试它们
status = {
    "target": target, "finished_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"), "weekly": weekly,
    "steps": steps, "partial": [name for name, s in steps.items() if s["exit"] == 2], "backfill_jobs": jobs, "stocks_with_bar_on_target": stocks_at_target,
    "clean_last_date": clean_last,
}
status["complete"], status["failed"] = judge(status)
with open(path, "w") as f:
    json.dump(status, f, ensure_ascii=False, indent=2)
print(json.dumps(status, ensure_ascii=False, indent=2))
EOF
