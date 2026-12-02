# Tushare 累积式本地存储 — 实施计划

> **For agentic workers:** 每个任务独立实现 → 独立评审 → 有问题则修复轮 → 复审。
> 步骤用 `- [ ]` 复选框跟踪。

**目标：** 把 Tushare 客户端的**参数键缓存**换成**按标的累积**的本地存储——同一标的查过的数据攒在一个目录里，日常使用读本地，只向 API 请求本地覆盖不到的部分；同时落地 Tushare 的中国宏观接口，让 A 股 run 的宏观面不再是 FRED 的美国口径。

**架构：** 新增 `backend/deskapp/tushare_store.py`（存储层：布局、去重、合并、索引、锁）。各 vendor 模块改成**先读本地、算缺口、只请求缺口、合并写回**。客户端的参数键缓存下线。

**技术栈：** Python 3.12 / `pandas`（已在 venv）/ 标准库 `csv` / 项目已有的 `files.locked`。**零新增依赖。**

**设计：** `docs/superpowers/specs/2026-12-01-tushare-accumulating-store-design.md`

---

## 已定的三项（用户已拍板）

| 项 | 决定 |
|---|---|
| **报表去重键** | **(报告期, 公告日) 并存**——同一报告期的不同公告日版本都留着，vendor 按 `ann_date <= as_of` 取最大的那个。这样能得到"当时公告的值"，而不是"今天更正后的值" |
| **文件组织** | **单文件滚动 + 索引**：每个数据集一个 CSV（`daily.csv`），加一个 `daily.index.json` 记录已覆盖区间（算缺口不必扫全部行） |
| **回源校准** | **尾部总从 API 取**：run 的 as-of 窗口尾部（最近几天）总是回源，历史部分信任本地。**例外是市场头条**：它只保留最新的行，窗口旧端永远补不回来，所以它不回源尾部（`tail_days=0`），截断的回答也确认它那一段（`keep_short=True`）——见 Task 2 |

**三项之外的关键后果**：为拿到"当时那版"，三大报表要**同时取 `report_type=1`（最新版）和 `report_type=5`（调整前原版）**，两版按 (报告期, 公告日) 一起存。`backend/tools/tushare_probe_restatement.py` 探测 `report_type=5` 的 `ann_date` 是不是原始公告日——**跑完再开工 Task 4**（它决定并存方案实际能做到哪一步）。

---

## Global Constraints

以下每条都适用于全部任务，不再逐条重复：

- **零新增 pip 依赖**。只用 `pandas`、标准库和项目已有的 `backend/deskapp/files.py`（`locked`）
- **不修改 `TradingAgents/` 下任何文件**。引擎接入一律运行时注册
- **三条不变量（不可绕过）**：
  1. **只存原始数据**——存 raw bar + raw `adj_factor`，复权价在 vendor 层按 as-of 现算。存复权后的价会把"今天的因子"带进历史，毁掉点时语义
  2. **报表行按 (报告期, 公告日) 并存**，不删旧版本
  3. **as-of 过滤留在 vendor 层**——本地库会攒到比 as-of 更晚的数据，取数时仍必须按 as-of 过滤
- **存储只服务 Tushare 路径**。美股路径（yfinance / sec_edgar / FRED）**逐字节不变**
- **失败一律走引擎的三种错误类型**（`NoMarketDataError` / `VendorUnavailableError` / `VendorNotConfiguredError`），不得返回半截数据或裸异常
- **`TUSHARE_TOKEN` 只存在于 `.env`**（0600），不得进代码库、日志、事件流或错误消息
- 英文 docstring 与注释、`from __future__ import annotations`、完整类型标注
- 测试用 **unittest**（不是 pytest），**全部离线**（手搓 payload，不打网络）
- 测试命令：`cd /projects/glassbench/backend && ../.venv/bin/python -m unittest discover -s tests -v`
  （基线 238 tests，OK skipped=2）
