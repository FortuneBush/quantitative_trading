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

更新流程：采集（`fast_bars`、`backfill`）→ `index_bars` → `reference snapshot` → `reference history` → `clean build`，`scripts/daily_update.sh [目标日]` 把这些串起来（需要时手动运行，见下文“数据更新”）。清洗只读原始库，可以在采集结束后任何时候运行。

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
| `st_like`, `st_src` | 当天收盘后已知的风险警示状态，只用当天及以前的信息；来源 0 时点记录（`st_periods`）、1 按 5% 涨跌停行为推断、2 未知（按非 ST 处理） |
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

### 退市股财报与分红

```bash
python -m q_platform.data.delisted        # 2010 年以来退市股的三张报表、首次公告日、股本；只补缺的
python -m q_platform.data.dividends       # 分红送转：补齐缺的报告期，刷新最近 6 期
```

- 退市股财报与在市股票同一张 `financial_reports`，清洗后进 `fin_pit`。首次公告日来自东财（`report_disclosures.source = eastmoney`），
  明显是次年日期的不采用，退回法定截止日。
- `dividends` 单位是**每股**，现金为税前。用某次分红前要求 `notice_date` 或 `ex_date` 早于交易日；`ex_date` 为空表示没有实施。
  东财按报告期批量取并核对总条数，东财没有的退市股从新浪补（没有报告期）。
- 每周更新（`daily_update.sh` 的周度步骤）会一起刷新。
- 核对（2026-12-22）：281 只退市股全部补齐；抽 899 只股票的 7,301 次除权与复权因子对账，误差在 0.2% 以内的约 99%。
  全市场 47,616 次因子变动里有 287 次没有对应分红，主要应是配股和重整（只抽查过几例）。同一天除权两笔分红（年报 + 季报）是真实情况，用时要相加。
- 重整中的资本公积转增多给债权人，股价不除权、复权因子也不变，但 `dividends` 里有记录：算股息率只用 `cash`，不要用它推复权。

### 已知缺口

这些问题清洗阶段无法消除，回测时要心里有数：

- **退市股票的总市值按季度股本估算**：没有估值样本，用资产负债表的实收资本 × 收盘价重建（`share_capital`），增发最多晚一个季度体现。
- **财报数值是最新版本**：`avail_date` 保证了"什么时候能看到"是对的，但数值本身可能是事后重述过的（`restated = 1`）。原始表没有保留历史版本。
- **历史 ST 名单不完整**：有时点记录（`st_periods`）的日子用记录；没有的日子，2026-07-06 之前的主板股票按"最近 20 个交易日涨跌幅没超过 5%、最近 120 个交易日至少两次封在 5% 价位"推断（只看过去，新被 ST 的股票要等第二次封板才能识别）；其余记为未知、按非 ST 处理。2026-07-06 起主板 ST 的涨跌幅放宽到 10%，这个日期是从行情里观察到的。用 `reference history`（baostock）可以补齐 2010 年以来的逐日 ST 记录；baostock 不覆盖北交所，北交所只能靠 `snapshot` 逐日积累。
- **总市值在 2018 年以前靠约 15 天一次的样本重建**：送转股已对齐到除权日，但增发会滞后到下一个样本日才体现。
- **ETF 没有复权因子**：份额折算按价格跳变估算（折算当日收益率置空），现金分红未计入。
- **北交所股票没有流通股本**，流通市值和换手率为空。
- **行业分类**：`sentiment industry` 已采集申万行业的时点归属（`data/sentiment.db`），尚未接入清洗库和因子中性化。

## 指数日线

回测的业绩基准、择时的参照，写在原始库的 `index_bars` 表（`q_platform/data/index_bars.py`）：

```bash
python -m q_platform.data.index_bars                       # 上证指数、上证50、沪深300、中证500/1000/2000、中证全指、科创50、深证成指、创业板指、北证50
python -m q_platform.data.index_bars --codes 000300,000905
```

- 来源依次尝试中证指数官网（有成交额）和新浪（没有成交额）；两者的收盘点位逐日核对过一致。深证、北证系列只有新浪。
- 每次每个指数整段重取、按交易日历过滤后整段替换；不复权点位，成交量 = 股，成交额 = 元，缺的字段为空。
- 只保留交易日历里的日子，所以从 2010-01-04 开始。中证 1000（2014-10-17 发布）、中证 2000（2023-08-11 发布）等指数在发布日之前的点位是指数公司的回算值（`INDEXES` 里记了各指数的发布日）。
- 中证指数官网经代理偶尔超时：请求在 HTTP 层统一加了超时（`transport.limited_http`），失败自动重试。
- 读取：`index_bars.load_close(conn, "000300", start, end)` 返回 `{日期: 收盘}`。

## 时点参考数据

构建股池需要知道"某一天市场上的事实"，这些写在原始库的几张表里（`q_platform/data/reference.py`）：

```bash
python -m q_platform.data.reference snapshot     # 记录当天的 ST 名单和上证50/沪深300/中证500/中证1000 成分股
python -m q_platform.data.reference delisted     # 沪深交易所的终止上市名单
python -m q_platform.data.reference history      # 用 baostock 补齐 2010 年以来的逐日 ST、上证50/沪深300/中证500 成分（pip install baostock）
```

