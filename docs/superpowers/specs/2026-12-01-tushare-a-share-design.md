# Tushare A 股数据源接入 — 设计文档

日期：2026-12-01
状态：待批准

## 1. 意图与背景

Glassbench 现有 117 个 run **全部是美股**（NVDA 43、AAPL 28、MSFT 11、PFE 6、INTC 6…），A 股研究完全空白。
缺的不只是行情，更是**基本面**：SEC EDGAR 只收美股 XBRL，Yahoo 对 A 股只有粗粒度行情，FRED 只有美国宏观。
Tushare 是 A 股数据的行业标准，账号 15000 积分，全接口可用。

本设计让 Glassbench 能对 A 股标的（`600519.SH` / `000001.SZ`）跑完整的多智能体分析链路。

## 2. 目标 / 非目标 / 反目标

### 目标

1. A 股标的能在 New run 里跑完整链路：行情 → 技术指标 → 基本面 → 三大报表 → 公告/新闻
2. 时点正确：只使用 `as_of_date` 当时**已经公布**的数据，不引入未来函数
3. **不改坏美股链路**：不选新变体的 run，行为与今天逐字节一致；已有 117 个 run 的可复现性不受影响
4. **零新增 pip 依赖**
5. 数据缺失时走引擎既有的 `NO_DATA_AVAILABLE` 哨兵，不让分析师编数字

### 非目标（本期不做）

| 不做 | 原因 |
|---|---|
| AI Hedge Fund 引擎接 Tushare | 数据层是另一套接口（`FreeDataClient`），工作量翻倍；后置为 Phase 3 |
| Vibe-Trading 引擎 | 只支持 ollama/deepseek，数据层不在 Glassbench 内 |
| A 股情绪数据 | 无等价数据源（StockTwits / Reddit 对 A 股无意义） |
| 美股用 Tushare | Tushare 美股只有 `us_daily`，没有财报/新闻/情绪/宏观，覆盖不了任何未覆盖的品类 |
| 完全还原"当时"的财报值 | A 股财报会追溯调整，技术上做不到（见 §6.3） |

### 反目标（做到即算失败）

- 引入未来函数：用**今天**的复权因子或财报值计算历史价格
- 让混合来源的数据混入同一个 run 而无从追溯（每个数字必须能说清来自哪个源）
- 改动 TradingAgents clone

## 3. 约束

### 3.1 Glassbench 不改 TradingAgents clone（硬约束）

`TradingAgents/` 是独立的上游 clone（`TauricResearch/TradingAgents`），在 glassbench 的 `.gitignore` 里。
`variants.py` 的 docstring 明确写着 "The TradingAgents clone is never edited"——所有扩展都在运行时注入。

`variants.py:142` 已有现成的注入范例：

```python
from tradingagents.dataflows import router as interface
for vendor, fn in list(interface.VENDOR_METHODS["get_fundamentals"].items()):
    interface.VENDOR_METHODS["get_fundamentals"][vendor] = _with_valuation(fn, vendor)
```

**因此 Tushare vendor 全部代码写在 glassbench 侧**，运行时注册进 `VENDOR_METHODS`。

### 3.2 vendor 链是显式的，不静默回退

`router.py:216-224` 注释："The configured vendor list IS the chain: we do NOT silently fall back to vendors the user did not choose (#988/#289)"——因为那会让数据来自意料之外的源，造成跨 vendor 不一致。

### 3.3 引擎配置是进程级的，必须走 contextvar 隔离

`runconfig.py` 文档串：引擎把数据配置放在一个进程级 dict 里，**一个 run 设的 `tool_vendors` 会留给之后所有 run**。Desk 一次跑两个 run 对比变体，那就是受污染的实验（2026-09-19 发生过一次配对实验污染）。

`install_run_config()` 把所有引擎模块的 `get_config` 重绑到 `CURRENT_CONFIG` contextvar，已提供 per-run 隔离。新变体必须走这条路径。

