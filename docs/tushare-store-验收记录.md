# A 股累积存储的验收记录

> 一次对着**真厂商、真接口、真 run** 的验收（2026-12-02）。
> 记的是**验了什么、怎么验的、验出了什么**——包括没验到的。
> 设计见 `docs/superpowers/specs/2026-12-01-tushare-accumulating-store-design.md`，
> 计划见 `docs/superpowers/plans/2026-12-01-tushare-accumulating-store.md`，
> 用户指南见 `docs/tushare-a-share.md`。

## 1. 为什么需要这份记录

这个特性的每一条规则都是**只有跑起来才看得见**的：离线测试用假数据，测不出"厂商按公告日窗口
到底返回哪一版"，也测不出"一条畸形行会不会杀死整个 run"。

前三轮任务评审抓到的缺陷，**没有一条是"代码跑不通"**，全是这类：

| 缺陷 | 只有跑起来才看得见的原因 |
|---|---|
| 一条空标题的头条让整个 run 挂掉（裸 `ValueError` 穿出客户端） | 引擎路由对 `news` 类别不降级，直接重新抛出 |
| 名字的兜底让每个窗口多打一次厂商调用 | 要连着取三个窗口才数得出来 |
| 把头条接上存储反而**烧配额更凶**（3 次调用 vs 旧的 1 次） | 要数调用次数才知道 |
| 空回答被当成"已覆盖" → 之后那段时间静默残缺 | 要先让厂商回一次空，再取第二次 |
| 存储声称拥有它其实没有的区间（被丢过的行） | 要构造一条键字段缺失的行 |

所以最后要有一次**对着真东西**的验收。

## 2. 怎么复现

### 2.1 探针（各一条真调用）

```bash
cd /projects/glassbench/backend
TUSHARE_TOKEN=$(grep '^TUSHARE_TOKEN=' ../.env | cut -d= -f2-) ../.venv/bin/python -I tools/tushare_probe_store.py
TUSHARE_TOKEN=$(grep '^TUSHARE_TOKEN=' ../.env | cut -d= -f2-) ../.venv/bin/python -I tools/tushare_probe_statements.py
```

原始输出存档在 `docs/tushare-probe/`（`probe8` 宏观、`probe9` 报表窗口 ✓）。

### 2.2 两次真 run

**没有动正在服务的那个实例**（沙箱不允许杀一个不是本次启动的进程）→ **另起一个 8766 的实例**：

```bash
cd /projects/glassbench/backend
nohup /projects/glassbench/.venv/bin/python -m deskapp serve --port 8766 > /tmp/desk-verify.log 2>&1 &

curl -s -X POST http://127.0.0.1:8766/api/runs -H 'Content-Type: application/json' -d '{
  "tickers": ["600519.SH"], "trade_date": "2025-11-28", "analysts": ["market", "news"],
  "depth": 1, "deep_model": "MiniMax-M2.7", "quick_model": "MiniMax-M2.7-highspeed",
  "provider": "minimax-cn", "variant": "tushare_cn" }'
```

第二次把 `analysts` 换成 `["market", "fundamentals"]`（报表在那条路上）✓。
验完把 8766 那个实例停掉 ✓。

> **注意**：验收时 8765 上跑的还是旧代码 ✓ —— 新代码要重启那个服务才生效 ✓。

## 3. 真接口的事实

### 3.1 存储：目录、类型、只问缺口

| 验的 | 结果 |
|---|---|
| 目录名 | `600519.SH_贵州茅台` ✓（股票中文名进了文件夹 ✓） |
| 收盘价读回来还是数字 | `close: 1435.0 (float)` ✓ |
| 交易日读回来还是文本 | `trade_date: '20251103' (str)` ✓ |
| 成交量 | `vol: 30783.11 (float)` ✓ |
| **第二次取同一窗口** | **只请求了尾部 5 天** `[20251124, 20251128]` ✓，不是整个 28 天的窗口 ✓ |
| 确认区间 | `[20251101, 20251128]` ✓ |

> **探针自己先写错过一次**：请求里漏了 `ts_code` → API 返回的是整个市场（`688359.SH` ✓）→
> 撞上 6000 行的上限 → 被拆窗 → **"截断的回答不确认任何区间"因此被真实验证了一遍** ✓
> （第二轮果然重问整段 ✓）。探针已修 ✓。

### 3.2 报表：厂商按公告日窗口返回对应版本（**整个特性的合同**）

问 `income` 一个**公告日**窗口 `[20190101, 20251231]`：

| 接口 | 行数 | 公告日落在请求窗口内 |
|---|---|---|
| `income` | 40 | **40/40** ✓ |
| `balancesheet` | 38 | 38/38 ✓ |
| `cashflow` | 41 | 41/41 ✓ |

→ **厂商确实按窗口里的 `ann_date` 返回对应的那一版** ✓✓
（这是整个特性成立的前提：存储要攒的"版本"拿得到 ✓）。
`cashflow` 比 `income` 多一行，是字段映射表早就记过的**完全相同的重复行** ✓，存储按
(报告期, 公告日) 去重会把它吃掉 ✓。

**至今没有任何一个报告期带两个公告日**（0 个 ✓）——茅台还没有被重述过 ✓。
所以"版本并存"这件事**还没在真实数据上发生过** ✓：它要靠存储随时间积累才可能发生 ✓
（这正是这个特性存在的理由 ✓）。

### 3.3 财务指标：窗口框的是报告期，所以有一行的公告日在未来