- 每个任务结束提交一次，commit message 用祈使句说明改了什么

## 未来函数审计（用户要求：杜绝未来函数）

逐条查过所有可能把"产生时间之后的信息"带进历史分析的口子，**只剩一个**：

| 数据路径 | 状态 |
|---|---|
| 复权因子（用 as-of 当天生效的） | ✓ Task 4 已独立验证 |
| 报表可见性（`ann_date <= as_of`） | ✓ |
| 研报日期 / 快讯 `pub_time` | ✓ |
| 日线 / 复权因子 / `daily_basic` 的日期 | ✓ |
| 引擎注入的公司档案 | ✓ 引擎对历史 run 只给公司名（并注明"仅供辨认"），**不给今天的 sector/industry/exchange** |
| 共享决策记忆 `trading_memory.md` | ✓ 引擎按 `resolved <= as_of` 过滤（issue #1251） |
| **报表的"值"是更正后的版本** | ❌ **唯一剩下的口子** —— 更正含 as-of 当天还不存在的信息 |

**因此本特性不是"锦上添花"，而是杜绝未来函数的必要条件**：只有把各版本按 (报告期, 公告日) 存下来，
as-of 才能选中"当时公告的那一版"。

## Review Focus

下列五类是规格暗示、但各任务的测试容易漏掉的。**每条都要在拥有该代码的任务里补一个测试**：

1. **本地有比 as-of 更晚的数据时**，返回结果不得包含 as-of 之后的行（不变量 ③）
2. **本地已有覆盖时**，API 调用次数不得随窗口宽度增长——否则"累积"只是换了种缓存
3. **两个 run 并发写同一标的的同一数据集**时，不得丢行、不得写坏文件（desk 一次跑两个 run 并对比变体）
4. **同名不同码**（A 普通股与 B 股）、**改名后**的标的，不得串目录或产生第二个目录
5. **报表被 API 重述后**，旧版本必须仍在本地（并存），且按 as-of 取到的是旧版本

---

## 任务清单

| # | 任务 | 依赖 |
|---|---|---|
| 1 | 存储层 `tushare_store.py` | — |
| 2 | 客户端下线参数键缓存 + 存储接线 | 1 |
| 3 | 行情路径接存储（daily / adj_factor） | 1, 2 |
| 4 | 报表路径接存储（三大报表 / 财务指标 / daily_basic）+ `report_type=5` | 1, 2, **探针结果** |
| 5 | 研报与头条接存储 | 1, 2 |
| 6 | 中国宏观接口 + 宏观工具路由 | 1, 2 |
| 7 | 文档更新（指南 + 字段映射表） | 3, 4, 5, 6 |

---

### Task 1: 存储层

**Files:**
- Create: `backend/deskapp/tushare_store.py`
- Test: `backend/tests/test_tushare_store.py`（新建，独立文件）

**Interfaces:**

```python
# backend/deskapp/tushare_store.py
STORE_ROOT = ENGINE_STATE_DIR / "tushare_store"

@dataclass(frozen=True)
class DatasetSpec:
    name: str            # "daily"
    key: tuple[str, ...]  # 去重键字段名
    date_field: str       # 覆盖区间用的日期字段
    refresh: str          # "tail" | "always"
    tail_days: int = 5
    keep_short: bool = False   # 截断的回答是否确认它那一段（只有市场头条是 True）

SPECS: dict[str, DatasetSpec] = {...}   # 见下表

class TushareStore:
    def __init__(self, root: Path | None = None) -> None
    def dataset_dir(self, ts_code: str, name: str | None = None) -> Path
    def covered(self, ts_code: str, dataset: str) -> list[tuple[str, str]]
    def read(self, ts_code: str, dataset: str, start: str | None = None, end: str | None = None) -> list[dict]
    def merge(self, ts_code: str, dataset: str, rows: list[dict], name: str | None = None,
              covered: tuple[str, str] | None = None) -> list[dict]
    def gap(self, ts_code: str, dataset: str, start: str, end: str) -> tuple[str, str] | None
```

