# AGENTS.md

本文件供 AI 编码代理阅读，假设读者对本项目一无所知。

**接手项目先读 `docs/HANDOFF.md`**：仓库里还有第二套系统 `q_platform/`（量化研究台，12 月中旬以后的工作都在那里），本文件下面只讲复盘台 `quant_monitor`。

## 项目概览

**A股复盘台**（包名 `quant_monitor`，v2）：本地运行的 A 股每日复盘、消息收集、次日展望工具。最低支持 Python 3.9。

- 用途是**收盘后的研究**：复盘当天、收集消息、给出次日展望并在事后验证。不做实时行情、不做高频。
- 默认数据源是 **AKShare**（免费公开接口，无需密钥）；另有确定性的离线 `mock` 数据源。
- 数据写入本机 **SQLite（WAL）**，后端是 **FastAPI**（同步路由），前端是无构建步骤的原生 ES Module 单页应用。
- **平台只产生研究结论，不连接券商、不下单。** "偏多 / 偏空"是研究判断，不是交易指令。任何自动化下单路径都不允许出现。
- 默认仅绑定 `127.0.0.1`，无鉴权；改为局域网 / 公网监听前必须先加认证、TLS 和访问控制。

设计与扩展方法见 `docs/architecture.md`。**新增数据源、因子、页面或文字生成器前先读它。**

## 构建、运行与测试命令

项目在 Windows 上开发，使用项目内 `.venv`：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt        # 运行时
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt    # 测试

.\.venv\Scripts\python.exe -m quant_monitor                          # 启动（默认 http://127.0.0.1:8000，接口文档 /api/docs）
.\.venv\Scripts\python.exe -m quant_monitor --provider mock --no-browser --port 8001
.\.venv\Scripts\python.exe -m quant_monitor sync [--force]           # 只采集一次，不启动服务

$env:QUANT_MONITOR_DATA_PROVIDER = "mock"
.\.venv\Scripts\python.exe -m pytest                                 # 全部离线，约 20 秒
```

- 没有 linter / 格式化工具配置；保持与现有代码风格一致（行宽约 120，中文注释和文档字符串）。
- 前端没有构建步骤，改完 `quant_monitor/web/` 下的文件刷新浏览器即可（静态资源不缓存）。

## 代码组织

```text
quant_monitor/
  main.py            命令行入口（serve / sync）
  config.py          Settings：config/default.json + QUANT_MONITOR_* 环境变量覆盖
  container.py       组合根：数据源 / 存储 / 服务的装配与生命周期
  domain/            不可变领域模型（DailyBar、LimitStock、SectorQuote、NewsItem）与代码 / 时区 / 涨跌幅规则；只用标准库
  providers/         DataProvider 契约；akshare_provider.py（多来源降级）与 mock.py
  storage/           SQLite：database.py（连接与事务）、schema.py（迁移）、market / news / research 三组读写
  analysis/          纯函数：indicators（指标）、scoring（情绪温度、展望、验证）、news_rules（分类 / 情感 / 关联）、narrator（文字生成）
  services/          calendar（交易日）、sync（采集编排）、review（复盘）、forecast（展望与验证）、news、stocks、scheduler（后台调度）
  api/               FastAPI 应用与 /api 路由；统一错误格式 {"error": {"code", "message"}}
  web/               仪表盘：index.html、css/app.css、js/（main 路由、views 各页面、components、charts、api、format、dom）、vendor/echarts
