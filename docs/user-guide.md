# Glassbench 使用手册：run 与 backtest

> 面向这一版 desk（2026-12）。写的是**怎么用**，不是代码怎么实现。
> 数字口径、局限和证据在别的文档里，见 §7。

---

## 0. 三十秒版

- **要一次研究** → 开 <http://127.0.0.1:8765> → **New run** → 填代码、日期、分析师、模型 → **Start run** ✓
- **要一段历史的表现** → 用 **backtest**：建一批 run，再把决策回放成收益 ✓（**新建要走接口** ✓，§3.2 ✓）
- **A 股不用选任何东西** ✓：代码以 `.SH`/`.SZ`/`.SS` 结尾就自动走 Tushare ✓（§2.6 ✓）

---

## 1. 准备

### 1.1 配 key

仓库根目录的 `.env` ✓。**只读这里列出的变量名** ✓，值不会进浏览器 ✓。

| 变量 | 干什么 | 少了会怎样 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 默认的模型 provider | 跑不了 run |
| `MINIMAX_CN_API_KEY` | MiniMax 中国端点 | 选它就报缺 key |
| `TUSHARE_TOKEN` | **A 股必需** ✓ | A 股路径直接报错 ✓ |
| `FRED_API_KEY` | 美股的宏观 | 宏观那一步取不到数 |
| `OLLAMA_BASE_URL` | 本地模型 | 选了本地模型就找不到服务 |

### 1.2 起服务

```bash
cd /projects/glassbench/backend
python -m deskapp serve          # 或仓库根目录的 ./glassbench.sh
```

起来之后在 <http://127.0.0.1:8765> ✓。

---

## 2. Run：一次研究

### 2.1 界面上怎么跑

点 **New run** ✓，填五样东西 ✓：

| 字段 | 怎么填 | 说明 |
|---|---|---|
| **Framework** | TradingAgents | A 股用这个 ✓ |
| **Tickers** | `600519.SH`，多个用逗号分隔 | **多个代码 = 多个独立 run** ✓（一次最多两个并行 ✓） |
| **Analysis date** | 分析日 | **它决定这次研究"知道多少"** ✓，见 §2.4 ✓ |
| **Analysts** | 勾选 | 四个：**Market / Sentiment / News / Fundamentals** ✓ |
| **Debate rounds** | 1 / 2 / 3 | 1 最省 ✓，3 最深也最贵 ✓ |
| **Provider + 两个模型** | 下拉 + 两个输入框 | quick 负责读与辩论 ✓，deep 负责两个经理的裁决 ✓ |

**Bull / Bear / 研究经理 / 交易员 / 风险团队 / 组合经理总是会跑** ✓（不归你勾选 ✓）。

### 2.2 命令行

```bash
cd /projects/glassbench/backend
python -m deskapp run 600519.SH \
  --date 2025-11-28 \
  --analysts market,fundamentals \
  --depth 1 \
  --provider minimax-cn \
  --deep-model MiniMax-M2.7 \
  --quick-model MiniMax-M2.7-highspeed
```

事件会一行行打出来 ✓（`时间 事件类型 agent 细节` ✓）。

> `--provider` / `--deep-model` / `--quick-model` 都有默认值（DeepSeek ✓），
> **不写就用默认值** ✓——而默认的 DeepSeek 需要 `DEEPSEEK_API_KEY` ✓。

### 2.3 接口

```bash
curl -X POST http://127.0.0.1:8765/api/runs -H 'Content-Type: application/json' -d '{
  "tickers": ["600519.SH"],
  "trade_date": "2025-11-28",
  "analysts": ["market", "fundamentals"],
  "depth": 1,
  "deep_model": "MiniMax-M2.7",
  "quick_model": "MiniMax-M2.7-highspeed",
  "provider": "minimax-cn",
  "variant": ""
}'
# → {"run_ids": ["20261203-222618-600519.SH-6e7e"]}
```

### 2.4 一个 run 里发生了什么