### 3.4 变体是实验装置，一个变体只改一件事

`variants.py` docstring："A variant changes one thing, so a run can be compared with the stock framework on the same ticker and date."

## 4. 方案选型

| 路线 | 内容 | 判断 |
|---|---|---|
| **3：先 spike 验证** | 直连 Tushare 探测字段结构、时点还原能力、限流实测 | **采纳（精简版）**。积分已知 15000，不必再探；但字段结构必须实测才能写 vendor，而"追溯调整偏差有多大"是本设计唯一的方法论未知，必须量化 |
| **1：只做 TradingAgents 引擎** | `tushare` vendor + 一个变体 + token 接线 | **采纳**。覆盖 101/117 的 run，范围可控 |
| **2：两条链路都接** | 再加 AI Hedge Fund 的 `TushareClient` | 后置为 Phase 3。路线 1 之后随时可叠加，不做也不阻塞 |

路线 1 → 路线 2 是增量关系，反过来（先做完两条再发现设计错误）是纯浪费。

## 5. 总体架构

```
                    ┌─────────────────────────────────────────┐
   New run          │  deskapp (glassbench)                    │
   (选变体           │   variants.py    VARIANTS["tushare_cn"]   │
    "Tushare A 股")  │   settings.py    engine_config() 设      │
        │           │                  tool_vendors            │
        ▼           │   api.py         install_tushare_vendor() │
   POST /api/runs    └───────────────┬──────────────────────────┘
                                    │ 运行时注入
                                    ▼
              ┌──────────────────────────────────────────────┐
              │  TradingAgents clone（不修改）                 │
              │   dataflows/router.py  VENDOR_METHODS         │
              │     get_stock_data        → +"tushare"        │
              │     get_indicators        → +"tushare"        │
              │     get_fundamentals      → +"tushare"        │
              │     get_balance_sheet     → +"tushare"        │
              │     get_cashflow          → +"tushare"        │
              │     get_income_statement  → +"tushare"        │
              │     get_news              → +"tushare"        │
              └───────────────┬──────────────────────────────┘
                              │ route_to_vendor("tushare")
                              ▼
              ┌──────────────────────────────────────────────┐
              │  glassbench/deskapp/tushare/                │
              │   client.py    POST api.tushare.pro          │
              │                限流 / 缓存 / 错误映射         │
              │   market.py    日线 + 复权（时点）            │
              │   indicators.py 技术指标                      │
              │   fundamentals.py 三大表 + fina_indicator     │
              │   news.py      公告 + 新闻                   │
              │   symbols.py   .SH/.SZ 归一化                 │
              └──────────────────────────────────────────────┘
```

数据流的关键性质：

- `tool_vendors` 按**方法**配置（引擎既有粒度），per-run 隔离（contextvar）
- 变体不选 = `tool_vendors` 不含 tushare = 现有美股链路**逐字节不变**
- 选了变体但标的是美股 → Tushare 返回"无此标的" → 引擎的 `NoMarketDataError` → `NO_DATA_AVAILABLE` 哨兵（这是期望行为，不是 bug）

## 6. 设计

### 6.1 注入与接线

**`backend/deskapp/tushare_vendor.py`**（新增）——运行时注册：

```python
def install_tushare_vendor() -> int:
    """把 Tushare vendor 注册进引擎的 VENDOR_METHODS。不修改 clone。"""
    from tradingagents.dataflows import router as interface
    n = 0
    for method, fn in TUSHARE_METHODS.items():
        interface.VENDOR_METHODS.setdefault(method, {})["tushare"] = fn
        n += 1
    return n
```

在 `api.py` 启动路径上调用（与 `load_keys()` 并列，早于任何 run）。

**`backend/deskapp/settings.py`**（修改）：

- `KEY_ALLOWLIST` 加 `TUSHARE_TOKEN`（它是 token 不是 key，命名要区分）
- `engine_config()` 新增分支：