| 表 | 内容 |
| --- | --- |
| `st_periods` / `st_coverage` | 处于 ST 的区间 / 该来源确实检查过的区间。覆盖范围内不在 ST 区间里才算"确认不是 ST"，覆盖范围外是"未知" |
| `index_snapshots` / `index_coverage` | 自某日起生效的整份成分名单 / 名单可信的区间 |
| `security_list` | 证券名单，包括已退市的（用来衡量幸存者偏差） |

`snapshot` 每天只能记录"今天"，历史靠逐日积累；所以应当每个交易日收盘后运行一次。中间漏掉的日子不会被假定为不变，而是记为没有数据。

## 股池

股池是某一天、某个策略下允许参与打分、排序和买卖的股票集合。**t 日的股池只用 t 日收盘时已经知道的信息**：

- ST 用 t 日当时的状态，不拿今天的 ST 名单剔除过去的股票；
- t 日停牌的股票不进股池（t+1 日能不能成交，是回测撮合的事）；
- 指数股池用 t 日当时有效的成分名单；**没有那一天的时点名单就报错，不会用当前名单代替**；
- 排序（如换手率前 1000）只用截至 t 日的回看窗口；
- 中证 1000 近似按编制规则、只用定期调整的数据截止日之前的数据计算。

```bash
python -m q_platform.universe show                                        # 最新交易日的全 A 股池
python -m q_platform.universe show --base 000300 --date 2026-12-11        # 沪深 300
python -m q_platform.universe show --rank-by turnover --top 1000          # 20 日均换手率前 1000
python -m q_platform.universe export --base csi1000_proxy --start 2015-01-01 --end 2026-12-11 --freq W --out pool.csv
python -m q_platform.universe survivorship                                # 每年缺了多少后来退市的股票
```

```python
from q_platform.universe import PoolData, PoolSpec, build_pool, rebalance_dates

with PoolData("data/clean.db") as data:
    dates = rebalance_dates(data.calendar, "2020-01-01", "2024-12-31", "W")       # 每周最后一个交易日
    pool = build_pool(data, PoolSpec(rank_by="turnover", top=1000), dates)
    pool.members        # trade_date, symbol, score
    pool.diagnostics    # 每个日期：基础池多少只、停牌/ST/次新/质量问题/排序各剔除多少、最终多少
    pool.notes          # 需要留意的问题（ST 状态未知比例、幸存者偏差等）
```

| 参数 | 含义 | 默认 |
| --- | --- | --- |
| `base` | `all` 全 A；`000016` / `000300` / `000905` / `000852`（需要时点成分）；`csi1000_proxy` 中证 1000 近似 | `all` |
| `rank_by`, `window`, `top`, `ascending` | 按回看 `window` 日均 `turnover` / `amount` / `float_mv` / `total_mv` 排序，取前 `top` 只 | 不排序 |
| `exclude_st` | 剔除当天处于风险警示的股票 | 是 |
| `min_days_listed` | 上市满多少自然日 | 60 |
| `boards` | 只保留某些板块：`SH_MAIN` `SZ_MAIN` `CHINEXT` `STAR` `BJ` | 全部 |
| `exclude_flagged`, `min_price` | 剔除当天行情有质量问题的、股价过低的 | 是 / 不限 |

指数的时点成分：上证50、沪深300、中证500 用 `reference history`（baostock）可以补到 2010 年；中证 1000 没有免费的历史成分，回测用 `csi1000_proxy`，之后靠 `snapshot` 逐日积累真实名单。

## 因子与信号

`q_platform/factors` 是因子库（量价，以及质量 / 估值 / 分红）和单因子评估工具，面向日频 / 周频调仓。

```bash
python -m q_platform.factors list                                   # 因子清单
python -m q_platform.factors eval --start 2015-01-01 --freq W       # 全 A 股池、每周调仓，报告写到 data/factor_report.md
python -m q_platform.factors eval --base csi1000_proxy --neutralize --factors mom_5,mom_20,turn_20
```

**时间约定**：t 日收盘后算出因子和股池 → t+1 日开盘买入 → 持有 horizon 个交易日后开盘卖出（后复权价）。t+1 日停牌或以涨停价开盘的股票买不进，不参与当期评估；不剔除它们，动量类因子会被明显高估。因子第 t 行只用第 t 行及以前的数据，测试里逐个因子验证过"改动 t 日之后的数据不影响 t 日的因子值"。

| 类别 | 因子 |
| --- | --- |
| 动量 / 反转 | `mom_5` `mom_20` `mom_60` `mom_120`（N 日涨幅）、`mom_250_20`（12-1 动量）、`radj_mom_60`（风险调整动量） |
| 趋势 | `ma_dev_20` `ma_dev_60`（偏离均线）、`ma_trend_20_60`（均线差）、`high_250`（距一年高点） |
| 波动 | `vol_20`（波动率）、`max_ret_20`（最大单日涨幅） |
| 流动性 | `turn_20`（换手率）、`turn_ratio_5_60`（换手异动）、`amihud_20`（非流动性） |
| 规模 | `size`（对数总市值）、`float_size`（对数流通市值） |
| 质量 | `roe_ttm`（净资产收益率）、`cash_quality`（经营现金流减净利润，除以总资产） |
| 估值 | `ep_ttm`（盈利收益率）、`bp`（账面市值比） |
| 分红 | `div_yield_12m`（过去 12 个月股息率） |