1. 四个分析师各自调工具取数、读数、写报告 ✓
2. Bull 和 Bear 就着两份报告辩论（**Debate rounds** 轮 ✓）
3. 研究经理出方向 ✓；交易员给**入场价 / 止损 / 仓位** ✓
4. 风险团队（激进 / 保守 / 中性）各给一套 ✓；组合经理裁决 ✓
5. 产出**评级、方向、入场价、止损、仓位** ✓

**Analysis date 是整条链的支点** ✓：价格按**那一天生效的复权因子** ✓，
报表只取**那一天之前已公告的版本** ✓，宏观只给**那一天之前已公布**的期数 ✓。
选一个历史日期，这次 run 就是一次"当时能做的研究" ✓。

### 2.5 结果在哪

| 位置 | 内容 |
|---|---|
| **Runs** 列表 → 点开一次 run | 五个阶段（Analysts / Research / Trading / Risk / Portfolio）✓ |
| `data/runs/<run_id>/reports/` | 每个阶段的报告 ✓ + `complete_report.md` / `.html`（整篇）✓ |
| `data/runs/<run_id>/tool_outputs/` | 工具的**原始输出** ✓（价格表、报表表……✓） |
| `data/runs/<run_id>/events.jsonl` | 事件流 ✓（模型思考、工具调用 ✓） |
| `data/runs/<run_id>/state.json` | 这一次的结构化状态 ✓ |
| **Runs 数据库**（`data/desk.db` ✓） | 历史、评级、成本、事件 ✓ |

界面上的 **Runs** 页可以按代码、日期、评级筛 ✓，也能导出 `runs.csv` ✓。

### 2.6 A 股：自动接上，不用选

代码以 `.SH` / `.SZ` / `.SS` 结尾 → 自动切到 Tushare 路径 ✓：

- 价格、复权因子、指标、引擎权威快照 → **Tushare** ✓
- 三大报表、财务指标 → **Tushare** ✓
- 新闻 → **Tushare 的券商研报 + 市场快讯** ✓
- 宏观 → **Tushare 的中国序列** ✓（不是 FRED 的美国口径 ✓）

**代码怎么写**：`.SH` 和 `.SS` 都认 ✓（`.SS` 会自动转成 `.SH` ✓），
深市 `.SZ` ✓ 两边一样 ✓。美股代码仍然走原来那条路 ✓。
**命令行也一样** ✓（`python -m deskapp run 600519.SH …` 走 Tushare 路径 ✓）——
不切过去的话，那个日期的价表会被**今天**的除权改写过 ✓，那正是这套存储要杜绝的事 ✓。

口径和坑见 [`tushare-a-share.md`](tushare-a-share.md)（英文）和
[`tushare-a-share-功能说明.md`](tushare-a-share-功能说明.md)（中文）✓。

### 2.7 变体（做对照实验用）

变体一次只改**一个东西** ✓，这样"结果不同"才能归因到那一个东西 ✓。
跑法与普通 run 一样 ✓，多一个 `variant` 字段 ✓：

| variant | 改了什么 |
|---|---|
| `""`（默认） | 原样的 Stock 框架 ✓ |
| `prompt_pre1196` | 经理的措辞换回旧版 ✓ |
| `units_labeled` | 给两个百分比标上单位 ✓ |
| `pit_valuation` | 过去日期的估值换成"当时申报的" ✓ |
| `edgar_statements` / `edgar_valuation` | 报表换成 SEC 申报的那一版 ✓ |
| `tushare_cn` | A 股路径 ✓（A 股代码自动选 ✓） |

**只有 A 股路径没有"美股对照版"** ✓ —— 做 A 股的对照实验要自己造变体 ✓。

### 2.8 钱花在哪

- **模型 token 是主要开销** ✓：一次四分析师 run 约 6 美分（DeepSeek ✓），
  Debate rounds 从 1 加到 3 会明显变贵 ✓
- **数据调用几乎不花钱** ✓：同一个标的查过的数据存在本地 ✓（§4 ✓），
  第二次跑只向厂商请求缺口 ✓

---

## 3. Backtest：一段历史的表现

### 3.1 它是什么

两步，**都在本地** ✓：

