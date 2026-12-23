"""补齐时点数据后的股池复核（在服务器上运行，daily_update.sh 的周度步骤会调用）。

    python3 scripts/check_pool.py > data/logs/pool_check-<目标日>.txt     # 在 q_platform 目录下，读 data/clean.db
"""
import pandas as pd

from q_platform.universe import PoolData, PoolSpec, build_pool, rebalance_dates, survivorship
from q_platform.universe.pool import csi1000_proxy

pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 30)

with PoolData("data/clean.db") as data:
    day = data.last_date
    print("== 1. {} 各类股池".format(day))
    for spec in [PoolSpec(), PoolSpec(base="000016"), PoolSpec(base="000300"), PoolSpec(base="000905"),
                 PoolSpec(base="000852"), PoolSpec(rank_by="turnover", top=1000), PoolSpec(base="csi1000_proxy")]:
        pool = build_pool(data, spec, [day])
        row = pool.diagnostics.iloc[0].to_dict()
        print("  {:<36} {}".format(spec.describe()[:36], {k: v for k, v in row.items() if k != "trade_date" and v}))
        for note in pool.notes:
            print("     注意:", note)
    print("== 2. 历史指数股池（时点成分）")
    for code in ["000300", "000905"]:
        dates = rebalance_dates(data.calendar, "2010-06-01", day, "M")
        pool = build_pool(data, PoolSpec(base=code), dates)
        d = pool.diagnostics
        print("  {} 月度 {} 期：成分平均 {:.0f}，无行情 {}（股票×期），停牌 {:.1f}，ST {:.1f}，最终 {:.0f}".format(
            code, len(d), d.base.mean(), int(d.no_data.sum()), d.suspended.mean(), d.st.mean(), d.final.mean()))
    print("== 3. 中证1000 近似 vs 真实（{}）".format(day))
    proxy, notes = csi1000_proxy(data, [day])
    actual = data.index_members("000852", [day])[day]
    print("  重合 {}/{}（{:.1%}）；{}".format(len(proxy[day] & actual), len(actual), len(proxy[day] & actual) / len(actual), notes or "用了时点中证800"))
    print("== 4. 每周全 A 股池的 ST 状态来源（2010 起）")
    dates = rebalance_dates(data.calendar, "2010-01-01", day, "W")
    pool = build_pool(data, PoolSpec(), dates)
    d = pool.diagnostics.assign(y=lambda x: x.trade_date.str[:4]).groupby("y")[["base", "suspended", "st", "st_unknown", "final"]].mean().round(0)
    print(d.to_string())
    print("== 5. 幸存者偏差")
    years = [x for x in rebalance_dates(data.calendar, "2010-01-01", day, "M") if x[5:7] == "12"]
    print(survivorship(data, years).to_string(index=False, formatters={"missing_share": "{:.1%}".format}))