因子按字面定义、不预设方向：IC 为正是动量型（越大越好），为负是反转型（越小越好）。

**报告内容**：IC 均值、ICIR、t 值、五分组收益与单调性、多空与多头超额年化、多头换手，以及分年度 IC 和分市场状态 IC（等权全 A 指数在 60 日均线上 / 下）。后者用来检验"动量适合上行市、反转适合下行市"。另有两个择时信号的下一期收益统计：指数趋势、市场宽度。

不含交易成本。个人账户来回一次约 0.1%~0.2%，换手高的因子要从多头超额里扣掉。

### 质量、估值、分红因子

```bash
python -m q_platform.factors select                 # 筛选 + 组合回测，只用 2015-2022，结果在 data/factors/selection.md
python -m q_platform.data.corrections               # 会计差错更正公告（检验用）
```

- 财报取当天已经披露的最新一期（可用日严格早于当天；报告期末超过 300 天算没有数据）；股息率只算已经除息的现金。
- 筛选规则写在 `factors/selection.py`，在算出任何结果之前提交（`b06b6dc`）。库里的财报是最新修订版，所以另外去掉"之后发过差错更正公告"的
  （公司, 日期）再检验一遍。这只能排除公告过更正的公司，查不出没有公告的修改。

结果（2026-12-22，月频、流通市值中性，t 值要求 ≥ 2.32）：

| 因子 | IC | t 值 | IC 为正的年份 | 剔除更正后 IC | 结论 |
| --- | ---: | ---: | ---: | ---: | --- |
| 股息率 | +0.046 | 6.24 | 8 / 8 | +0.045 | 入选 |
| 盈利收益率 | +0.040 | 4.25 | 8 / 8 | +0.040 | 入选 |
| 账面市值比 | +0.053 | 3.02 | 7 / 8 | +0.052 | 入选 |
| 利润含金量 | +0.020 | 2.95 | 8 / 8 | +0.022 | 入选 |
| 净资产收益率 | +0.014 | 1.19 | 5 / 8 | +0.013 | 未入选 |

**没有形成策略。** 入选因子组成的两个组合（纯基本面、基本面 + 反转；10 万本金、25 只），研发段相对股池等权的信息比率是 -0.01 和 -0.06，
没到事先定的 0.3，所以没有看留出段。主要作用是避开最差的一组：最好一组扣成本后每年只多 1%~2%，而 25 只股票的组合跟踪误差约 18%；
持仓又偏大盘（流通市值平均在股池前 25% 左右），2015 年小盘股大涨时落后 49 个百分点。

这 5 个因子 2023 年以后的结果还没有人看过，`factors eval` 默认跳过它们，也不计入显著性修正的方案数。要看就用 `--factors` 点名，并登记到 `EXTRA_TRIALS`。

### 把入选因子当排除条件

```bash
python -m q_platform.strategy exclude               # 只用 2015-2022，结果在 data/strategy/exclusion.md
```

既然这些因子主要是帮忙避开最差的一组，就换了个用法：`reversal_small_w` 一个参数不动，只是每个调仓日先把四个入选因子合成分数最差的 20% 挡在外面
（不买，已持有的到下一个调仓日卖出；算不出分数的不因此排除）。规则写在 `strategy/exclusion.py`，同样先提交（`032d744`）后运行：
和不加相比，日收益的差年化为正、信息比率 ≥ 0.3，且 8 年里至少 5 年更好，才去看一次留出段。排除 10% 和 30% 只作参考，不参与判定。

结果（2026-12-23，10 万本金，默认成本）：

| 方案 | 年化 | 最大回撤 | 相对股池等权超额 | 和不加相比每年 | 差的信息比率 | t 值 | 更好的年份 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 不加排除 | +13.9% | -44.8% | +7.4% | — | — | — | — |
| 排除 10%（参考） | +14.7% | -40.9% | +8.1% | +0.7% | 0.19 | 0.55 | 3 / 8 |
| 排除 20%（判定） | +14.7% | -40.5% | +8.1% | +0.8% | 0.17 | 0.48 | 5 / 8 |
| 排除 30%（参考） | +15.1% | -38.7% | +8.5% | +1.1% | 0.23 | 0.63 | 4 / 8 |

**不达标，没有看留出段。** 方向是对的，但差别太小、和偶然波动分不开：反转组合本来就很少买到基本面最差的股票，分数最高的 25 只里平均只有 2.6 只被挡掉；
逐年的差在 -8.8% 到 +7.8% 之间来回。三个比例下最大回撤都浅了 4~6 个百分点，但回撤不在事先定的标准里，而且只对应一两段下跌，不能据此放行。
`reversal_screen_w` 没有登记进策略库，不计入显著性修正的方案数，纸面账户不变。`StrategySpec.exclude` 这个功能保留，回测、选股清单和纸面账户都认它。

## 策略与回测