1. **决策**：在一批日期上真的跑 run ✓（每次都是完整的 run ✓，进 runs 表 ✓，标 `purpose=backtest` ✓）
2. **回放**：把这些决策变成持仓、成交、成本、收益 ✓（**不调模型** ✓，免费 ✓）

### 3.2 建一个（页面上建）

界面上的 **Backtests** 页右上角有一个 **New backtest** ✓（还没有回测时，空状态里也有一个 ✓）——
**在页面上填表就能建** ✓，**不用走接口** ✓。

表里的字段：

| 字段 | 说明 |
|---|---|
| Name | 自动生成（`600519.SH · 2024-06-01→2025-11-28` ✓）——改了代码或日期会跟着变 ✓，自己改过就不动了 ✓ |
| Tickers | 逗号分隔 ✓；A 股写 `.SH`/`.SS` ✓（`variant` 不暴露 ✓，A 股自动选 ✓，和 New run 一致 ✓） |
| Start / End | 回测覆盖的区间 ✓（默认 start = 一年前 ✓、end = 今天 ✓） |
| Sample | **可选** ✓：在周网格上均匀取 n 个日期做试点 ✓（含首尾 ✓，**试点跑过的 run 后面能复用** ✓）——第一次强烈建议先试点 ✓ |
| Analysts / Debate rounds | 和 New run 同一套 ✓；轮数越深越贵 ✓ |
| Provider · Models | 和 New run 同一套 ✓（回测早先是写死 DeepSeek 的 ✓，现在能选 ✓） |
| Budget (USD) | **硬预算** ✓：再跑一次就会超就不再提交 ✓，`note` 里写明花掉多少 ✓ |

表的下半部分有一行**预览** ✓：**要跑多少次 run、大概要多少钱** ✓，
并给一个**建议预算** ✓（预估 × 1.3 ✓，留一点余量 ✓）——
**预算在建的时候定死、改不了** ✓，所以先看一眼再定 ✓。
（**你改过预算之后，预览就不再覆盖它** ✓。）

两个按钮：**Create backtest** ✓（建完停在列表 ✓）和 **Create and start** ✓（建完直接开跑 ✓）。
**表单本身不跑任何回测** ✓ —— 只有点了 "Create and start" 才会开跑 ✓。

**也可以走接口** ✓（脚本化、或者要建变体对比时用 ✓）：

```bash
curl -X POST http://127.0.0.1:8765/api/backtests -H 'Content-Type: application/json' -d '{
  "name": "茅台 2024-2025",
  "tickers": ["600519.SH"],
  "start": "2024-06-01",
  "end": "2025-11-28",
  "sample": 3,
  "analysts": ["market", "fundamentals"],
  "depth": 1,
  "deep_model": "MiniMax-M2.7",
  "quick_model": "MiniMax-M2.7-highspeed",
  "provider": "minimax-cn",
  "budget_usd": 3.0
}'
```

| 字段 | 说明 |
|---|---|
| `tickers` | 多个代码 = 交叉跑 ✓（每个日期每个代码各一次 ✓） |
| `start` / `end` | 回测覆盖的区间 ✓ |
| `sample` | **可选** ✓：在周网格上均匀取 n 个日期做试点 ✓（含首尾 ✓，**试点跑过的 run 后面能复用** ✓）——第一次强烈建议先试点 ✓ |
| `provider` | 选填 ✓，默认 `deepseek` ✓（⚠️ **回测早先是写死 DeepSeek 的** ✓ —— 不配 DeepSeek key 的账号上任何回测都建不起来 ✓，现在能选 ✓） |
| `budget_usd` | **硬预算** ✓：再跑一次就会超就不再提交 ✓，`note` 里写明花掉多少 ✓ |

**日期网格**：每周的**最后一个开市日** ✓。A 股回测用 **A 股的交易日历** ✓
（Tushare 的 `trade_cal` ✓）——**美股日历会把春节那周算进去** ✓，
而那几天的 A 股根本没开市 ✓ → 那几次 run 会失败 ✓（重试一次后标记为 failed ✓，**绝不当成 Hold** ✓）。

### 3.3 跑起来

