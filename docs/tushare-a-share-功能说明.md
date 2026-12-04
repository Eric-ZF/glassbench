# Glassbench A 股功能说明

> 这是**最终做了什么**的说明：功能是什么、怎么用、数据口径如何、边界在哪。
> 改造过程见 [`tushare-a-share-改造过程.md`](tushare-a-share-改造过程.md)；
> 操作指南见 [`tushare-a-share.md`](tushare-a-share.md)（英文，含逐步操作）；
> 实测契约见 [`tushare-field-map.md`](tushare-field-map.md)。

---

## 1. 这是什么

Glassbench 原本只能研究美股。现在它能研究**沪深 A 股**：输入 `600519.SH`，一组 LLM agent 会用 Tushare 的
A 股数据（行情、三大报表、财务指标、券商研报、市场快讯）完成研究，产出评级、入场价、止损、仓位。

**不改动引擎任何文件**。引擎（`TradingAgents/`）是上游 clone，项目规矩是永远不改它；所有扩展都在 desk
侧（`backend/deskapp/`）写好、运行时注册进去。

## 2. 怎么用（三步）

**① 配 token**（一次性）

`.env` 里加一行：

```
TUSHARE_TOKEN=<你的 token>
```

token 在 Tushare Pro 拿（积分 15000 足够覆盖本功能用到的全部积分接口）。`.env` 权限须为 0600。

**② 建 run**

在 New run 对话框里：

| 字段 | 填什么 |
|---|---|
| Ticker | **带后缀**：`600519.SH` / `000001.SZ` / `600519.SS` |
| Provider | `MiniMax (CN)`（或 `MiniMax`；DeepSeek 亦可） |
| Quick / Deep model | `MiniMax-M3.1-Flash` / `MiniMax-M4`（默认已是这个） |
| 变体 | **不用选**——A 股标的会自动走 `tushare_cn` |

⚠️ **裸的 6 位代码（`600519`）不会自动走 Tushare 路径**，会落到美股路径然后查无此票。必须带后缀。

**③ 读报告**

报告在 `data/runs/<run id>/reports/` 下，桌面上也能看。**正文是中文**。

## 3. 覆盖了什么

| 引擎工具 | 数据来源 | 说明 |
|---|---|---|
| `get_stock_data` | `daily` + `adj_factor` | 按 **as-of 当天生效的复权因子**调整后的价格 |
| `get_indicators` | 同上 | 13 个指标，用 `stockstats` 算（与美股路径同一个库） |
| `get_fundamentals` | `daily_basic` + `fina_indicator` | 市值/PE/PB/换手/股息 + ROE/毛利率/负债率等 |
| `get_balance_sheet` | `balancesheet` | 资产负债表 |
| `get_cashflow` | `cashflow` | 现金流量表 |
| `get_income_statement` | `income` | 利润表 |
| `get_news` | `report_rc` | **券商研报**（按研报聚合，含评级、目标价、EPS 预测） |
| `get_global_news` | `major_news` | 全市场快讯 |
| `get_macro_indicators` | `cn_cpi`/`cn_gdp`/`cn_ppi`/`cn_m`/`shibor` | **中国口径**的宏观（CPI／GDP／PPI／M2／SHIBOR）；引擎问的其余指标会**明说"无中国口径"**（含是哪一种"没有"），**绝不拿美国值充数** |

**没覆盖的**（诚实清单）：

| 缺 | 原因 |
|---|---|
| **沪深公告** | 接口需**单独开通**（1000 元/年），账号无权限。公告**正文**本来就不在返回里，只有标题和 PDF 链接 |
| **研报摘要** | `research_report` 接口需单独开通（500 元/年）。现在拿到的是研报**标题+评级+预测数字**，没有摘要 |
| **A 股情绪** | 无等价接口（StockTwits/Reddit 对 A 股无意义）→ 情绪分析师在 A 股上会拿到 `NO_DATA_AVAILABLE` |
| **大部分宏观指标** | 中国**没有对应口径**：美国特有的（核心 PCE、VIX…）、Tushare **没有接口**的（失业率、工业生产、社会消费品零售）、**权限买不到**的（中债收益率曲线 `yc_cb`）、**口径不同**的（核心 CPI、实际 GDP）→ 宏观工具逐个明说，**不用美国值充数** |
| **港股** | Tushare 用 5 位补零（`00700.HK`）、Yahoo 用 4 位（`0700.HK`），错的港股代码返回 0 行 → `NO_DATA_AVAILABLE`（失败方式安全，不会编数据） |

## 4. 架构