**数据集规格表**（`SPECS`）：

| dataset | key | date_field | refresh |
|---|---|---|---|
| `daily` | `("trade_date",)` | `trade_date` | tail |
| `adj_factor` | `("trade_date",)` | `trade_date` | tail |
| `daily_basic` | `("trade_date",)` | `trade_date` | tail |
| `income` / `balancesheet` / `cashflow` | `("end_date", "ann_date")` | `ann_date` | always |
| `fina_indicator` | `("end_date", "ann_date")` | `end_date`（**这个接口的窗口框的是报告期**，实测 ✓） | always |
| `report_rc` | `("report_date", "org_name", "report_title", "quarter")` | `report_date` | tail |
| `major_news` | `("title", "src", "pub_time")` | `pub_time` | tail |

（`major_news` 的 `tail_days=0`、`keep_short=True`：它只保留最新的行，窗口旧端永远补不回来，
回源是浪费，截断的回答也确认它那一段。）

**要求：**
- 目录：`<STORE_ROOT>/<CODE>_<NAME>/<dataset>.csv` + `<dataset>.index.json`；无标的归属的数据集放 `<STORE_ROOT>/_market/`
- **查找以代码为准**：`<CODE>_<NAME>` 里的名字只作展示；改名后不得产生第二个目录（用一个 `symbols.json` 记 code → 目录名）
- CSV 人类可读：表头是字段名，行按 date_field 升序
- `merge()` 按 `key` 去重（**同键新行叠在旧行上**：新行带的字段取新值，新行没带的字段保留旧值），并更新索引里的覆盖区间
- **覆盖区间记的是"问过并拿到完整回答的区间"**（`merge(..., covered=(start, end))`），
  **不是"行跨到的区间"**：交易日窗口里没有周末的行，按行跨度记账会让下一轮以为历史不全，
  每次重拉整个窗口，累积存储白做。**截断的回答不确认任何区间**（`covered=None`）——它可能丢了行
  （**例外：市场头条**——它丢掉的行是窗口旧端，再也补不回来，所以它确认自己那一段）
- **一条畸形厂商行不许拖垮整个回答**：定位不了的行（键字段缺失/为空）**跳过 + 一条 warning**，
  其余的行照常写入（坏行不落进存储：空键会让它和别的坏行悄悄撞成一行）；
  **日期读不出来的行拒绝整批**（日期是整个数据集的排序依据，整批都放不进去），
  客户端把存储抛出的 `ValueError` / `OSError` 转成引擎的 `VendorUnavailableError`
  ——**裸异常不许穿出客户端**
- **答里被丢过行的回答不算完整**：存储丢过行的回答**不确认任何区间**
  （除非该数据集的行丢了永远补不回来 —— `keep_short=True` 的市场头条）：
  存储里没有那些行，就不能记着"已覆盖这个窗口"，否则那一段**永远不会被重新取回**。
  **代价**：一个永久畸形的行会让那一段**每次都被重取**（多花调用，但不丢数据）——
  **宁可多花调用，不可静默丢数据** ✓
  （"确认不确认"由**存储**说了算：客户端不知道丢没丢行，存储知道。）
- **空回答不确认任何区间**：一行都没有的回答**不是关于数据的回答，是没有回答**——
  窗口以后可能会填上（今天的 bar 还没发布、停牌复牌、接口抽风），
  而"记着已覆盖"的区间**永远不会被重新取回** ✓
  （这条是旧客户端早就有的规矩："空回答不缓存——窗口以后可能会填上" ✓，存储要继承它 ✓）
- `gap(start, end)`：返回本地覆盖区间**与请求窗口的差集**——`refresh="tail"` 时还要额外把窗口最后 `tail_days` 天算作缺口；`refresh="always"` 时返回整个窗口
  （`tail_days=0` 的数据集没有尾部：窗口覆盖了，一个请求都不发）