```bash
curl -X POST http://127.0.0.1:8765/api/backtests/<bt_id>/start     # 开始
curl -X POST http://127.0.0.1:8765/api/backtests/<bt_id>/pause     # 暂停（在跑的跑完）
curl -X POST http://127.0.0.1:8765/api/backtests/<bt_id>/cancel    # 取消
curl http://127.0.0.1:8765/api/backtests/<bt_id>                   # 进度
```

**可以随时暂停和继续** ✓（暂停只是不再提交新的 run ✓，在跑的会跑完 ✓）。

### 3.4 结果怎么读

```bash
curl "http://127.0.0.1:8765/api/backtests/<bt_id>/results?cost_bps=10"
```

| 策略 | 是什么 |
|---|---|
| `agents_rating` | **只按评级**决定仓位 ✓（Buy 满仓 / Overweight 半仓 / Hold 保持 / Underweight、Sell 清仓 ✓） |
| `agents_levels` | **按交易员给的入场价和止损价挂单** ✓（回撤确认后买、止损出场 ✓） |
| `buy_hold` | **一直持有**的对照 ✓ |
| `ma_cross` | 均线交叉的对照 ✓ |
| placebo | **打乱评级的随机对照**（1000 次模拟 ✓）——用来判断"这套评级是不是只是运气" ✓ |

**看结果时先看这三样** ✓：
1. **和 `buy_hold` 比** ✓ —— 赢了才算有东西 ✓
2. **和 placebo 比** ✓ —— 赢了随机对照才算不是运气 ✓
3. **成本假设**（`cost_bps` ✓）—— 默认 10 个基点 ✓，改它看结论稳不稳 ✓

**一次真实的例子**（600519.SH，3 个日期，604 天 ✓）：
`agents_rating` +3.22% ✓ / `agents_levels` −1.75% ✓ / `buy_hold` +1.84% ✓。
⚠️ **这组数字来自一次性的试点**（回测 id `bt-20261203-222358-bc4a` ✓）——
它的记录在 **`data/desk.db` 里，那是运行期状态、不进仓库** ✓，所以仓库里查不到它 ✓。
**三个点不是结论** ✓ —— 三次决策的样本说明不了什么 ✓，只是这条链路能跑通 ✓。

### 3.5 回放的规则（看结果前先知道）

| 规则 | 内容 |
|---|---|
| 成交时点 | 决策在**收盘后**做出，**下一交易日开盘**成交 ✓ |
| 评级 → 仓位 | Buy 100% / Overweight 50% / Hold 保持 / Underweight、Sell 清仓 ✓ |
| 失败的 run | **保持原仓位并标记**，**绝不计入 Hold** ✓ |
| 成本 | `cost_bps` 按每个成交金额扣 ✓；现金不生息 ✓；**只做多、不加杠杆** ✓ |
| 价格 | **A 股**：本地存储的原始 bar + 原始因子 ✓，按**最后一个决策日的 as-of 基准**还原 ✓；**美股**：Yahoo 的今天基准 ✓（⚠️ 见 §3.6 ✓） |

> **为什么 A 股要单独一套基准** ✓：交易员给的入场价来自**他自己那一天**的价表 ✓，
> 而回放要成交的是**整段序列** ✓ → 两者必须落在**同一个尺度**上 ✓，
> 否则"止损价 vs 收盘价"这个比较本身就没有意义 ✓。
> 桌面按 `P × factor(d) / factor(B)` 把每个决策的价位换算过去 ✓（B = 最后一个决策日 ✓）。

### 3.6 现在的限制（要知道）

- **美股回测仍是"今天基准"** ⚠️：Yahoo 拿不到历史因子序列 ✓，做不到真点时 ✓。
  **这是取舍不是 bug** ✓ —— **A 股那条比美股那条严** ✓。
  所以**别把美股回测的数字和 A 股回测的数字放在一张表里比** ✓。
- **A 股的网格用 A 股日历** ✓（✓ 上面说过 ✓）——但**日历只到今天** ✓。
- **回测的决策是"那一天的决策"** ✓；**它不是回放当天能成交的** ✓：
  决策在收盘后做出 ✓，成交在下一交易日开盘 ✓ —— 这一条让回放天然没有未来信息 ✓。