```python
if variant == "tushare_cn":
    cfg["tool_vendors"] = {m: "tushare" for m in TUSHARE_METHODS}
```

**`backend/deskapp/variants.py`**（修改）——`VARIANTS` 加一项：

```python
"tushare_cn": {"label": "Tushare A 股", "detail": "行情、财报、公告走 Tushare（中国版端点）。仅适用于 A 股标的（.SH/.SZ）；美股标的请用默认变体。"},
```

前端**无需改动**：`api.ts:45` 的 `variants?: Record<string, {label, detail}>` 是通用映射，`/api/meta` 下发后自动出现在变体下拉里。

### 6.2 Tushare API 映射

| 引擎工具 | Tushare 接口 | 说明 |
|---|---|---|
| `get_stock_data` | `daily` + `adj_factor` | 日线；复权因子按 as-of 取，见 §6.3 |
| `get_indicators` | `daily` 派生 | 与 yfinance 版同口径（引擎会自己算指标，vendor 提供价格窗口） |
| `get_fundamentals` | `daily_basic` + `fina_indicator` | PE/PB/PS、总市值、ROE/毛利率/负债率 |
| `get_balance_sheet` | `balancesheet` | 资产负债 |
| `get_cashflow` | `cashflow` | 现金流量 |
| `get_income_statement` | `income` | 利润表 |
| `get_news` | `announcement` + `news` | 公告优先（公告是 A 股的主信息源） |
| （辅助） | `trade_cal` | A 股交易日历，判定 as_of_date 是否交易日 |

### 6.3 时点正确性（本设计最关键的部分）

这是本项目的方法论内核（`sec_edgar._as_of()` 按 `filed <= as_of_date` 取当期最新版本；`pit_valuation` 变体也为此存在）。A 股有三类时点陷阱：

#### (a) 复权因子 —— 必须按 as-of 取

用**今天**的复权因子去算 2024 年的价格 = 前视偏差（分红除权会改写历史价）。
→ `adj_factor` 按交易日发布，取 `ts <= as_of_date` 的最新一条做复权，与"当时可见"一致。

#### (b) 财报公告日 —— 可还原

`income` / `balancesheet` / `cashflow` 带 `ann_date`（公告日）与 `f_ann_date`。
→ 过滤 `ann_date <= as_of_date`，挡掉"当时还没公告"的数据。

#### (c) 追溯调整 —— **不可还原，接受并标注**

公司若在 2025-08 追溯调整了 2025-03 的数据，今天查到的就是调整后的值，而 2025-05-01 当时看到的是调整前的值。
Tushare 不提供历史版本快照，**无法还原**。

处理方式（不假装能做到）：
1. 仍按 `ann_date <= as_of_date` 过滤（挡住整期的未来数据）
2. 返回文本里**标注每期的公告日期**，让分析师知道这个数字是哪天公布的
3. 在 run 的事件日志里记录这个偏差（像 `variant.applied` 那样）
4. 在 `docs/tushare-a-share.md` 里写明：**A 股报表的数值是"截至今天追溯调整后的值"，与"当时所见的值"可能有出入**；做点时研究时以公告日为准，不要把跨期比较当作严格点时事实

#### (d) 交易日历

A 股节假日与美国不同。用 `trade_cal` 判定 as_of_date 是否交易日，并按交易日（而非自然日）计算 look_back 窗口。

### 6.4 缓存与限流

- 缓存目录：`state/cache/tushare/`，文件名含 api 名、symbol、参数哈希（含 as_of_date —— 不同 as_of 的结果不同，不能共用）
- 格式：原始 JSON（Tushare 返回 records dict，JSON 比 CSV 通用）
- TTL：日线类长缓存；财报类按 `ann_date` 缓存（新公告才失效）
- 仿 `vendors/yahoo/ohlcv.py:190` 的模式，含"空缓存视为 miss 重取"的防毒化处理
- 限流：15000 积分下单接口通常 500~1000 次/分钟。加最小请求间隔 + 指数退避重试，缓存命中后基本不触发