- 并发：写入用 `backend/deskapp/files.py` 的 `locked` 锁住该数据集文件；写入是"读-合并-原子替换"（写临时文件后 `os.replace`）
- 索引文件 `{"covered": [["20240101", "20251231"]], "rows": 244, "types": {"close": "float"}, "nullable": ["vol"]}`
  （`covered` 是**已确认的区间列表**；`types` 记每个字段的类型，`nullable` 记在有些行里没有的字段——没有类型表，数字读回来就是字符串）

- [ ] **Step 1: 写失败的测试**（新建 `backend/tests/test_tushare_store.py`）
  覆盖：按 code 找目录、改名不产生第二个目录、merge 按 key 去重、覆盖区间更新、gap 在 tail 与 always 两种策略下的差异、两个线程并发 merge 不丢行、CSV 可读回
- [ ] **Step 2: 运行测试确认失败**（`ModuleNotFoundError: deskapp.tushare_store`）
- [ ] **Step 3: 实现**
- [ ] **Step 4: 运行测试确认通过**
- [ ] **Step 5: 提交**

```bash
git add backend/deskapp/tushare_store.py backend/tests/test_tushare_store.py
git commit -m "Tushare store: accumulate a ticker's data in one place, keyed by the dataset's own key"
```

---

### Task 2: 客户端下线参数键缓存 + 存储接线

**Files:**
- Modify: `backend/deskapp/tushare_client.py`
- Modify: `backend/deskapp/tushare_store.py`（只加 `name_of`）
- Modify: `backend/deskapp/tushare_news.py`（头条走存储，配额最紧的那个）
- Test: `backend/tests/test_tushare.py`

**Interfaces:**
- `TushareClient.__init__` 不再自带磁盘缓存（参数键缓存下线），`call()` 直接打网络
- 新增 `TushareClient.call_stored(api_name, params, spec, ts_code, fields) -> (行, cap)`：
  读本地 → 算缺口 → 只请求缺口 → 合并写回 → 返回窗口内的行
  - 窗口 = `params["start_date"]`/`params["end_date"]`
  - **回答完整（cap is None）→ `merge(..., covered=缺口那一段)`；回答截断 → `covered=None`**
    （截断的回答不确认任何区间 → 那一段继续被问。
    **例外：`spec.keep_short` 的数据集**——市场头条只保留最新的行，它丢掉的旧端再也补不回来，
    所以它确认自己那一段）
  - `covered` 记的是**这次实际取的那一段**，不是整个窗口
    （两者在存储里不可区分：缺口之外的窗口部分必然已覆盖 → `旧 ∪ 缺口 ≡ 旧 ∪ 窗口`。
    **可观察的规则只有一条**：完整回答确认、截断回答什么都不确认）
  - **窗口的行数撞到接口上限就报 cap**，哪怕这次什么都没取（全从存储读的）——
    "这个窗口可能缺行"这句话不会因为走了存储就消失
  - **存储抛出的 `ValueError` / `OSError` 转成 `VendorUnavailableError`**：裸异常不许穿出客户端
- 新增 `TushareStore.name_of(ts_code) -> str | None`：目录名里的股票中文名
- 现有 `call()` / `call_capped()` 的**行为**（错误映射、限流、`fields` 透传、缺列报错、拆窗）**必须不变**

**要求：**
- 客户端不再读 `state/tushare_data_cache/`（缓存机器下线）。**旧目录不删**——
  它是 8 KB、一个文件、没有任何代码引用（2026-12-02 核对过），
  删它只是整洁问题，不值得为它动运行期状态
