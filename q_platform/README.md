# A 股量化历史数据（AkShare / Tushare + SQLite）

这个项目把日线量价、后复权因子、估值、财务报表和交易日历落到本地 SQLite。首次运行按全市场初始化，后续运行会读取数据库中每个标的的最新交易日，从下一天开始拉取日线并幂等更新；中途失败的标的会记录在结果中，下一次可以继续执行。

## 安装

```bash
python -m pip install -e .
# 如果使用 Tushare：
python -m pip install -e '.[tushare]'
```

## 首次初始化

续传已经中断的全市场下载时，使用交易所核对过的当期股票清单和一个固定的已收盘日期。下面是本次下载的参数；后台服务正在运行时不要重复启动：

```bash
.venv/bin/python scripts/refresh_stock_universe.py --direct
.venv/bin/python -m q_platform.data.backfill --end 2026-12-03 --direct
```

本次服务名是 `q-platform-backfill-20261203`，日志在 `data/backfill-20261203.log`。用下面的只读查询看实际进度，每项代表一只股票的一类数据（ETF 只取日线）：

```bash
sqlite3 -readonly -header -column data/market.db \
  "SELECT stage,status,count(*) AS jobs FROM backfill_jobs WHERE target='2026-12-03' GROUP BY stage,status;"
```

`ok` 表示已写入并通过该类数据的校验；`stale` 表示日线末日早于截止日，可能涉及停牌；`failed` 的原因在 `detail` 列。程序分三轮尝试，重启同一快照时跳过已完成项。估值只保留来源实际发布的日期；财报用于回测时，应按公告日筛选，公告日缺失的数据不能当作当时已知。

常规采集入口：

```bash
python -m q_platform.data --db data/market.db --source akshare --start-date 2010-01-01 --rpm 50
```

令牌桶容量默认为 1，持续速率为 50 RPM，即请求间隔约 1.2 秒。一次初始化中所有数据源请求共享同一个桶；重试也会重新计入 RPM。AkShare、Tushare 的接口返回完整历史时，程序会使用 SQLite 主键进行 upsert，因此可以安全重跑。

Tushare 需要 token：

```bash
export TUSHARE_TOKEN='your-token'
python -m q_platform.data --source tushare --db data/market.db
```

只需要量价数据时可以关闭较慢的因子和基本面接口：

```bash
python -m q_platform.data --no-factors --no-valuation --no-financial
```

完成首次全量基本面下载后，日常任务可以使用 `--daily-only`，只读取各标的最新日期并增量更新 OHLCV 和交易日历：

```bash
python -m q_platform.data --daily-only --db data/market.db
```

首次全市场下载建议先执行量价和复权阶段，再执行估值与财务阶段。程序会按数据库主键续传：

```bash
python -m q_platform.data --bars-and-factors --db data/market.db --start-date 2010-01-01
python -m q_platform.data --no-factors --no-etf --db data/market.db --start-date 2010-01-01
```

默认使用 4 个网络 worker；所有请求仍共享 50 RPM 令牌桶，SQLite 写入保持串行。可用 `--workers 1` 降低并发，或用 `--workers 8` 提高网络等待重叠程度。

## Python API

```python
from q_platform.data import AkShareFetcher, MarketInitializer, RateLimiter, SQLiteStorage

limiter = RateLimiter(rpm=50, capacity=1)
fetcher = AkShareFetcher(rate_limiter=limiter)
with SQLiteStorage("data/market.db") as db:
    result = MarketInitializer(fetcher, db, start_date="2010-01-01").initialize()
print(result.as_dict())
```

个股日线保存不复权 OHLCV；新下载的 `adj_factors` 将新浪后复权事件按生效日匹配到每个实际交易日。ETF 日线为场内未复权成交价格，不等于基金净值，也未计入现金分红。

回测前可以直接使用 `apply_hfq(bars, factors)` 或 `apply_qfq(bars, factors)`；这两个函数只调整 OHLC，保留原始成交量，避免把成交股数误当成价格复权数据。

## SQLite 表

`instruments` 保存股票/ETF 列表；`daily_bars` 保存量价；`adj_factors` 保存复权因子；`valuations` 保存总市值、PB、PE(TTM)；`financial_reports` 保存三大报表及衍生字段；`trade_calendar` 保存交易日历。各表均设置了适合增量更新的主键。

## 数据清洗（clean.db）

原始库 `market.db` 只保存来源给出的事实：不复权行情、后复权因子、估值样本、财报。清洗层在它之上生成一个独立的 `clean.db`，**从不修改原始库**（以只读方式打开），随时可以删掉重建。

```bash
python -m q_platform.data.disclosure --db data/market.db   # 采集财报实际披露日（约 70 次请求，之后每次只刷新最近 6 期）
python -m q_platform.clean build                           # 增量：只重算原始数据有变化的证券
python -m q_platform.clean build --full                    # 清空后全量重建（约 20 分钟）
python -m q_platform.clean report                          # 质量报告
```

每日流程：采集（backfill）→ `disclosure` → `clean build`。清洗只读原始库，可以在采集结束后任何时候运行。

### 复权口径

数据库里只有不复权价格和后复权因子，复权价在读取时计算。