- **点位不够就说不出话** ✓：三个日期的回测**证明不了任何策略** ✓。

### 3.7 变体对比

同一批股票、同一批日期、同一批分析师和模型、**只有变体不同**的回测会被认作"兄弟" ✓，
在 **Compare** 里并排看 ✓：

```bash
curl "http://127.0.0.1:8765/api/backtests/<bt_id>/compare?cost_bps=10"
```

给出每个变体的**评级分布** ✓、**仓位水平** ✓、以及 **buy & hold** ✓。
**这是变体机制存在的意义** ✓：同一只票、同一段时间，只改一个变量 ✓。

---

## 4. 数据、配额和本地存储

### 4.1 本地累积存储

同一个标的查过的数据会**攒在本地** ✓（`state/tushare_store/<代码>_<名字>/` ✓），
日常使用**只向厂商请求缺口** ✓。

- 一次日线窗口取第二次，**只请求尾部 5 天** ✓（不是整段 ✓）
- 报表、研报、宏观同理 ✓；只有报表**每次整段重取** ✓（因为它可能被重述 ✓）
- 每个数据集旁有一个索引 ✓，记着**已确认的区间** ✓、行数 ✓、字段类型 ✓

**"已确认"的意思**：拿到**完整**回答的那一段 ✓。
撞到接口行数上限的回答 ✓、被丢过行的回答 ✓、一行都没有的回答 ✓ —— **都不确认** ✓
（宁可多花一次调用，不可静默丢数据 ✓）。

### 4.2 共享记忆与基准

引擎在**决策的持有窗口走完之后**结算它 ✓：取个股与基准的收盘价 ✓，
算出**原始收益**与**超额收益** ✓，把一条反思写进**记忆日志** ✓。

**A 股的决策现在对的是沪深300的含分红指数**（`300收益` ✓，`H00300.CSI` ✓）**，价格来自 **Tushare** ✓
（存储里的原始 bar × 原始复权因子 ✓ = 含分红的总收益口径 ✓；指数点位本身不含分红 ✓，
所以指数不乘因子 ✓）。
**美股的决策仍然对 SPY** ✓、价格仍然来自 **Yahoo** ✓（引擎的表 ✓）。

> **两条腿各自的口径** ✓：A 股的**个股腿**是**总收益**（原始收盘价 × 复权因子 ✓），
> **基准腿**是**沪深300的含分红指数**（`300收益` ✓，`H00300.CSI` ✓ —— 实测两个序列
> 2024 年都是 242 个交易日 ✓，含分红的那条点位更高 ✓）→ **两条腿都是总收益** ✓，
> **超额收益的含义与美股那条一致** ✓（SPY 的 `auto_adjust` 也含分红 ✓）。

> 以前 A 股的决策是对 **SPY**（美元、美股）算超额收益的 ✓ —— 引擎按交易所后缀选基准 ✓，
> 而那张表里没有 `.SH`/`.SZ`/`.SS` ✓。那条"跑输基准"的反思写进**共享**日志 ✓，
> 后面的 A 股 run 都读得到 ✓。

**这不是前视** ✓：结算的每个数字都带 `resolution_date` ✓（用了哪一天的价格 ✓），
引擎按 `resolved <= as_of` 过滤 ✓，用**比率**算的收益把复权因子约掉了 ✓。
这是**数据准确性问题** ✓，不是未来函数 ✓。

**按代码分派，不按 run 的变体** ✓：共享日志里**美股和 A 股的决策都有** ✓，
一次 run 会结算**别的标的**留下的 pending 条目 ✓ → 按变体分派会把 A 股决策按 Yahoo 结算 ✓。

### 4.3 各接口的配额

| 接口 | 限制 |
|---|---|
| `major_news`（市场快讯） | **40 次/天**、30 次/时、20 次/分 ✓ —— 最紧的一个 ✓ |
| 其它接口 | 宽松得多 ✓（文档口径 500 次/分 ✓） |

**快讯的配额值得留意** ✓：一次 run 里新闻分析师会取好几次 ✓，
但存储让它**第二天基本免费** ✓（同一窗口直接读本地 ✓）。