- 限流与错误映射一字不改（Task 3 的评审逐条验证过）
- `call_stored` 的缺口计算委托给 store 的 `gap()`，**客户端不知道去重键是什么**（那是数据集的知识，在 `SPECS` 里）
- **股票中文名**：取一次 `stock_basic`（`fields="ts_code,name"`，实测可用），
  写进目录名；取失败**不许拖垮 run**（warning + 目录退化成 `<CODE>`）；空代码不取名字。
  **只在这个标的还没有目录时取**：目录名第一次写入就钉死、永不重命名，
  之后再取到的名字会被丢弃，白花一次调用
- **一条畸形厂商行不许拖垮整个回答**：存储跳过定位不了的行（warning），
  其余行照常写入；客户端把存储的 `ValueError`/`OSError` 转成 `VendorUnavailableError`。
  **答里被丢过行的回答不算完整** → 那一段不被确认（`keep_short` 的数据集除外），
  于是它每次都被重取：**宁可多花调用，不可静默丢数据** ✓
- 头条（`major_news`）改走 `call_stored`——配额 40 次/天，参数键缓存下线后没人接手就会烧穿。
  它**不回源尾部**（`tail_days=0`）：同一个窗口第二次直接读存储，一个请求都不发；
  窗口往前滑一天时只取那一天。截断的回答**确认它那一段**（`keep_short=True`）：
  它丢掉的旧端永远补不回来，再问一次是纯浪费

- [ ] **Step 1: 写失败的测试**
- [ ] **Step 2: 运行确认失败**
- [ ] **Step 3: 实现**
- [ ] **Step 4: 运行确认通过**
- [ ] **Step 5: 提交**

---

### Task 3: 行情路径接存储

**Files:** `backend/deskapp/tushare_market.py`、`backend/tests/test_tushare.py`

**要求：**
- `get_tushare_stock` 与 `get_tushare_indicators` 改用 `call_stored`，**窗口外的历史从本地读**
- **本地存的必须是 raw bar 与 raw adj_factor**（不变量 ①）——复权仍在 `_adjusted_frame` 里按 as-of 现算，**这一段逻辑一个字都不改**
- as-of 之后的本地行不得进入结果（不变量 ③）
- 现有"陈旧数据检查"（20 天窗口）保留

- [ ] Steps 1-5 同上

---

### Task 4: 报表路径接存储（**依赖探针结果**）

**Files:** `backend/deskapp/tushare_statements.py`、`backend/tests/test_tushare.py`

**要求：**
- 三大报表 + `fina_indicator` + `daily_basic` 改用 `call_stored`，`refresh="always"`
- **不取 `report_type=5`**——探针实测：7 个标的里 6 个的"调整前原版"返回 0 行，唯一有 2 行的（000858.SZ）数值与最新版**完全相同**，
  拿不到原版，省掉这次调用
- **并存由存储自己随时间实现**：某期被重述后，今天再取 `report_type=1` 会带**新的 `ann_date`**，
  而旧版（`ann_date=20251030`）仍在库里——于是按 (报告期, 公告日) 两版并存
- **vendor 取数规则（严格）**：在本地该报告期所有版本里，**只用 `ann_date <= as_of` 的版本**，
  取其中公告日最大的那一版。
  **一个都没有时，该报告期就是没有数据**——**不得退回更正后的版本**。
  更正后的值含 as-of 当天还不存在的信息（重述发生在更晚的日期），用它就是未来函数。
  代价要如实写进指南：某期若在本机第一次取到之前就已被重述，则该期在历史 as-of 下取不到值。
  **存储的并存正是为了避开这个代价**：只要在重述之前取过一次，旧版本就留在库里，as-of 过滤能选中它。
- 现有那句更正说明（"值是 Tushare 持有的版本，可能在首次公布后被更正过"）**必须改写**：
  新口径是"只用 as-of 当天已公告的那一版"。取不到该版时明说"该报告期在 as-of 当天没有已公告的版本"
- 单位换算、每行标公告日、每行标期间跨度——**全部保留现有行为**

- [ ] Steps 1-5 同上

---

### Task 5: 研报与头条接存储