| 口径 | 含义 | 用途 |
| --- | --- | --- |
| 后复权 `hfq` | 最早价格不变，之后的分红送股向后累乘 | **回测和收益率计算**。某天的后复权价只取决于当天及之前的除权事件，不会因未来的分红而改变 |
| 前复权 `qfq` | 基准日价格不变，历史价格向前压缩 | 看图、和当前价格比较。必须指定基准日 `asof`（站在哪一天看）：用今天的前复权价回测过去，等于让历史价格带上了之后的除权信息 |
| 不复权 | 当日真实成交价 | 与涨跌停价、成交额、市值比较 |

涨跌幅在两种复权口径下相同。清洗库直接给出复权收益率 `ret`，多数研究不需要自己算复权价。

### 表

**`daily`**（证券 × 实际有成交的交易日；停牌日没有行）

| 字段 | 含义 |
| --- | --- |
| `adj_factor`, `factor_src` | 后复权因子及来源：0 原值、1 前向填充、2 来源无因子按 1 处理、3 由价格跳变估算（ETF 份额折算） |
| `pre_close` | 除权后的前收盘价（不复权口径），涨跌幅和涨跌停价的基准 |
| `ret` | 相对上一个成交日的复权收益率；复牌日是跨停牌区间的收益 |
| `gap_days` | 与上一个成交日之间缺失的交易日数（停牌天数） |
| `days_listed` | 上市以来的自然日数，用来剔除次新股 |
| `limit_pct`, `up_limit`, `down_limit` | 当日涨跌幅比例和涨跌停价；新股无涨跌幅限制期间为空 |
| `limit_state`, `one_word` | 收盘涨停 1 / 跌停 -1；一字板（全天一个价且封板，买不进或卖不出） |
| `st_like` | 推断的风险警示状态（见"已知缺口"） |
| `float_share`, `float_mv`, `turnover` | 流通股本（已对齐到除权日）、流通市值（元）、换手率（小数） |
| `total_share`, `total_mv`, `mv_src` | 由估值样本重建的总股本、总市值（元）；0 当日有样本、1 沿用最近样本的股本 |
| `flag` | 行级质量标记（按位）：1 开高低收矛盾、2 成交均价不在价格区间内、4 涨跌幅超限且无法解释、8 复权因子非原值、16 缺流通股本 |

**`fin_pit`**（时点化财报，每期一行）

| 字段 | 含义 |
| --- | --- |
| `avail_date`, `avail_basis` | 市场首次能看到这期财报的日期及依据：`disclosed` 巨潮实际披露日、`announced` 来源公告日、`deadline` 法定截止日、`prospectus` 上市日（上市前的报告期） |
| `restated` | 1 = 来源在首次披露后更新过这条记录，数值是最新版本，可能与当时公布的不同 |
| `superseded` | 1 = 它可用时已有更新一期的报告，对"最新一期财报"的查询无意义 |
| `<指标>` / `<指标>_q` / `<指标>_ttm` | 年初至今累计值 / 单季值 / 滚动四季值（利润表、现金流量表指标） |

使用财报时必须要求 `avail_date < 交易日`（严格小于，公告多在盘后发布）。`CleanData.with_fundamentals` 已按此处理。

**`dq_issues`**：清洗中发现的所有问题。`error` 必须处理，`warn` 使用时要留意，`info` 已自动处理或仅供了解。

### 读取

```python
from q_platform.clean import CleanData

with CleanData("data/clean.db") as data:
    bars = data.bars(start="2020-01-01", end="2024-12-31", adjust="hfq")   # close 不复权，close_adj 后复权，ret 收益率
    bars = data.with_valuation(bars)                                       # pe_ttm / pb / ps_ttm（按当日可见的财报计算）
    pool = data.tradable(bars, min_days_listed=120)                        # 剔除次新、风险警示、一字板、有质量标记的行
```

### 已知缺口

这些问题清洗阶段无法消除，回测时要心里有数：

- **幸存者偏差**：证券列表只有当前在市的股票，没有任何退市股。回测会高估收益，对小市值、低价、反转类策略影响最大。需要补充退市股票的历史行情。
- **财报数值是最新版本**：`avail_date` 保证了"什么时候能看到"是对的，但数值本身可能是事后重述过的（`restated = 1`）。原始表没有保留历史版本。
- **没有历史 ST 名单**：`st_like` 是推断值。2026-07-06 之前，主板 ST 股适用 5% 涨跌幅，按"一段时间内涨跌幅不超过 5% 且多次封在 5% 价位"识别（对照当前 ST 名单，召回约 88%）；从 2026-07-06 起主板 ST 的涨跌幅放宽到 10%，无法再从行情推断，改用证券的**当前**简称是否带 ST。创业板、科创板、北交所的 ST 在 2026-07-06 之前无法识别。
- **总市值在 2018 年以前靠约 15 天一次的样本重建**：送转股已对齐到除权日，但增发会滞后到下一个样本日才体现。
- **ETF 没有复权因子**：份额折算按价格跳变估算（折算当日收益率置空），现金分红未计入。
- **北交所股票没有流通股本**，流通市值和换手率为空。
- **没有行业分类和指数行情**。