### 4.4 A 股的数据覆盖

**有的** ✓：日线、复权因子、估值快照、三大报表、财务指标、券商研报、市场快讯、中国宏观 ✓。
**没有的** ✓：交易所公告 ✓（账号无权限 ✓）、研报正文 ✓（单独付费的接口 ✓）、
社媒情绪 ✓、内幕交易 ✓（A 股这边没有源 ✓）。

---

## 5. 出问题时看哪里

| 症状 | 多半是 | 怎么办 |
|---|---|---|
| `TUSHARE_TOKEN is missing` | `.env` 里没这个变量 ✓ | 加上，**重启服务** ✓ |
| `MINIMAX_CN_API_KEY is missing` | 选了 MiniMax (CN) 但没配 key ✓ | 配 key，或换 provider ✓ |
| `DEEPSEEK_API_KEY is missing from .env.` | **回测**没带 `provider` ✓（默认是 DeepSeek ✓） | 请求里加 `"provider": "minimax-cn"` ✓ |
| 回测建起来了但 start 报缺 key | 同上 ✓ | 同上 ✓ |
| 表里没有价格 | 代码拼错 / 当天不是交易日 ✓ | 确认代码 ✓、换一个交易日 ✓ |
| 报表某一期整期缺失 | 那期在本机首次取到之前就被重述过 ✓ | **这是设计的代价** ✓，不是 bug ✓ |
| 宏观停在两个月前 | 发布滞后 ✓ | 正常 ✓；看表头的 "Publication" 说明 ✓ |
| 回测结果 502 | 回放没取到价格 / 日历没取到 ✓ | 看 502 的消息 ✓（现在会说是哪一步 ✓） |
| 快讯报"频率超限" | 40 次/天用完了 ✓ | 等第二天 ✓；或少跑几次 ✓ |
| 日志在哪 | **desk 不写日志文件** ✓ —— 日志走启动服务那个终端 ✓ | 把服务放后台时把输出重定向到文件 ✓ |

---

## 6. 接口速查

```bash
# 元信息与框架
curl http://127.0.0.1:8765/api/meta
curl http://127.0.0.1:8765/api/frameworks

# run
curl http://127.0.0.1:8765/api/runs
curl http://127.0.0.1:8765/api/runs.csv
curl "http://127.0.0.1:8765/api/search?q=600519"
curl http://127.0.0.1:8765/api/runs/<run_id>
curl http://127.0.0.1:8765/api/runs/<run_id>/events
curl http://127.0.0.1:8765/api/runs/<run_id>/files
curl http://127.0.0.1:8765/api/runs/<run_id>/files/<路径>
curl http://127.0.0.1:8765/api/runs/<run_id>/bundle.zip      # 打包下载

# backtest
curl http://127.0.0.1:8765/api/backtests
curl http://127.0.0.1:8765/api/backtests/<bt_id>
curl "http://127.0.0.1:8765/api/backtests/<bt_id>/results?cost_bps=10"
curl "http://127.0.0.1:8765/api/backtests/<bt_id>/compare?cost_bps=10"
curl -X POST http://127.0.0.1:8765/api/backtests/<bt_id>/start
curl -X POST http://127.0.0.1:8765/api/backtests/preview -H 'Content-Type: application/json' -d '{...}'   # 只算账，不建东西

# 设置
curl http://127.0.0.1:8765/api/settings
```

---

## 7. 相关文档

| 文档 | 内容 |
|---|---|
| [`tushare-a-share.md`](tushare-a-share.md) | A 股数字的完整口径（英文）✓ |
| [`a-share-user-guide.md`](a-share-user-guide.md) | A 股的研究与回测详解（含点时语义 ✓）✓ |
| [`tushare-a-share-功能说明.md`](tushare-a-share-功能说明.md) | A 股功能总览（中文）✓ |
| [`tushare-field-map.md`](tushare-field-map.md) | 每个接口的实测契约 ✓ |
| [`tushare-store-验收记录.md`](tushare-store-验收记录.md) | 累积存储的验收证据 ✓ |
| `README.md`（仓库根目录） | 这个项目是什么、怎么装 ✓ |