**Files:** `backend/deskapp/tushare_news.py`、`backend/tests/test_tushare.py`

**要求：**
- `report_rc` 与 `major_news` 改用 `call_stored`（`refresh="tail"`）
- 研报按 (研报日, 机构, 标题, 预测期) 去重；**一份研报多行（每预测期一行）仍按研报聚合渲染**
- `major_news` 的 800 行上限处理不变（二分窗口 + 说明截断）
- 个股新闻**不再**取市场头条（Task 6 的评审定的），全局新闻仍取

- [ ] Steps 1-5 同上

---

### Task 6: 中国宏观接口 + 宏观工具路由

**Files:** `backend/deskapp/tushare_macro.py`（新建）、`backend/deskapp/tushare_vendor.py`、`backend/deskapp/settings.py`、`backend/tests/test_tushare.py`

**要求：**
- 实现 Tushare 的中国宏观接口（`cn_gdp`、`cn_cpi`、`cn_ppi`、`cn_m`、`shibor`）
- **引擎的宏观工具在 Tushare 变体下路由到 Tushare 实现**（现路由只到 FRED）
- **显式映射表**：引擎问的指标名（FRED 口径）→ 中国的对应指标。已从官方文档确认的部分：

  | 引擎问的（FRED 口径） | 中国对应 | 可得性 |
  |---|---|---|
  | `cpi` | `cn_cpi` 居民消费价格指数（doc_id=228） | 积分接口，门槛待确认 |
  | `core_pce` | **无对应**（核心 PCE 是美国特有口径，中国的 CPI/PPI 不是同一物） | 明确说明"该指标无中国口径" |
  | `unemployment` | 中国城镇调查失业率（Tushare 有无对应接口**待探测**） | 无则明确说明 |
  | `fed_funds_rate` | `shibor` 银行间同业拆放利率（doc_id=149，**120 积分**） | ✓ 可得 |
  | `10y_treasury` | `yc_cb` 中债国债收益率曲线（doc_id=201） | ❌ **单独的权限接口**，积分买不到 |
  | `yield_curve` | `yc_cb` | ❌ 单独的权限接口 |

  **映射不到的指标必须明确说"该指标无中国口径"，绝不拿美国值充数**（硬要求）
  **单独权限接口即使有积分也取不到**——映射表里写"无中国口径（该接口需单独开通权限）"
- **映射不到的指标要明确说"该指标无中国口径"，不得拿美国值充数**（这是硬要求）
- 宏观数据进 `_market/` 目录（无标的归属）
- 探针：Tushare 的宏观接口返回结构未实测过——**先探字段再写**

- [ ] Steps 1-5 同上

---

### Task 7: 文档更新

**Files:** `docs/tushare-a-share.md`、`docs/tushare-field-map.md`、`docs/tushare-a-share-功能说明.md`、`docs/tushare-a-share-改造过程.md`

**要求：**
- 指南新增"本地存储"一节：目录长什么样、为什么只存原始数据、报表并存的含义、尾部回源的规则、额度因此省了多少
- **点时口径那一节要改**：现在报告里的值是"截至今天追溯调整后的值"；改成并存后应说明"取的是 as-of 当天已公告的那一版"——**若探针显示做不到，就保留原措辞并写明限制**
- 字段映射表补上 `report_type=5` 的实测结构
- 功能说明补上存储的位置与它对点时语义的影响

- [ ] Steps 1-3（无测试）

---

## 自检

**不变量覆盖**：① 只存原始数据 → Task 3；② 报表并存 → Task 4；③ as-of 过滤在 vendor → Task 3/4/5 各自的测试
**Review Focus 五条**：① Task 3/4；② Task 2；③ Task 1；④ Task 1；⑤ Task 4
**类型一致性**：`DatasetSpec`/`TushareStore` 的名字与签名在 Task 1 定义，Task 2-6 只调用不重定义
**比例**：7 个任务，计划不含函数体（只有签名、规格表与测试名）