### 6.5 错误映射

| 情况 | 抛出 | 引擎行为 |
|---|---|---|
| token 未配置 | `VendorNotConfiguredError` | 链上下一个 vendor；或报"未配置"清晰错误 |
| 该标的 Tushare 无数据（如美股） | `NoMarketDataError` | `NO_DATA_AVAILABLE` 哨兵（`router.no_data_available()`） |
| 接口不可达 / 限频 | `VendorUnavailableError` | 链上下一个 vendor |
| 字段结构异常 | `VendorUnavailableError` | 同上，**不返回半截数据** |

关键：失败时**不能**返回空字符串或部分字段——分析师会拿它编数字。

### 6.6 依赖

**零新增依赖**。用项目已有的 `requests`（`dataflows/net.py` 已在用）直接 POST `https://api.tushare.pro`。
**不装 `tushare` pip 包**——它只是 requests+pandas 的封装，却带来一堆传递依赖，且其内部重试/缓存策略会与本项目的缓存层打架。

## 7. 文件清单

**新增**

```
backend/deskapp/tushare_vendor.py      运行时注册 + 7 个 vendor 函数
backend/deskapp/tushare_client.py      HTTP/缓存/限流/错误映射
backend/deskapp/tushare_symbols.py     .SH/.SZ 归一化（保留 Tushare 拼法）
backend/tests/test_tushare.py          离线测试（固定 JSON 样本，不打网络）
docs/tushare-a-share.md                用户向用法说明（含已知偏差）
```

**修改**

```
backend/deskapp/settings.py            KEY_ALLOWLIST + engine_config() 变体分支
backend/deskapp/variants.py            VARIANTS 加一项
backend/deskapp/api.py                 启动时 install_tushare_vendor()
.env.example                           TUSHARE_TOKEN=
```

**不改**：TradingAgents clone、前端源码、既有 run 数据。

## 8. 实施顺序

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0 探测** | 直连 Tushare 拉一次各接口，打印字段名与样例；对同一 report period 用两个不同 as_of 查询，量化追溯调整偏差 | 拿到字段映射表 + 偏差数字 |
| **P1 vendor** | `tushare_client.py` + 7 个函数 + 符号归一化 + 离线测试 | 离线测试通过；函数签名与引擎契约一致 |
| **P2 接线** | 注册 + 变体 + token + 文档 | 离线跑通一个 A 股标的的完整链路，事件日志有 variant.applied |
| **P3 AIHF** | `FreeDataClient` 同接口的 Tushare 版 | （后置，视 P2 结果决定） |

P0 是纯探测脚本，不进产品代码；它的产物（字段映射）是 P1 的输入。

## 9. 未决问题

1. **TUSHARE_TOKEN 需要用户提供**——注册 Tushare 账号拿 token，放进 `.env` 的 `TUSHARE_TOKEN=`。
2. **P0 的追溯调整偏差数字**会决定 §6.3(c) 的处理是否够用。若偏差大到让 A 股报表无法用于点时研究，需要在文档和 UI 上更醒目地标注，甚至把"报表"类工具在 A 股标的上默认关闭。

## 10. 验收标准

- 选 "Tushare A 股" 变体，跑 `600519.SH`：行情、三大表、财务指标、公告均返回非空且带时点标注
- 同一个 run 的事件日志里，每个数据调用都能说清来源 vendor 与 as-of 过滤条件
- 不选变体跑 `NVDA`：`/api/runs` 的行为与改动前完全一致（现有 117 个 run 的复现不受影响）
- A 股报表的每个数字带公告日期；`docs/tushare-a-share.md` 写明追溯调整偏差
- 缺失数据时返回 `NO_DATA_AVAILABLE`，不返回半截字段
- `pip list` 无新增依赖