```
desk 侧（9 个模块 + 1 个注册表）
  tushare_symbols.py     标的归一化（保留 Tushare 的 .SH/.SZ 拼法）
  tushare_client.py      HTTP、错误码映射、限流、二分分页、存储接线
  tushare_store.py       本地累积存储（按标的 + 数据集落盘）
  tushare_market.py      价格 + 指标（as-of 复权）
  tushare_statements.py  三大报表 + 财务指标
  tushare_news.py        研报 + 快讯
  tushare_macro.py       中国宏观口径（宏观工具走 Tushare 时用）
  tushare_indicators.py  13 个指标的名字与用法说明
  tushare_snapshot.py    引擎权威快照的运行时替换
  tushare_vendor.py      方法注册表 + install_tushare_vendor()
        │ 启动时注册（lifespan 里，与 load_keys() 并排）
        ▼
引擎（不改动）
  dataflows/router.py    VENDOR_METHODS[method][vendor] —— 按 tool_vendors 路由
  agents/context.py      语言指令注入到 11 个 agent
        │ 每个 run 的配置
        ▼
desk 侧
  runconfig.py           CURRENT_CONFIG contextvar —— 每 run 隔离，两个并发 run 互不干扰
```

**本地累积存储**（`state/tushare_store/<代码>_<名字>/<数据集>.csv` + 一个索引）：
每个标的的每个数据集攒在一个地方，**先读本地、只向厂商请求缺口** ✓。
CSV 的表头是字段名、行按日期升序、人能直接看；索引记**已确认的区间**、行数与每个字段的类型 ✓。
存的是**原始数据**（原始 bar、原始复权因子、报表的每一个公告日版本）✓，
复权价和"取哪一版"都在取数时按 as-of 现算 ✓。
**覆盖区间记的是"问过并拿到完整回答的区间"** ✓ —— 撞到接口行数上限的回答、
被丢过行的回答、一行都没有的回答，都**不确认**任何区间 ✓
（**例外：市场头条**——它只保留最新的行，丢掉的那段永远补不回来，确认它才不白花配额 ✓）。
（宁可多花一次调用，不可静默丢数据 ✓。）

**路由规则**：`.SH`/`.SZ`/`.SS` 结尾的 ticker 自动用 `tushare_cn` 变体；其他 ticker 走原来的美股路径，**逐字节不变**。

**运行时替换**（两处）：引擎的权威快照 `get_verified_market_snapshot` 硬编码走 Yahoo、不经过 vendor 路由，
所以 desk 替换了它的**数据来源**（不是它的实现），让引擎自己渲染——分析师在两条路径上看到同一种结构。
引擎的私有名若消失则**降级**（不崩，记一条日志）。

## 5. 数据口径

这一节是读懂 A 股报告的关键。完整版见 `docs/tushare-a-share.md`。

**① 复权**：价格乘 `factor(day) / factor(as-of)`，基准因子是 **as-of 当天或之前最近一个交易日**生效的那个。
**绝不能用今天的因子**——除权会改写历史价格，那是前视偏差。报告里会写明调整基准。

**② 可见性**：报告期从**公告日**起才可见。每个数字都带它的公告日。
**本地存储按 (报告期, 公告日) 存下每一个版本**：某期被重述后，今天再取会带**新的公告日**，
旧版仍在库里 → **as-of 取到的是"as-of 当天已公告的那一版"**，不是今天更正版 ✓。
⚠️ **代价**：某一期若**在本机第一次取到之前就已被重述**，库里只有更正后的那一版
（公告日晚于 as-of）→ 那一期在更早的 as-of 下**没有行**。桌面**不退回更正版**——
那含 as-of 当天还不存在的信息，用它就是未来函数。
⚠️ 厂商侧**取不到"调整前原版"**：实测 `report_type=5` 在 7 个标的里 6 个返回 0 行，
唯一有 2 行的数值与最新版完全相同 → **并存完全靠存储随时间积累**。

**③ 两个市场现在同口径**：美股走 SEC EDGAR 的 XBRL（当时申报的值），
A 股走**当时已公告的那一版** → **两个市场在同一个时点口径上** ✓。
披露习惯仍不同：A 股季度是年初至今累计，且两边的公告日历不同 ✓。

**④ 期间跨度**：A 股季度是**年初至今累计**，不是单季。报告的每一行都标了自己的跨度（3/6/9/12 个月）。
资产负债表是**时点余额**，不是累计。

**⑤ 单位**：报表 元 → 报告里按**百万**；市值 万元 → **CNY**；股本 万股 → **股**；
成交量 手 → **股**；成交额 千元 → 元。每张表都标了自己的单位。