config/default.json  默认配置
tests/               pytest
docs/architecture.md 架构、数据流、扩展指南
scripts/start.cmd    Windows 一键启动
```

依赖方向：`domain` ← `providers` / `storage` / `analysis` ← `services` ← `container` ← `api`。`analysis` 不得导入 `services`、`storage` 或 `providers`。

## 核心约定（修改代码时必须遵守）

- **以交易日为单位。** 所有数据都归属到某个交易日（`date`）。"最近已收盘交易日"由 `TradingCalendar.latest_closed` 决定：交易日 15:05 之后才算当日收盘。
- **盘中不采集日终数据。** 指数现价、全市场快照、板块这类"实时类"接口只在非交易时段（09:00–15:05 之外）取用，避免把盘中数据存成收盘数据。
- **缺失就是缺失。** 没取到的数据用 `None` 或 `coverage` 标记表达，**不要用 0 填充**；复盘里对应模块显示为空。
- **领域模型是不可变 dataclass**（`quant_monitor/domain/models.py`）：
  - 价格、成交额等一律用 `float`（数据库 REAL）。这是有意的简化：本工具做的是统计研究，不做资金结算。需要精确到分的计算（如涨跌停价）用 `domain.symbols.limit_prices`，内部用 `Decimal` 四舍五入。
  - 单位统一：成交量 = 股，成交额 = 元，涨跌幅 / 换手率 = 百分数（`1.23` 表示 1.23%）。
  - 证券代码规范形式 `600519.SH` / `000001.SZ` / `430047.BJ`（`normalize_symbol`）。
  - 时间戳带时区，统一为 `Asia/Shanghai`（`+08:00`）。
- **分层边界**：供应商原始字段、单位换算、重试降级只出现在 `providers/` 适配器内；`analysis/` 是纯函数，不访问网络和数据库。
- **日线两种口径**：`stock_bars.adjust = 'raw'` 是每日全市场快照累积的不复权数据；`'qfq'` 是自选 / 个股页用的前复权历史，每次整段替换（除权后旧数据会变）。不要混用。
- **采集步骤互相隔离**：`SyncService` 的每一步失败只标记该步骤，后续步骤照常执行；已完成的步骤再次运行应当跳过（幂等）。新步骤要遵守这两点。
- **服务层是同步代码**，后台工作跑在守护线程里；`Database` 用一把 `RLock` 串行化访问。不要在服务里引入 asyncio。
- **可注入时钟**：服务都接受 `clock` 参数，业务逻辑里不要直接调用 `datetime.now()`。
- **配置**：新增配置项加入 `Settings`（含 `__post_init__` 校验），环境变量前缀 `QUANT_MONITOR_`。程序不自动读取 `.env`。配置文件出现未知字段会报错。
- **显式注册**：新数据源在 `providers/__init__.py:build_provider` 注册，新文字生成器在 `analysis/narrator.py:build_narrator` 注册。配置不允许任意 Python import path 或 `eval`。
- **前端**：
  - 来自后端 / 互联网的文字一律通过 `dom.js` 的 `h()` 以文本节点插入，**不要拼接 `innerHTML`**；外链只允许 `http(s)`。
  - 红涨绿跌，数值始终带 `+` / `−` 号；颜色全部取自 `app.css` 的 CSS 变量，浅色 / 深色两套。
  - 不引入 CDN 或构建工具；第三方库只有内置的 ECharts（`web/vendor/`）。
  - 需要挂载 ECharts 的视图用 `app.onMount(() => mountChart(...))`，确保容器已在文档中。

## 测试策略

- pytest，测试在 `tests/`。`conftest.py` 提供可拨动的 `FakeClock`、空库 `container` 和已采集一次的 `synced` 夹具。
- **单元测试不得访问真实网络。** AKShare 适配器测试通过 `AkShareProvider(module=假模块)` 注入返回 DataFrame 的假接口；其余测试使用 `MockProvider`。
- 改动打分规则、采集流程或接口后，至少运行相关测试文件；提交前运行全部测试。
- 新增数据源时覆盖：单位换算、停牌 / 缺失字段、来源降级、数据不完整时拒绝。

## 安全注意事项

- 当前功能不需要任何密钥。将来若接入需要密钥的服务（付费行情、大模型），密钥只允许来自环境变量或本机密钥存储，**绝不**写入代码、配置 JSON、日志、`public_dict()`、接口响应或前端。
- 服务默认绑定 `127.0.0.1` 且无鉴权；写请求会校验 `Origin` 必须与 `Host` 同源。对外暴露前必须加认证、TLS、限流。
- 行情与资讯数据有各自的使用条款；本地个人研究不等于取得再分发许可。
- 严禁任何自动下单路径；未来若加执行功能，必须是独立、默认关闭、需人工确认的子系统。
- 不要让多个进程同时对同一个 SQLite 库执行采集。

## 已知边界（不要"顺手修复"）

- 全市场快照与板块数据无法回补历史，只能从开始使用的那天起逐日累积；相关图表在数据不足时显示为空是预期行为。
- 交易日历来自新浪接口，覆盖范围之外（例如交易所尚未公布的下一年）回退为"周一至周五"，`calendar_source` 会标明 `weekday_fallback`。
- 东方财富的部分接口在本项目的开发环境里经常失败，因此快照和日线优先使用新浪 / 腾讯，东方财富作为备用；涨停池只有东方财富一个来源，失败时按快照推算（`limit.source = "derived"`，没有封板时间和行业）。
- 资讯的分类、情感和重要度是关键词规则（`analysis/news_rules.py`），会有误判；个股关联按简称 / 代码匹配。
- 展望是规则打分，不是经过回测验证的策略。"历史相似"只统计基准指数自身的形态，样本不足 30 时不参与打分。
- 涨跌幅限制比例（`limit_ratio`）是近似规则，不识别新股上市首日、退市整理期等特殊情形。
- SQLite 迁移用 `PRAGMA user_version`（`storage/schema.py` 的 `MIGRATIONS`）。改表结构必须追加新迁移，不能修改已有迁移。