`fina_indicator` 同一个窗口 → 48 行，其中 **47 行**的公告日在窗口内 ✓，
**多出来的那一行是 `end_date=20251231, ann_date=20260417`** —— 公告日在**未来** ✓。

→ 存储的窗口读**挡不住它**（这个接口的窗口框的是报告期 ✓）→ **vendor 自己的
`ann_date <= as_of` 过滤是这条路上唯一真正吃劲的一道** ✓✓（run 2 验证了 ✓，见 §4）。

## 4. 两次真 run 的点时证据

| run | 分析师 | 评级 | LLM / 工具调用 |
|---|---|---|---|
| `20261202-174144-600519.SH-e02e` | market + news | Underweight | 21 / 27 |
| `20261202-174913-600519.SH-613f` | market + fundamentals | Underweight | 20 / 21 |

**四个点时路径，逐个看**：

| 路径 | 证据 | 结论 |
|---|---|---|
| **三大报表** | 表头：`Tushare income announced on or before 2025-11-28: the version of each report that had been announced by then…` ✓；**五行的公告日全都 ≤ 2025-11-28** ✓（最新一行 2025-10-30 ✓） | ✓ 取的是当时已公告的那一版 |
| **财务指标** | 报的是**报告期 2025-09-30、公告日 2025-10-30** ✓ —— **不是** §3.3 里那行公告日 2026-04-17 的 2025-12-31 期 ✓ | ✓ 未来公告的期数被挡住 |
| **中国宏观** | 分析师引用：中国 CPI **+0.2%（2025-10）** ✓、PPI -2.1%（10 月 ✓）、GDP **5.2%（2025Q3）** ✓、M2 **8.2%（10 月 ✓）、SHIBOR 隔夜 1.314% ✓ | ✓ **恰好是 2025-11-28 当天已公布的那几期**：11 月 CPI 发布于 2025-12-15 ✓、Q4 GDP 发布于 2026-01-20 ✓，都还没公布 ✓ |
| **价格** | 报告写明"价格序列按 **2025-11-28 生效的复权因子**调整" ✓，并与引擎权威快照交叉核验过 ✓（收盘价 1450.50 ✓） | ✓ 用的是 as-of 当天生效的因子 |

## 5. 存储长什么样（两次 run 之后实测）

```
state/tushare_store/
  600519.SH_贵州茅台/          # 目录名 = 代码_中文名
    daily.csv  daily.index.json
    adj_factor.csv  adj_factor.index.json
    income.csv  balancesheet.csv  cashflow.csv  fina_indicator.csv
    daily_basic.csv  report_rc.csv        （各带一个 .index.json）
  _market/                     # 无标的归属的数据
    cn_cpi.csv  cn_ppi.csv  cn_gdp.csv  cn_m.csv  shibor.csv  major_news.csv
  symbols.json                 # 代码 → 目录
```

| 数据集 | 确认区间 | 行数 |
|---|---|---|
| `daily` / `adj_factor` | 20240501 – 20251128 | 384 |
| `income` / `balancesheet` / `cashflow` / `fina_indicator` | 20181130 – 20251128 | 28 |
| `daily_basic` | 20251113 – 20251128 | 12 |
| `report_rc` | 20251101 – 20251128 | 56 |
| `cn_cpi` / `cn_ppi` / `cn_m` | 20241024 – 20251128 | 14 |
| `cn_gdp` | 20240716 – 20251128 | 6 |
| `shibor` | 20241024 – 20251128 | 274 |
| `major_news` | 20251121 – 20251128 | 1599 |

整棵存储 **444 KB** ✓。

> `major_news` 的 **1599 行**说明它**撞了 800 行的上限** ✓ —— 客户端把窗口二分重查 ✓，
> 合并后有 1599 行 ✓。而这一段**仍被确认** ✓（头条例外 ✓）：头条接口只保留最新的行，
> 丢掉的那段**永远补不回来** ✓，反复重取只是白烧那个 40 次/天的配额 ✓。

## 6. 没验到的（诚实的边界）

- **版本并存还没在真实数据上发生过** ✓ —— 至今没有一个报告期带两个公告日 ✓。
  机制由测试钉住（§"重述场景"在终审里被**实跑**验证过 ✓）✓，但真实世界里还没发生过 ✓。
- **厂商会不会改一个已经公布的数**（宏观的数、某根 bar、某个因子）——
  **测不了** ✓。这类数据集的键里没有版本标记 ✓，所以厂商一改，存储里的值就被替换 ✓，
  更早的 as-of 会读到改后的数 ✓（指南 §4.7 与字段映射表都写明了 ✓）。
- **省了多少调用**：没有实测数字 ✓。能验证的说法是"同一窗口的第二次请求只问缺口" ✓（§3.1 ✓）。
- **报表接口会不会返回公告日落在窗口之外的行**：探针说不会（40/40 ✓），
  但那只是茅台一只 ✓。

## 7. 相关文件

- 存储层：`backend/deskapp/tushare_store.py` ✓
- 客户端接线：`backend/deskapp/tushare_client.py`（`call_stored` ✓）
- 五条数据路径：`tushare_market.py` / `tushare_statements.py` / `tushare_news.py` / `tushare_macro.py` ✓
- 探针：`backend/tools/tushare_probe_store.py`、`tushare_probe_statements.py`、`tushare_probe_macro.py` ✓
- 原始输出：`docs/tushare-probe/probe8-output.txt`、`probe9-output.txt` ✓
