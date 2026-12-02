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
| Quick / Deep model | `MiniMax-M2.7-highspeed` / `MiniMax-M2.7`（默认已是这个） |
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

**没覆盖的**（诚实清单）：

| 缺 | 原因 |
|---|---|
| **沪深公告** | 接口需**单独开通**（1000 元/年），账号无权限。公告**正文**本来就不在返回里，只有标题和 PDF 链接 |
| **研报摘要** | `research_report` 接口需单独开通（500 元/年）。现在拿到的是研报**标题+评级+预测数字**，没有摘要 |
| **A 股情绪** | 无等价接口（StockTwits/Reddit 对 A 股无意义）→ 情绪分析师在 A 股上会拿到 `NO_DATA_AVAILABLE` |
| **中国宏观** | 接口（`cn_gdp`/`cn_cpi`…）尚未接入，宏观工具仍走 FRED（**美国口径**） |
| **港股** | Tushare 用 5 位补零（`00700.HK`）、Yahoo 用 4 位（`0700.HK`），错的港股代码返回 0 行 → `NO_DATA_AVAILABLE`（失败方式安全，不会编数据） |

## 4. 架构

```
desk 侧（7 个模块 + 1 个注册表）
  tushare_symbols.py     标的归一化（保留 Tushare 的 .SH/.SZ 拼法）
  tushare_client.py      HTTP、错误码映射、限流、磁盘缓存、二分分页
  tushare_market.py      价格 + 指标（as-of 复权）
  tushare_statements.py  三大报表 + 财务指标
  tushare_news.py        研报 + 快讯
  tushare_indicators.py  13 个指标的名字与用法说明
  tushare_snapshot.py    引擎权威快照的运行时替换
  tushare_vendor.py      8 个方法的注册表 + install_tushare_vendor()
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

**路由规则**：`.SH`/`.SZ`/`.SS` 结尾的 ticker 自动用 `tushare_cn` 变体；其他 ticker 走原来的美股路径，**逐字节不变**。

**运行时替换**（两处）：引擎的权威快照 `get_verified_market_snapshot` 硬编码走 Yahoo、不经过 vendor 路由，
所以 desk 替换了它的**数据来源**（不是它的实现），让引擎自己渲染——分析师在两条路径上看到同一种结构。
引擎的私有名若消失则**降级**（不崩，记一条日志）。

## 5. 数据口径

这一节是读懂 A 股报告的关键。完整版见 `docs/tushare-a-share.md`。

**① 复权**：价格乘 `factor(day) / factor(as-of)`，基准因子是 **as-of 当天或之前最近一个交易日**生效的那个。
**绝不能用今天的因子**——除权会改写历史价格，那是前视偏差。报告里会写明调整基准。

**② 可见性**：报告期从**公告日**起才可见。每个数字都带它的公告日。
⚠️ 但数字本身是 Tushare **今天持有的版本**（`update_flag="1"`，已更正），**最初公告的值没有暴露、无法还原**。

**③ 两个市场不同源**：美股走 SEC EDGAR 的 XBRL，能取到"当时申报的值"；A 股做不到。
**跨市场的配对实验在数据时点口径上不对称**，解读时要记住。

**④ 期间跨度**：A 股季度是**年初至今累计**，不是单季。报告的每一行都标了自己的跨度（3/6/9/12 个月）。
资产负债表是**时点余额**，不是累计。

**⑤ 单位**：报表 元 → 报告里按**百万**；市值 万元 → **CNY**；股本 万股 → **股**；
成交量 手 → **股**；成交额 千元 → 元。每张表都标了自己的单位。

**⑥ 报告语言**：散文中文；**机器可读的行保留英文**（`**Rating**:`、`FINAL TRANSACTION PROPOSAL:`），
因为评级解析器只认那些标签——若模型不遵守，评级会静默变成 `REVIEW`。实测 MiniMax-M2.7 遵守。

## 6. 已知边界

| 边界 | 说明 |
|---|---|
| **公告/研报摘要要另买权限** | 见 §3。买 `research_report`（500 元/年）性价比最高——研报摘要是 LLM 真正吃得下的散文 |
| **快讯额度很小** | `major_news` 只有 **40 次/天、30 次/小时、20 次/分钟**。客户端撞上限会二分窗口重查；若某一天头条超过 800 条，则取最新的 800 条并**在答案里说明更早的可能缺失** |
| **价格/报表数据只取原始值** | 复权按 as-of 现算；报表存最新（更正后的）版本 |
| **列集不可依赖默认值** | Tushare 的默认列集当天变过（14 → 16 → 21），vendor 显式列出所需字段；响应缺列会被当错误而非短行 |
| **重复行** | 同一报告期可能返回多行相同数据，vendor 去重 |
| **调用慢** | 中位 1.5 秒/次；有磁盘缓存，同一查询不再重复打 API |
| **MiniMax 用 M2.7** | M3 间歇性截断报告（thinking 挤掉答案）；M2.7 实测 7/7 完整 |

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
| [`tushare-field-map.md`](tushare-field-map.md) | 实测契约：每个接口的真实字段、语义、单位、上限 |
| [`tushare-probe/`](tushare-probe/) | 13 份原始探测输出与脚本 |
| [`tushare-a-share-改造过程.md`](tushare-a-share-改造过程.md) | 改造过程记录 |
| [`superpowers/specs/2026-12-01-tushare-a-share-design.md`](superpowers/specs/2026-12-01-tushare-a-share-design.md) | 设计文档 |
| [`superpowers/plans/2026-12-01-tushare-a-share.md`](superpowers/plans/2026-12-01-tushare-a-share.md) | 实施计划（8 个任务） |
| [`superpowers/specs/2026-12-01-tushare-accumulating-store-design.md`](superpowers/specs/2026-12-01-tushare-accumulating-store-design.md) | 累积存储设计草案（**未实现**） |