`q_platform/strategy` 把股池、多因子合成、择时和逐日记账的回测串起来，输出净值、成交、报告和最新一期的选股清单。
执行口径和"分笔滚动"思路参考了 [kars-wu/quant-factor-lab](https://github.com/kars-wu/quant-factor-lab)（MIT），代码按本项目的数据层重新实现。

```bash
python -m q_platform.strategy list                                        # 内置策略
python -m q_platform.strategy --cache data/cache run --all                # 全部回测，报告在 data/strategy/<策略>/
python -m q_platform.strategy run --strategy reversal_neutral_w --capital 300000 --slippage 0.002 --slippage-ticks 1
python -m q_platform.strategy picks --strategy reversal_buffer_w          # 最新交易日收盘后的选股清单
python -m q_platform.strategy picks --strategy reversal_buffer_w --held 600000,000001   # 手里有哪些：标出继续持有的和该卖的
```

**执行口径**（`backtest.py`，逐日记账，现金 + 持仓 = 净值）：

- t 日收盘出信号，t+1 开盘成交；周频 / 月频持有到下一个调仓日的次日开盘，日频持有固定天数。
  每天出信号、持有 2 天、每笔半仓，就是"半仓滚动"。
- 选股数不超过当天股池的 20%；次日停牌、开盘涨停（或开盘涨幅超过上限）买不进，不递补。
- 到期停牌或开盘跌停卖不出，顺延到下一个能卖的开盘；之后再无成交（退市）按最后收盘价了结并提示。
- 仍被选中的股票直接续持，不卖出再买回（涨停开盘、停牌也不影响）；市值偏离等权目标超过 ±25% 才减仓或加仓。
- 可选持仓缓冲 `hold_ratio`：手里的股票排名仍在股池前这个比例内就继续拿，掉出去才换。
- 市值中性统一用**流通市值**：退市股没有总市值，用总市值会把它们自动排除，等于提前知道谁会退市。
- 有值的因子权重不到 80% 的股票不打分（否则长期停牌后复牌的股票会凭个别因子排到最前面）。
- 不复权开盘价整手买入，后复权价估值；成本按每笔成交额：佣金万 2.5（单笔最低 5 元）、
  卖出印花税（2023-08-28 前 1‰、之后 0.5‰）、过户费，
  以及单边滑点：0.1% 与一个最小价位（0.01 元）取较大，低价股因此更贵（3.5 元的股票约 0.29%）。`--slippage 0 --slippage-ticks 0` 可关掉。
- 零成本、1 股一手、不留调仓容差时，引擎净值与"每期选中股票等权前瞻收益连乘"一致（有单测）。

**评估**：全区间、研发段（默认到 2022-12-31）、留出段分别算年化收益、波动、夏普、最大回撤、换手、成本拖累，
以及相对股池等权、沪深 300、中证 1000、中证全指的超额、信息比率和 t 值，逐年列出。三个指数用全收益版本（含分红）。
留出段要同时满足：相对股池等权信息比率 ≥ 0.3、主动收益 > 0、最大回撤不超过 -45%，
全区间跑赢股池等权的年份 ≥ 60%，**且留出段主动收益显著**，才判为"通过"。门槛写在 `runner.PassRules`，开跑前定好。
显著性：主动收益按 5 个交易日一块算 t 值，要求随试过的方案数提高（Šidák 修正，合计 5%）。方案数 = 内置策略 + `library.EXTRA_TRIALS`
登记的参数变体 + 量价单因子（方向是看全样本定的），目前 30 个，对应 t ≥ 2.93。以后每多看一个留出段结果就要登记，门槛随之提高。

**内置策略**（`library.py`）：默认股池为沪深主板、创业板、科创板（不含北交所），上市满 120 天、收盘价不低于 2 元（避开面值退市风险）、剔除 ST 和停牌，原因见代码注释。

| 策略 | 内容 |
| --- | --- |
| `reversal_w` | 偏离 60 日均线、最大单日涨幅、20 日涨幅、波动、换手越小越好，等权合成，每周买前 30 只 |
| `reversal_ic_w` | 同上，权重和方向只用当时已兑现的历史 IC 决定 |
| `reversal_neutral_w` | 同上，先做市值中性 |
| `reversal_buffer_w` | 市值中性的反转分数买前 50 只，排名掉出股池前 30% 才卖 |
| `reversal_small_w` | 同一个分数的 10 万本金版：只买 25 只，排名掉出前 50% 才卖 |
| `reversal_timing_w` | 同 `reversal_w`，等权全 A 在 60 日均线之上时半仓 |
| `half_roll_d` | 日频半仓滚动：短期跌幅大、近期没有暴涨的 10 只，持有 2 天 |
| `small_illiquid_w` | 小市值 + 非流动性 |
| `trend_w` | 趋势跟随（对照） |

**`reversal_buffer_w` 是怎么来的**：研发段里反转分数最好的四组收益几乎一样，差距全在最差的两三组，所以不必每周追最高分换股。
持股数（30 / 50 / 100）和缓冲（无 / 30% / 50% / 70%）只在 2015-2022 上比较，要求前后两半信息比率都为正、相邻参数也稳，选定并提交后才跑 2023 年以后。
当时不计滑点：年化 +15.9%，2023 年以后每年跑赢股池等权 6.8%，信息比率 0.46，按旧门槛判为"通过"。
改严后见下。2023 年以后的数据在此之前已经被其他策略看过，反转这个方向本身也是看过全样本定的；真正的检验只能靠之后的新数据。

`fixed` 权重的方向是看过 2015-2026 全样本的单因子结果定的，留出段并不完全"没见过"；`reversal_ic_w` 是不借用事后信息的版本。

**改严后的结果**（2026-12-22 重跑，到 2026-12-15；本金 100 万，`reversal_small_w` 为 10 万）：**9 个策略全部未通过**，
没有一个的 t 值达到 2.93。门槛在重跑之前提交，没有按结果调整。不计滑点的旧结果留在服务器 `data/strategy_no_slippage/`。

| 策略 | 年化 | 最大回撤 | 年成本 | 2023 年后年超额（股池等权） | 信息比率 | t 值 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `small_illiquid_w` | +15.6% | -54% | 3.1% | +12.7% | 0.97 | 1.86 |
| `reversal_buffer_w` | +13.7% | -47% | 2.8% | +4.9% | 0.32 | 0.66 |
| `reversal_small_w` | +13.4% | -45% | 1.9% | +3.6% | 0.19 | 0.39 |
| `reversal_neutral_w` | +7.0% | -56% | 12.8% | -2.3% | -0.20 | -0.39 |
| `reversal_timing_w` | -0.6% | -57% | 9.6% | -6.0% | -0.45 | -0.92 |
| `reversal_w` | -3.8% | -76% | 12.3% | -10.9% | -0.79 | -1.59 |
| `reversal_ic_w` | -7.7% | -73% | 12.0% | -12.5% | -0.93 | -1.89 |
| `trend_w`（对照） | -28.6% | -99% | 7.4% | -20.9% | -1.10 | -2.18 |
| `half_roll_d` | -27.6% | -99% | 30.5% | -33.8% | -2.38 | -4.70 |

`trend_w` 到 2023 年初只剩本金的约 3%，买不起几手，之后平均仓位约 9%，它的留出段数字没有参考意义。
`small_illiquid_w` 买的是最不活跃的股票，固定滑点很可能低估它的真实成本。

回测是日线近似：按开盘价加固定滑点成交、不按成交量模拟冲击，小市值和低流动性股票上仍会高估可实现的收益。

### 回撤控制

```bash
python -m q_platform.strategy drawdown              # 只用 2015-2022，结果在 data/strategy/drawdown.md
```

`reversal_small_w` 研发段最大回撤 -44.8%，从 2016-11-22 跌到 2018-10-18：是一段跌了两年的慢跌，不是 2015 年的急跌。
只做多的账户想降回撤只能少持股票，而"永远少买一点"也能做到，所以仓位规则要证明的是它比固定少买更划算。
规则写在 `strategy/drawdown.py`，先提交（`5114234`）后运行：三个候选各用一组常见参数、不调；最大回撤至少比满仓浅四分之一，
并且比"回撤相同的固定仓位"收益更高（日收益差的信息比率 ≥ 0.3），才去看一次留出段。
10 万本金下每只约 4000 元，没法每只减半，所以降仓位做成按比例少持几只（`StrategySpec.scale_by_count`，半仓 = 13 只，每只金额不变）。

结果（2026-12-23，10 万本金，默认成本）：

| 方案 | 年化 | 最大回撤 | 平均仓位 | 回撤相同的固定仓位 | 它的年化 | 相比每年 | 信息比率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 满仓 | +13.9% | -44.8% | 92% | — | — | — | — |
| 波动率目标：等权全 A 20 日波动高于三年中位数时按比例降 | +5.8% | -45.0% | 78% | 100% | +13.9% | -8.9% | -0.73 |
| 均线过滤：等权全 A 在 60 日均线下方时半仓 | +7.7% | -41.9% | 72% | 92% | +13.0% | -5.6% | -0.65 |
| 回撤止损：满仓版净值比一年内高点低 15% 以上时半仓 | +9.2% | -41.2% | 81% | 90% | +12.7% | -3.6% | -0.52 |
| 固定 75% 仓位（参考线） | +10.9% | -35.6% | 69% | — | — | — | — |
| 固定 50% 仓位（参考线） | +7.5% | -25.2% | 46% | — | — | — | — |

**三个候选都不达标，没有看留出段。** 参考参数（60 日波动、120 日均线、止损线 20%）也都不如固定仓位，信息比率 -0.47、-0.30、-0.25。

- 最深的那次回撤是慢跌，波动不高，波动率目标几乎不降仓：2018 年内回撤 -34%，满仓是 -35%。它只在 2015 年的急跌里有用（年内 -37% → -16%）。
- 均线和止损在 2018 年有用（年内 -25%、-23%），在 2015 年反应慢（-34%、-32%）。
- 三条规则丢掉的收益都远多于少持的仓位：反转组合的钱主要是大跌之后赚的，正好是这些规则让人少持的时候。
  换手和成本与满仓差不多（年成本 2.1%~2.5%，满仓 2.2%），不是成本造成的。
- 现有数据支持的降回撤办法只有固定少买，见两条参考线。参考线是满仓版日收益乘以比例算的，没有另跑回测，也不计再平衡成本。

`reversal_guard_*` 没有登记进策略库，不计入显著性修正的方案数，模拟盘不变。`VolTarget`、`DrawdownStop` 和 `scale_by_count` 留在代码里。

## 模拟盘

`q_platform/paper` 用冻结的信号和真实行情逐日记账，检验策略在没见过的数据上的表现。只做研究记录，不连接券商、不下单。

```bash
python -m q_platform.paper create --strategy reversal_small_w --capital 100000   # 开户，默认从最近一个调仓日开始
python -m q_platform.paper update                                                 # 补信号、记账、写报告 data/paper/<账户>.md
python -m q_platform.paper status
```

- 每周最后一个交易日收盘后算出全股池分数并**冻结入账**（`data/paper.db`），之后不再改；成交、持仓、净值由冻结的分数加实际行情，
  用回测的同一个引擎重放得到，口径与回测一致。调仓日之后、成交日之前更新数据，报告里会有下一个开盘的买卖计划。
- 信号生成时间早于成交日 09:15 记为"事前"，否则是"补录"。只有开户当天及以后的收益才算真正的事前检验，报告里单列。
- 净值和成交只追加；行情来源事后修订导致重放结果变化时，保留原账并报警。
- 策略参数在开户后改过就拒绝续跑，只能另开账户。最新一天的行情没到齐（不足平时的 97%）时拒绝记账。
- 目前支持周频、不带择时的策略。

## 情绪与题材

`q_platform/sentiment` 度量市场情绪、跟踪热门题材和消息面，每天给出关注名单，并把预测留痕、事后验证。只做研究，不下单。

```bash
python -m q_platform.sentiment news        # 快讯（财联社、东财、同花顺、富途）、人气榜、新闻联播；可以一天跑很多次
python -m q_platform.sentiment themes      # 东财题材成分快照（约 400 个题材）
python -m q_platform.sentiment industry    # 申万行业时点归属（1990 年至今，含行业标准切换前的旧归属）
python -m q_platform.sentiment report      # 验证到期预测、生成日报 data/sentiment/<日期>.md
python -m q_platform.sentiment study       # 历史检验；--save-model 用研发段重新训练
```

- **情绪温度**（0~100）：涨跌家数、涨停 / 跌停、封板率、连板高度、昨日涨停今日表现、成交额，各自取过去 250 天百分位后平均。
  全部由自己的日线算出，2010 年起每天都有。
- **热度与概率**：当天涨幅、5 日 / 20 日涨幅、涨停占比、成交额放大等的截面排名，经逻辑回归给出"明天涨幅进全部板块前 20%"的概率。
  模型只用 2010-2022 的申万二级行业训练，系数冻结在 `model.json`。
- **历史检验的结论**（`study`，2023 年以后为样本外）：热度可以预测——选 5 个板块命中率 32.6%（随机 20%，只看当天热度 30.5%），概率校准良好；
  **但追热点不赚钱**——次日开盘买入最热 5 个板块，1 天平均跑输其他板块 14 个基点，情绪高时 26 个基点、5 天 76 个基点。
  所以日报是关注名单，不是买入名单。
- 同一条主线的题材（成分高度重叠、当天涨停的是同一批股票，或近 60 天剔除大盘后走势同步）合并成一行。
- 快讯、人气榜、题材成分**没有历史接口**，只能从开始采集那天起积累；都记录首次采到的时间，题材成分按区间保存，不用今天的成分倒推过去。

### 实时采集

`scripts/live.sh start` 在服务器上常驻三个进程：实时采集、界面（见下节）和自动更新（见“数据更新”）。采集的内容：

- 快讯每 2 分钟（财联社、东财、同花顺、富途，多家同时报道的合并并提高重要度），持仓和自选股公告每 10 分钟，人气榜每 30 分钟；
  新闻联播和题材成分每天一次。全部入 `data/sentiment.db`，供以后检验消息面有没有预测力。
  人气榜只请求东财的排名接口（`store.fetch_hot`），简称用自己库里的：akshare 的封装还要向 push2 取简称和价格，那个接口经代理基本不通。
- 交易时段滚动取全市场报价（新浪，持仓优先，约 3 分钟一轮），算实时涨停、上涨占比和题材热度。**只用于展示，不写入行情库。**
- "大盘"页的数据（`sentiment/atlas.py`，写到 `data/live/atlas.json`，报价变了才重写）：把全市场报价按申万一级 / 二级行业、板块、
  流通市值排名分层汇总。分组涨跌幅按上一个收盘的流通市值加权，另给中位数和上涨家数；行业归属用当天有效的申万分类，
  流通市值和近 20 日走势来自清洗库。清洗库还没有今天的数据时，近 5 日 / 近 20 日 = 库里前 4 / 19 天 × 今天的实时涨跌；
  清洗库落后不止一天时这些跨期数字留空，页面上会说明缺哪几天。不含北交所（报价不覆盖）。
- 总览页的归纳（`sentiment/brief.py`，放在 `live.json` 的 `brief` 里）：把上面的分类汇总、盘面统计、实时题材、情绪序列和指数收盘
  写成今天和近 20 个交易日各几句话，并给出画图用的序列。只做比较和措辞，**只陈述事实，不给买卖建议**；算不出来的那一句不写。
- 清洗库换了一版（晚上的数据更新跑完）后，采集进程 5 分钟内重新加载当天要用的数据，不用等第二天早上。
- 盘中走势（上涨占比等）最近 5 个交易日有 15 分钟以上的缺口时，自动另起进程用新浪 5 分钟线补算（`intraday.py`，存 `pulse_bars` 表，
  不改实时记录，展示时实时记录优先）。也可以手动补：`python -m q_platform.sentiment fill --days 5`，全市场约五千次请求。
- 关注名单 = 模拟盘持仓 + 自选股（`data/watchlist.txt`，在界面"模拟盘"页增删）。
- 提醒只列事实：持仓股大幅波动、涨跌停、相关快讯和偏空公告、普跌，以及历史规律；不给买卖建议。利好 / 利空由关键词规则判断（`tagging.py`），会有误判。

## 界面（量化研究台）

```bash
scripts/live.sh start | stop | restart | status      # 在服务器上；服务器重启后要重新 start
ssh -N -L 8899:127.0.0.1:8899 8x-5090                 # 在本机转发端口，然后打开 http://127.0.0.1:8899
```

| 页面 | 内容 |
| --- | --- |
| 总览 | 今天和近期的盘面归纳：一句话盘面、情绪温度、指数；今日归纳（涨跌、风格、板块、行业、量能、情绪、题材各一句）、涨跌分布、行业一览；近 20 个交易日的全市场走势、情绪温度、成交额、指数与行业强弱；实时题材、要闻 |
| 大盘 | 热力图（申万行业分组的个股或二级行业色块，面积按流通市值或成交额，颜色按今日 / 近 5 日 / 近 20 日涨跌，点行业看全部成分股）、按板块和按市值分层的涨跌、申万行业对比表、近 20 个交易日的行业轮动 |
| 行情与热点 | 盘中走势（当日全时段 / 近 5 日）、涨跌分布、过去一年的情绪、实时题材、消息升温、下一交易日关注名单与预测成绩单 |
| 资讯 | 快讯流，可按重要度、持仓自选、偏多偏空筛选和搜索；持仓公告 |
| 模拟盘 | 净值对比、持仓与实时盈亏、调仓信号和开盘计划、成交记录、自选股、持仓和自选股的提醒 |
| 策略 | 全部回测对比；净值、回撤、逐年收益、研发段与样本外绩效 |
| 因子 | IC 排名、分组收益、逐年稳定性 |
| 数据与系统 | 自动更新的状态、开关和检查间隔，更新进度、数据覆盖、实时来源状态、存储、常用命令 |

`q_platform/web`：`api.py` 只读取各模块已经算好的结果（`data/live/live.json`、`data/live/atlas.json`、`data/sentiment/latest.json`、`data/paper/*.json`、
`data/strategy/*/`、`data/factors/latest.json` 和几个数据库），不触发计算；`server.py` 用标准库，只绑定 127.0.0.1、校验 Host，
写操作只有自选股名单和自动更新的开关、间隔（都要求同源）。没有登录，**不要改成对外监听**。前端是无构建步骤的原生 ES Module，外来文字一律作为文本节点插入；
颜色都在 `css/app.css` 的变量里（月色主色、珊瑚红涨、青绿跌），只有夜色一套。
页首山水由 `js/scene.js` 画：近山是本页自己的数据（净值、持仓、因子、快讯量等，悬停看数值），
远山默认是过去一年的成交额、上涨占比和涨停家数。滚出视野就停画；系统设置了减少动态效果时不播动画。
字体用本机的思源宋体和思源黑体（较新的 Windows 11 自带），没有时退回系统宋体和黑体。

### 在手机上从公网访问

界面没有登录，不能直接发布。对外只发布登录网关 `q_platform/web/gateway.py`：外网 → Tailscale Funnel（TLS）→ 网关（免密码只读，或密码登录）→ SSH 转发 → 界面。
在本机（Windows）的 `q_platform` 目录下：

```powershell
..\.venv\Scripts\python.exe -m q_platform.web.gateway --open --ssh 8x-5090   # 免密码只读（目前在用）；SSH 转发断了会自动重连
..\.venv\Scripts\python.exe -m q_platform.web.gateway --ssh 8x-5090          # 或者：要密码，登录后可以改自选股
..\.venv\Scripts\python.exe -m q_platform.web.gateway --set-password         # 设置或更换密码；密码模式下没设时一律返回 503
tailscale funnel --bg --https=8443 http://127.0.0.1:8898                # 发布；443 端口留给别的服务
tailscale funnel --https=8443 off                                       # 停止发布
```

免密码时任何知道链接的人都能看到全部页面，包括模拟盘持仓；自选股只能在电脑上改。密码只以 scrypt 哈希存在用户目录的 `.quant-desk/gateway.json`；换密码会让已登录的设备全部退出。电脑关机、睡眠或网关没启动时链接打不开。

网关由 Windows 计划任务 `QuantDeskGateway` 在登录时启动（免密码只读，无窗口，日志在用户目录的 `.quant-desk/gateway.log`），不用手动开：

```powershell
Get-ScheduledTask QuantDeskGateway | Get-ScheduledTaskInfo           # 上次启动时间和结果
Stop-ScheduledTask QuantDeskGateway; Start-ScheduledTask QuantDeskGateway   # 重启网关（换了代码之后）
Unregister-ScheduledTask QuantDeskGateway -Confirm:$false             # 不再自启
```

更新因子页：`python -m q_platform.factors eval --start 2015-01-01 --boards SH_MAIN,SZ_MAIN,CHINEXT,STAR --out data/factors/latest.md`。

## 数据更新（8x-5090 服务器）

采集、清洗和计算都在服务器上做，数据不经过本机。服务器不能直连外网，要走代理（`http_proxy` / `https_proxy`，脚本从不入库的
`data/proxy.env` 读取）；baostock 用原始 TCP 连接、不认代理变量，`reference.route_baostock_via_proxy()` 会让它走 HTTP CONNECT 隧道。

### 自动更新

`scripts/live.sh start` 会一并启动 `python -m q_platform.auto run`：隔一段时间（默认 30 分钟）检查一次，数据源发布了新交易日的行情
就运行下面的 `daily_update.sh`。行情是日线，一个交易日只更新一次，所以间隔是“多久看一眼”，不是“多久重跑一遍”。

```bash
python -m q_platform.auto status               # 开关、间隔、现在在等什么、最近几次更新
python -m q_platform.auto set --minutes 60     # 改检查间隔（5~1440 分钟）；--off 关闭，--on 打开。界面“数据与系统”页也能改
python -m q_platform.auto probe 2026-12-23     # 问数据源这一天的日线发布了没有（退出码 0 发布了，3 还没有）
python -m q_platform.auto run --once           # 只检查一次；要更新就等它跑完
```

- **目标日** = 最近一个行情应该已经发布的交易日：当天的要到 18:00 以后才算（baostock 约 17:30 发布）。
  `data/logs/status-<目标日>.json` 已经是 `complete` 就什么也不做。
- **先问再跑**：启动前在沪深股票里均匀抽 20 只问 baostock，八成以上有目标日的日线才启动。没发布就启动的话，快速通道取不到数据，
  全市场会落到新浪慢通道，要十几个小时。手动运行 `daily_update.sh` 没有这道检查，收盘后要等 18:00 以后再跑。
- 收盘后、发布前（15:00~18:00）不为更早的交易日启动更新，等当天的一起做。
- 更新没有完成（有步骤失败，或清洗库没到目标日）时，隔 1 小时、3 小时各重试一次；一个交易日最多 3 次，之后界面上标出来，等人看日志。
- 已经有更新在跑（手动启动的，或本进程重启前启动的）就等它结束，靠 `daily_update.sh` 自己的文件锁判断。
- 自动启动的更新运行的是脚本的副本 `scripts/.daily_update.auto.sh`：bash 边读边执行，更新期间往服务器同步代码也不会把它跑乱
  （手动 `nohup` 启动的没有这层保护）。各步骤的 Python 代码仍然是每一步启动时读的，更新期间最好不要同步。
- 交易日历没覆盖到的日子（交易所还没公布的下一年）按周一到周五猜，是不是交易日由“数据源有没有这一天的日线”来定。
- 设置在 `data/auto/config.json`，现状在 `data/auto/status.json`，进程日志在 `data/live/auto.log`。
  `scripts/live.sh stop` 和关掉开关都只是不再启动新的更新，已经在跑的会跑完。

### 手动更新

```bash
nohup scripts/daily_update.sh > data/logs/nohup.out 2>&1 &     # 目标日 = 最近一个已收盘（上海时间 15:30 之后）的交易日
scripts/daily_update.sh 2026-12-15                              # 指定目标日；FORCE=1 重跑；WEEKLY=1 强制跑周度步骤，WEEKLY=0 这次不跑
```

1. **核心数据**：沪深股票日线、除权、逐日 ST（`data/fast_bars.py`，baostock，每只股票一次请求）→ 指数日线 → ST 名单与指数成分快照
   → 清洗。完成后写 `data/logs/core-ready-<目标日>`，策略和模拟盘就可以用了。
2. **模拟盘记账**。
3. **其余**：股票名单、ETF、北交所、新股、第 1 步没通过核对的股票（`backfill`，新浪，50 次 / 分钟限速）→ 再清洗一次 → 质量报告。
4. **周度步骤**：估值、财报刷新、分红、退市股、差错更正、股池复核（`scripts/check_pool.py`）和因子评估。不看星期几：
   上次做完之后满 5 个交易日、或从没做过就跑（`q_platform/data/weekly.py`，记录在 `data/logs/weekly.json`）。
   其中估值 / 财报刷新失败的话不算做过，下次更新再跑。

快速通道不盲信来源：每只股票多取库里已有的两个交易日，价格和成交量与库里（新浪）一致才写；昨收价与前一天收盘对不上就是除权，
向新浪取复权因子，且因子变化要和昨收价变化吻合。不满足的整只跳过，留给 `backfill`。
每一步失败只记录、不中断后续步骤，日志和结果摘要在 `data/logs/`（`status-<目标日>.json`，退出码 2 表示部分失败）。

### 备份（在本机运行）

行情库和清洗库可以重新采集、重新计算；模拟盘账本 `paper.db`、情绪与资讯库 `sentiment.db`、自选股 `watchlist.txt` 不行，
而它们只在服务器容器的系统盘上，容器重建就没了。在本机（Windows）的 `q_platform` 目录下把它们拉回来留一份：

```powershell
..\.venv\Scripts\python.exe -m q_platform.data.backup --ssh 8x-5090      # 副本在 data\backup\<时间>\，默认保留最近 14 份（--keep）
```

- 服务器端用 SQLite 在线备份取一致的副本，采集进程正在写也不影响；拉回来先做完整性检查，不通过不算数。
- 账本或快讯的行数比上一份少（这些表只增不减）时报警、退出码 2，并且不清理旧副本：这多半说明服务器上的库被重置过，旧副本才是要留的。
- 恢复：停掉 `scripts/live.sh`，把副本里的文件拷回服务器的 `data/`，再启动。