**⑥ 报告语言**：散文中文；**机器可读的行保留英文**（`**Rating**:`、`FINAL TRANSACTION PROPOSAL:`），
因为评级解析器只认那些标签——若模型不遵守，评级会静默变成 `REVIEW`。实测 MiniMax 遵守。

**⑦ 宏观的发布滞后**：Tushare 的宏观接口**不带公布日**（只有期间与数值），
FRED 那边的 `realtime_start`/`realtime_end` 没有对应物 → **桌面自己带一条发布滞后规则**：
月度期末 **+15 天**、季度期末 **+20 天**、日度 **+1 天** ✓。
as-of 当天还没公布的期数**不出现在答案里** ✓（那是没有公布的信息，就是未来函数 ✓）。
规则是近似的（官方日历在 9 号到 15 号之间动），所以**宁可偏晚**：晚几天只是少一个数据点，
早几天就是把未来信息带进历史分析 ✓。答案里每个期间都带着它的可见日 ✓。

## 6. 已知边界

| 边界 | 说明 |
|---|---|
| **公告/研报摘要要另买权限** | 见 §3。买 `research_report`（500 元/年）性价比最高——研报摘要是 LLM 真正吃得下的散文 |
| **快讯额度很小** | `major_news` 只有 **40 次/天、30 次/小时、20 次/分钟**。客户端撞上限会二分窗口重查；若某一天头条超过 800 条，则取最新的 800 条并**在答案里说明更早的可能缺失** |
| **价格/报表数据只取原始值** | 复权按 as-of 现算；报表**按 (报告期, 公告日) 存每一个版本**，as-of 取当时已公告的那一版 |
| **列集不可依赖默认值** | Tushare 的默认列集当天变过（14 → 16 → 21），vendor 显式列出所需字段；响应缺列会被当错误而非短行 |
| **重复行** | 同一报告期可能返回多行相同数据，vendor 去重 |
| **调用慢** | 中位 1.5 秒/次；有**本地累积存储**，同一窗口不再重复打 API |
| **MiniMax 中国端点换过模型** | 现在是 **M3.1-Flash**（quick）/ **M4**（deep）；旧的 M2.x / M3 id 已下线。**钱按人民币记** ✓，缓存按缓存价算 ✓ |

## 7. 与美股路径的关系

- **美股路径逐字节不变**：不选 `tushare_cn` 的 run，行为与改造前完全一致
- **两个 run 可以同时跑**（一个 A 股一个美股），互不干扰——变体配置走 contextvar 隔离
- **报告语言是全局的**：现在**美股 run 的报告也是中文**（散文），这是"全局默认中文"这个选择的直接后果
- **章节标题是英文的**（`# Trading Analysis Report`、`I. Analyst Team Reports`）：在引擎 `reporting.py` 里硬编码，
  按"只译散文"的选择没动

## 8. 文档索引

| 文档 | 内容 |
|---|---|
| [`tushare-a-share.md`](tushare-a-share.md) | 操作指南（英文）：逐步操作、数字的含义、各种坑 |
| [`user-guide.md`](user-guide.md) | **使用手册（中文）**：run 与 backtest 的完整用法（这一版） |
| [`a-share-user-guide.md`](a-share-user-guide.md) | **用户手册（中文）**：怎么用 Glassbench 跑 A 股研究和回测，含回测目前的限制 |
| [`tushare-field-map.md`](tushare-field-map.md) | 实测契约：每个接口的真实字段、语义、单位、上限 |
| [`tushare-probe/`](tushare-probe/) | 原始探测输出与脚本 |
| [`tushare-a-share-改造过程.md`](tushare-a-share-改造过程.md) | 改造过程记录 |
| [`tushare-store-验收记录.md`](tushare-store-验收记录.md) | 累积存储的验收记录：真接口、真 run 的证据，以及没验到的边界 |
| [`superpowers/specs/2026-12-01-tushare-a-share-design.md`](superpowers/specs/2026-12-01-tushare-a-share-design.md) | 设计文档 |
| [`superpowers/plans/2026-12-01-tushare-a-share.md`](superpowers/plans/2026-12-01-tushare-a-share.md) | 实施计划（8 个任务） |
| [`superpowers/specs/2026-12-01-tushare-accumulating-store-design.md`](superpowers/specs/2026-12-01-tushare-accumulating-store-design.md) | 累积存储设计 |
| [`superpowers/plans/2026-12-01-tushare-accumulating-store.md`](superpowers/plans/2026-12-01-tushare-accumulating-store.md) | 累积存储实施计划（7 个任务） |
