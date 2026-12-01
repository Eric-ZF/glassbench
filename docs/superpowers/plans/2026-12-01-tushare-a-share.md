# Tushare A 股数据源 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 Glassbench 能对 A 股标的（`600519.SH` / `000001.SZ`）跑完整的多智能体分析链路，行情/三大报表/财务指标/公告走 Tushare，且时点正确、无未来函数。

**Architecture:** Tushare vendor 的代码**全部写在 glassbench 侧**（`backend/deskapp/tushare_*.py`），运行时注册进引擎的 `VENDOR_METHODS`——`TradingAgents/` 是独立的上游 clone，glassbench 从不改它（`variants.py` docstring: "The TradingAgents clone is never edited"）。通过新增一个 `tushare_cn` 变体，把 `tool_vendors` 按方法指向 `tushare`；`tool_vendors` 走 `CURRENT_CONFIG` contextvar，已具备 per-run 隔离（`runconfig.py`）。不选变体 = 美股链路逐字节不变。

**Tech Stack:** Python 3.12 / `requests`（项目已有，零新增依赖）/ `unittest`（项目已有测试框架，不是 pytest）/ Tushare Pro REST（`POST https://api.tushare.pro`）

**Spec:** `docs/superpowers/specs/2026-12-01-tushare-a-share-design.md` —— 实施本计划前先读它；本计划与 spec 的分歧只有一处（文件切分，见下），已标注。

---

## Global Constraints

以下每条都适用于全部任务，不再逐任务重复：

- **零新增 pip 依赖**。**不装 `tushare` pip 包**（它只是 requests+pandas 的封装，且其内部重试/缓存会与本项目缓存层打架）。
  - Task 3 的客户端用 `requests`，照 `backend/deskapp/edgar.py` 的既有用法。注意 `requests` **不是** requirements.txt 里声明的依赖（声明的是 `httpx`，`requests` 经 yfinance 传递带入），所以别在别处再引入第二个 HTTP 库。
  - 开发脚本（`backend/tools/tushare_probe.py`）可以用标准库 `urllib`——它零依赖，比 `requests` 更贴合"不新增依赖"的原意。
- **不修改 `TradingAgents/` 下任何文件**。所有引擎接入通过运行时注册 `VENDOR_METHODS` 完成。
- **不修改 `frontend/src/`**。变体下拉由 `/api/meta` 的 `variants` 通用映射自动渲染（`api.ts:45`）。
- **不选 `tushare_cn` 变体时，现有 117 个 run 的行为逐字节不变**。
- **`TUSHARE_TOKEN` 只存在于 `.env`**（权限 0600）。不得进代码库、日志、事件流、错误消息。
- **所有网络调用必须经过 `TushareClient`**；测试**全部离线**，用手搓 payload（照 `backend/tests/test_free_data.py` 的模式）。
- **错误必须映射到引擎的三个类型**（`tradingagents/dataflows/errors.py`）：`NoMarketDataError`（无数据）、`VendorUnavailableError`（接口不可达/限频）、`VendorNotConfiguredError`（token 缺失或无效）。**不得返回半截数据或空字符串**。
- **代码风格**：英文 docstring 与注释（与 `deskapp/` 现有模块一致），`from __future__ import annotations`，类型注解齐全。
- **测试命名**：描述行为而非实现，句式照 `test_free_data.py`（如 `test_a_ticker_sec_does_not_know_has_no_rows`）。
- **每个任务结束提交一次**，commit message 用祈使句并说明改了什么（例：`Tushare vendor: adjust prices with the factor known on the as-of date`）。

---

## Review Focus

spec 暗示、但各任务的测试容易漏掉的五类输入/失败模式。**每条都必须在拥有对应代码的任务里补一个测试**（已在各任务的 Step 里指明归属）：

1. **接口返回部分字段** —— Tushare 某个接口少返一个字段时，不能静默少印一列（会让人误以为该指标为零）。→ Task 3
2. **`as_of_date` 在未来** —— 用户传了今天的日期之后，**不能**取到未来的复权因子或财报。→ Task 4、Task 5
3. **单次调用的条数上限** —— Tushare 的 `daily` 单次最多 6000 行、`income`/`balancesheet` 最多 100 行。超出必须分页或明确报错，**不得静默截断**。→ Task 3
4. **除权日的跨日跳空** —— 复权因子在两个交易日之间变化时，两天的历史价必须用同一基准复权，否则技术指标失真。→ Task 4
5. **token 出现在异常文本里** —— 任何被抛出的异常消息都不得包含 token。→ Task 3

---

## 文件结构

**新增**（6 个模块，每个单一职责；spec 里写的是 3 个文件，此处细分为 6 个——因为"行情"与"报表"承载着两个独立的时点陷阱，分开才能被分别评审）：

| 文件 | 职责 |
|---|---|
| `backend/deskapp/tushare_symbols.py` | 标的规范化：`.SH`/`.SZ`/`.HK`/美股 → Tushare 的 `ts_code` |
| `backend/deskapp/tushare_client.py` | HTTP 调用、错误码映射、限流退避、磁盘缓存 |
| `backend/deskapp/tushare_indicators.py` | 13 个技术指标的名字与用法说明（镜像引擎 yahoo vendor 的函数内字典） |
| `backend/deskapp/tushare_market.py` | `get_tushare_stock`、`get_tushare_indicators`（含时点复权） |
| `backend/deskapp/tushare_statements.py` | 三大报表 + 财务指标（含公告日过滤） |
| `backend/deskapp/tushare_news.py` | 公告与新闻 |
| `backend/deskapp/tushare_vendor.py` | `install_tushare_vendor()` + `TUSHARE_METHODS` 映射表 |
| `backend/tests/test_tushare.py` | 全部离线测试 |
| `backend/tools/tushare_probe.py` | P0 探测脚本（开发者工具，一次性产出字段映射表） |
| `docs/tushare-field-map.md` | P0 产物：各接口的真实字段名与样例行 |
| `docs/tushare-a-share.md` | 用户向用法说明（含追溯调整偏差的告知） |

**修改**：

| 文件 | 改动 |
|---|---|
| `backend/deskapp/settings.py` | `KEY_ALLOWLIST` 加 `TUSHARE_TOKEN`；`engine_config()` 加 `tushare_cn` 分支设 `tool_vendors` |
| `backend/deskapp/variants.py` | `VARIANTS` 加 `tushare_cn` 一项 |
| `backend/deskapp/api.py` | 启动时调用 `install_tushare_vendor()` |
| `.env.example` | 加 `TUSHARE_TOKEN=` |

**不改**：`TradingAgents/`、`frontend/src/`、既有 run 数据。

---

### Task 1: 探测 Tushare 响应结构，产出字段映射表

**Files:**
- Create: `backend/tools/tushare_probe.py`（从 `/tmp/tushare-probe/probe.py` 移入，内容基本不变）
- Create: `docs/tushare-field-map.md`

**Interfaces:**
- Consumes: `.env` 里的 `TUSHARE_TOKEN`（运行时读取，**不得打印**）
- Produces: `docs/tushare-field-map.md` —— 一张表，每个接口一行：`api_name | 请求参数 | 真实字段名（逗号分隔） | 样例行 | 备注`。**后续 Task 4/5/6 的字段名一律以此文件为准**，实现时若与本计划正文写的名字不一致，以映射表为准。

- [ ] **Step 1: 把探测脚本移入仓库并改读仓库外的 token**

把 `/tmp/tushare-probe/probe.py` 复制为 `backend/tools/tushare_probe.py`，改动两处：
- token 从 `TUSHARE_TOKEN` 环境变量读（`os.environ.get("TUSHARE_TOKEN")`），读不到就 `raise SystemExit("TUSHARE_TOKEN not set")`
- **删除**所有打印 token 的可能路径；样例行只打印字段名与非敏感数值

- [ ] **Step 2: 运行探测脚本**

Run: `! cd /projects/glassbench && TUSHARE_TOKEN=$(grep '^TUSHARE_TOKEN=' .env | cut -d= -f2-) python3 -I backend/tools/tushare_probe.py`

Expected: 输出 4 段——① 各接口字段映射（`stock_basic`/`trade_cal`/`daily`/`adj_factor`/`daily_basic`/`fina_indicator`/`income`/`balancesheet`/`cashflow`/`announcement`/`news`）② point-in-time 对比 ③ 限流实测（30 次调用耗时与返回码）④ 美股标的 `NVDA` 的行为

**注意**：这个命令会把 token 发往 `api.tushare.pro`（Tushare 官方端点），需要你本人执行。

- [ ] **Step 3: 记录字段映射表**

探测输出已存在（本次会话已跑过，见工作区 `probe1-output.txt` / `probe2-output.txt`，源码 `probe1-source.py` / `probe2-source.py`）。把两个输出整理成 `docs/tushare-field-map.md`，每行形如：

```markdown
| api_name | 参数 | 字段名 | 样例值 |
|---|---|---|---|
| daily | ts_code,start_date,end_date | ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount | ... |
```

同时在文件开头记下这几件事（**每一条都是 Task 4/5/6 的实现依据，缺一条就有一处会写错**）：

1. **日期参数语义表**：哪些接口的 `start_date`/`end_date` 是公告日区间、哪些是报告期区间——P0 实测两者不一致（`fina_indicator` 是报告期，`income`/`balancesheet`/`cashflow` 是公告日）
2. **point-in-time 结论**：每个报告期只返回一行且 `update_flag="1"`（已更正），原始值不可得；把实测的 `ann_date` 与 `n_income_attr_p` 写进去
3. **重复行**：`cashflow period=...` 返回了 2 行相同数据（vendor 必须去重）
4. **错误码实测**：探测中出现的每个非零 `code` 及其 `msg`（Task 3 要按这些码做映射）
5. **接口可用性**：`anns_d`/`news`/`cctv_news`/`irm_qa_sh` 无权限（40203），`announcement` 等不存在（40101），`report_rc` 与 `major_news` 可用
6. **延迟与单位**：单次调用中位 ~1.5s；`vol` 手、`amount` 千元、`total_share` 万股、`total_mv`/`circ_mv` 万元、报表金额 元

- [ ] **Step 4: 提交**

```bash
git add backend/tools/tushare_probe.py docs/tushare-field-map.md
git commit -m "Tushare probe: map the real response shapes of every endpoint the vendor uses"
```

---

### Task 2: 标的规范化

**Files:**
- Create: `backend/deskapp/tushare_symbols.py`
- Test: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: 无
- Produces: `tushare_symbol(raw: str) -> str` —— 返回 Tushare 的 `ts_code` 写法：`600519.SH` / `000001.SZ` 原样保留（**不做** Yahoo 的 `.SH`→`.SS` 转换），`.HK` 保留，裸 6 位数字原样返回（无法判定交易所），其余 `strip().upper()`。

- [ ] **Step 1: 写失败的测试**

在 `backend/tests/test_tushare.py` 中新增（文件头照 `test_free_data.py` 的风格写模块 docstring）：

```python
class TushareSymbols(unittest.TestCase):
    def test_shanghai_code_keeps_the_sh_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("600519.sh"), "600519.SH")

    def test_shenzhen_code_keeps_the_sz_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("000001.sz"), "000001.SZ")

    def test_a_bare_six_digit_code_is_returned_as_typed(self):
        """Tushare cannot infer the exchange from a bare code; the caller decides."""
        self.assertEqual(tushare_symbols.tushare_symbol("600519"), "600519")

    def test_a_us_ticker_is_upper_cased_and_unchanged(self):
        self.assertEqual(tushare_symbols.tushare_symbol(" nvda "), "NVDA")
```

导入方式（`deskapp` 是包，`backend/` 在测试的 sys.path 上）：
```python
from deskapp import tushare_symbols
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: `ImportError: cannot import name 'tushare_symbols'`

- [ ] **Step 3: 实现 `tushare_symbol()`**

在 `backend/deskapp/tushare_symbols.py`：

```python
"""Canonical Tushare ts_code for a user-typed symbol.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; Yahoo spells Shanghai
``.SS`` (see the engine's symbols.py). This module keeps the Tushare spelling,
so ``600519.SH`` survives a round trip.
"""

from __future__ import annotations


def tushare_symbol(raw: str) -> str:
    """Return the Tushare ``ts_code`` for a user-typed symbol."""
    if not isinstance(raw, str) or not raw.strip():
        return raw
    return raw.strip().upper()
```

- [ ] **Step 4: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 4 tests PASS

- [ ] **Step 5: 提交**

```bash
git add backend/deskapp/tushare_symbols.py backend/tests/test_tushare.py
git commit -m "Tushare vendor: normalize symbols to the ts_code spelling the API expects"
```

---

### Task 3: 客户端层——请求、错误映射、限流、缓存

**Files:**
- Create: `backend/deskapp/tushare_client.py`
- Modify: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: `TUSHARE_TOKEN` 环境变量；`Task 1` 映射表里记录的真实错误码
- Produces:
  ```python
  TUSHARE_API = "https://api.tushare.pro"

  def clamp_as_of(date_str: str | None) -> str:
      """Return date_str as YYYY-MM-DD, or today when it is None or in the future.
      A future as-of must never pull in data published after the run."""

  class TushareClient:
      def __init__(self, token: str | None = None, cache_dir: Path | None = None,
                   min_interval: float = 0.05) -> None: ...
      def call(self, api_name: str, params: dict) -> list[dict]:
          """POST one Tushare call; returns rows as dicts keyed by the response's field names.
          Raises NoMarketDataError / VendorUnavailableError / VendorNotConfiguredError."""
  ```
  错误映射（按 Task 1 实测的码校准，**实测优先**）：
  - `code == 0` → 返回 `[dict(zip(fields, item)) for item in items]`
  - token 无效的码（实测 `-2001` 或 `40002`）→ `VendorNotConfiguredError`，消息**不含 token**
  - 频率超限的码（实测 `40003` / `40202`）→ `VendorUnavailableError`
  - 积分/权限不足的码（实测 `40203`）→ `VendorUnavailableError`，消息说明是权限问题
  - 其他非零码 → `VendorUnavailableError`，消息带原始 `msg`
  - `requests` 异常（超时/连接失败）→ `VendorUnavailableError`

- [ ] **Step 1: 写失败的测试**

在 `backend/tests/test_tushare.py` 新增 `class TushareClientCalls(unittest.TestCase)`，用一个假 transport（构造 `TushareClient` 后把它的 `_post` 替换成返回预设 payload 的函数）覆盖：

```python
    def test_a_zero_code_response_becomes_rows(self):
        """Rows come back as dicts keyed by the response's own field names."""
        # payload: {"code": 0, "data": {"fields": ["ts_code","close"], "items": [["600519.SH","1500.0"]]}}
        # -> [{"ts_code": "600519.SH", "close": "1500.0"}]

    def test_an_invalid_token_becomes_a_not_configured_error(self):
        # payload code=-2001 -> VendorNotConfiguredError, and str(exc) has no token in it

    def test_a_rate_limit_code_becomes_an_unavailable_error(self):
        # payload code=40003 -> VendorUnavailableError

    def test_an_unknown_error_code_carries_the_message(self):
        # payload code=99999 msg="weird" -> VendorUnavailableError, "weird" in str(exc)

    def test_a_transport_failure_becomes_an_unavailable_error(self):
        # _post raises requests.Timeout -> VendorUnavailableError

    def test_a_response_missing_a_field_raises_rather_than_returning_a_short_row(self):
        """A row that lost a column must not print as a zero; raise instead."""
        # fields=["ts_code","close"], items=[["600519.SH"]] -> a row with no "close"

    def test_rows_are_cached_and_a_second_call_makes_no_request(self):
        # tmp_path cache dir; two calls -> the transport is invoked once

    def test_the_cache_key_separates_different_parameters(self):
        # same api_name, different params -> two transport calls

    def test_the_cache_key_separates_different_field_lists(self):
        """Same params, different field list -> two transport calls.
        The rows carry different columns, so one cache entry cannot serve both."""

    def test_a_response_at_the_row_cap_is_fetched_in_split_windows(self):
        """A capped response is re-queried in half-windows and the rows merged.
        Splitting is independent of which end the server keeps."""

    def test_clamp_as_of_passes_a_past_date_through(self):
        """clamp_as_of('2025-11-25') == '2025-11-25'."""

    def test_clamp_as_of_replaces_a_future_date_with_today(self):
        """A future as-of must never pull in data published after the run."""

    def test_clamp_as_of_defaults_to_today(self):
        """clamp_as_of(None) is today's date."""
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: `ImportError: cannot import name 'tushare_client'`

- [ ] **Step 3: 实现 `TushareClient`**

在 `backend/deskapp/tushare_client.py`：

- 从 `tradingagents.dataflows.errors` 导入三个错误类型（该模块无副作用，可直接 import）
- 实现 `clamp_as_of(date_str)`：`YYYY-MM-DD` 原样返回；`None` → 今天；**在未来的日期 → 今天**（Task 4 与 Task 5 都调它，不要各写一份）
- **空白标的前置拦截**：`ts_code` 为空或纯空白时**直接抛 `NoMarketDataError`**，不要把它发给 API
  （`tushare_symbol("   ")` 会返回 `"   "`，见 Task 2 的评审记录）
- `_post(api_name, params, fields="") -> dict`：用 `requests.post(TUSHARE_API, json={...}, timeout=30)`，body 里带 `{"api_name":..., "token":..., "params":..., "fields":fields}`
- `call(api_name, params, fields="")`：走缓存 → `_post` → 按 `code` 分派。**`fields` 必须一路传下去**（`_post`、缓存键都要带）
- 缓存：`<cache_dir>/<api_name>-<md5(params+fields)>.json`，存 `{"fields":..., "items":[...]}`；`cache_dir` 为 None 时不缓存。**缓存键必须包含 `fields`**——同一组 params 用不同字段集请求，返回的列不同，共用缓存键会串数据
- 限流：`min_interval` 秒的最小请求间隔（`time.monotonic()` 比较），间隔不足则 `time.sleep` 补足
- 缓存文件为空或字段不全 → 视为 miss，重新请求（照 `vendors/yahoo/ohlcv.py` 的防毒化处理）
- 任何异常消息里不出现 token
- **撞上限就二分日期窗口再查**：`call()` 发现返回行数 ≥ 该 api 的上限时，把 `start_date`/`end_date` 各切一半重查，递归到每段都低于上限，合并去重后返回。**这样与"服务端保留最早还是最新的行"无关**——每段都能完整取回
- **上限阈值取偏小的那个**：文档口径与实测不一致时用**文档值**（`report_rc` 文档 3000 / 实测 5000 → 取 **3000**）。分割得早只是多几次调用，分割得晚就是静默丢数据——两者不对称，只能往保守的一边偏。已知上限：`major_news` 800（实测硬上限）、`report_rc` 3000（文档）、`anns_d` 2000（文档）
- **字段集要显式请求**：P0 实测 `report_rc` 的**默认列集在探测当天变过**（14 → 16 → 21 字段），与行数上限无关——所以默认集不可依赖 → 调用方列出所需字段，并按响应里实际返回的 `fields` 读值

- [ ] **Step 4: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 全部 PASS（含 Task 2 的 4 个）

- [ ] **Step 5: 提交**

```bash
git add backend/deskapp/tushare_client.py backend/tests/test_tushare.py
git commit -m "Tushare vendor: map API error codes to the engine's vendor errors, cache and rate-limit calls"
```

---

### Task 4: 行情与时点复权

**Files:**
- Create: `backend/deskapp/tushare_market.py`
- Modify: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: `TushareClient.call()`、`tushare_symbol()`
- Produces:
  ```python
  def get_tushare_stock(symbol: str, start_date: str, end_date: str) -> str
  def get_tushare_indicators(symbol: str, indicator: str, as_of_date: str, look_back_days: int) -> str
  ```
  两个函数**必须与引擎的 vendor 契约签名一致**（照 `vendors/yahoo/market.py:18` 与 `:68` 的参数名与顺序，参数名要一致，因为引擎按位置传参但 `Annotated` 描述会进 LLM 的工具 schema）。

- [ ] **Step 1: 写失败的测试**

```python
class TushareMarket(unittest.TestCase):
    def test_the_price_is_adjusted_with_the_factor_known_on_the_as_of_date(self):
        """A price is adjusted by the factor in force on the as-of date, not today's factor."""

    def test_a_factor_published_after_the_as_of_date_is_not_used(self):
        """The as-of filter must not pick up a factor that was published later."""

    def test_both_sides_of_an_ex_dividend_date_use_one_adjustment_basis(self):
        """A factor change between two trading days must not split the series."""

    def test_an_as_of_date_in_the_future_is_clamped_to_today(self):
        """Asking for tomorrow must not fetch tomorrow's factor."""

    def test_a_symbol_tushare_does_not_know_has_no_rows(self):
        """Empty result -> NoMarketDataError, not an empty string."""
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: `ImportError: cannot import name 'tushare_market'`

- [ ] **Step 3: 实现 `get_tushare_stock()`**

- `ts_code = tushare_symbol(symbol)`
- 取 `daily`（`start_date`/`end_date` 转 `YYYYMMDD`），再取 `adj_factor`（同一区间）
- **复权基准**：基准因子 = **as-of 当天或之前最近一个交易日**的 `adj_factor`（as-of 是非交易日就取它之前最近的那个）。
  区间内每一天的价 = `close × factor(d) / factor_base`，即"以 as-of 为基准的前复权价"。
  **绝不能用今天的因子去算历史价**——除权会改写历史价格，那是前视偏差。
  注意：`adj_factor` 的 `start_date`/`end_date` 是**交易日区间**（与三大报表的公告日区间不同，别混）。
- `as_of` 取 `end_date`；若 `end_date` 在未来，用 `clamp_as_of()` clamp 到今天（Review Focus #2）
- 无行 → `raise NoMarketDataError(symbol, ts_code, "tushare daily returned no rows")`
- **单位必须换算并标注**：Tushare 的 `vol` 是**手**（×100 得股）、`amount` 是**千元**（×1000 得元）。
  Yahoo 路径给的是股和元——不同 provider 给同名列不同单位，分析师会直接混着看。输出成**股**和**元**，并标注单位
- **陈旧数据检查**（照 yahoo 路径的 `_assert_ohlcv_not_stale`）：最后一行的日期离 as-of 超过阈值就抛
  `NoMarketDataError`（"有行但很旧"比"没行"更危险——空结果会被引擎转成 no-data 哨兵，旧价格会被分析师当真）
  ⚠️ **阈值要比引擎的 10 天宽**：A 股长假会让两个交易日之间相隔最多 **11 个自然日**
  （例如 2024-02-08 → 02-19 的春节），引擎的 10 天（`vendors/yahoo/ohlcv.py:18`，"足够跨过长假期周末"）
  是按美股假期定的。**用 20 个自然日**，并在代码里写明理由。停牌股（数月没数据）仍会被正确判为陈旧
- **输出格式与 yahoo 版一致**（分析师读的是同一份结构）：
  ```
  # Stock data for {ts_code} from {start_date} to {end_date}
  # Total records: {n}

  {CSV:Date,Open,High,Low,Close,Volume}
  ```
  数值四舍五入到 2 位小数（照 yahoo 版）。CSV 的列名与 yahoo 版对齐（`Open`/`High`/`Low`/`Close`/`Volume`），
  日期按升序

- [ ] **Step 4: 实现 `get_tushare_indicators()`**

- 取 `look_back_days` 个自然日窗口的 `daily`（同样按 as-of 基准复权、单位换算成股/元）
- **`indicator` 支持的名字全集**（与 `vendors/yahoo/market.py` 的 `get_stock_stats_indicators_window` 一致）：
  `close_50_sma` `close_200_sma` `close_10_ema` `macd` `macds` `macdh` `rsi` `boll` `boll_ub` `boll_lb` `atr` `vwma` `mfi`
  不在名单里 → `ValueError`，消息与引擎里那份一致（`f"Indicator {indicator} is not supported. Please choose from: ..."`）
- **用 `stockstats` 算，不要自己写公式**——引擎的 yahoo 路径用的就是它（`from stockstats import wrap`），
  复用同一个库，两个数据源的指标口径才一致。
  **注意列名**：Tushare 的字段是 `vol` 不是 `volume`，而 `stockstats.wrap()` 只把列名转小写、**不会**把 `vol` 认成 `volume`
  → 喂进去之前必须把 `vol` 重命名成 `volume`，否则 `vwma`/`mfi` 会算错
- **指标名与用法说明放在 `backend/deskapp/tushare_indicators.py`**（模块级 dict，13 项）。
  ⚠️ **这份文案是镜像引擎的 yahoo vendor**（`TradingAgents/.../vendors/yahoo/market.py` 里函数内部的
  `best_ind_params`）——它是**函数局部变量，外部导入不到**，所以只能自己带一份。
  docstring 里写明来源与"引擎改了文案这里要跟着改"。
  **必须带**：引擎的工具 docstring 只说了"每次调一个指标"，各指标怎么用（"Apply 70/30 thresholds..."）
  只出现在 vendor 输出的末尾段落里。少了它，A 股 run 的分析师读到的提示就比美股 run 少——
  这是 prompt 层面的不受控变量，而这个项目恰恰在意 prompt 的可比性
- **输出结构与 yahoo 版一致**：
  ```
  ## {indicator} values from {before} to {end_date}:

  {date}: {value}
  ...

  {用法说明}
  ```
  不在名单里的指标 → `ValueError`，消息与引擎那份一致
- **按自然日逐日列出**，非交易日标 `"N/A: Not a trading day (weekend or holiday)"`（照 yahoo 路径的做法）
- 返回同 `get_tushare_stock` 的表格格式

- [ ] **Step 5: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 全部 PASS

- [ ] **Step 6: 提交**

```bash
git add backend/deskapp/tushare_market.py backend/tests/test_tushare.py
git commit -m "Tushare vendor: adjust prices with the factor known on the as-of date, not today's"
```

---

### Task 5: 三大报表与财务指标

**Files:**
- Create: `backend/deskapp/tushare_statements.py`
- Modify: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: `TushareClient.call()`、`tushare_symbol()`
- Produces:
  ```python
  def get_tushare_balance_sheet(ticker: str, freq: str = "quarterly", as_of_date: str | None = None) -> str
  def get_tushare_cashflow(ticker: str, freq: str = "quarterly", as_of_date: str | None = None) -> str
  def get_tushare_income_statement(ticker: str, freq: str = "quarterly", as_of_date: str | None = None) -> str
  def get_tushare_fundamentals(ticker: str, as_of_date: str | None = None) -> str
  ```
  签名与引擎的 vendor 契约一致（照 `vendors/sec_edgar.py:240/245/255` 与 `vendors/yahoo/fundamentals.py:23`）。

- [ ] **Step 1: 写失败的测试**

```python
class TushareStatements(unittest.TestCase):
    def test_a_period_not_announced_by_the_as_of_date_is_invisible(self):
        """A quarter announced after the as-of date must not appear."""

    def test_a_period_announced_before_the_as_of_date_is_visible(self):
        """A quarter announced on or before the as-of date appears."""

    def test_each_figure_carries_its_announcement_date(self):
        """Every printed figure shows the date it was announced, so a reader can judge vintage."""

    def test_the_latest_period_wins(self):
        """When several rows cover one period, the most recently announced wins."""

    def test_an_as_of_date_in_the_future_is_clamped_to_today(self):
        """A future as-of must not pull in a not-yet-announced period."""

    def test_a_symbol_tushare_does_not_know_has_no_rows(self):
        """Empty result -> NoMarketDataError."""
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: `ImportError: cannot import name 'tushare_statements'`

- [ ] **Step 3: 实现三个报表函数**

**日期参数语义（P0 实测，接口之间不一致，必须照此实现）**：

| 接口 | `start_date`/`end_date` 的含义 | `period` |
|---|---|---|
| `income` / `balancesheet` / `cashflow` | **公告日（ann_date）区间** | 可用，取单个报告期 |
| `fina_indicator` | **报告期（end_date）区间** | 可用，取单个报告期 |

所以：三大报表用 `period` 取指定报告期，或用公告日区间取"截至某日已公告的全部报告"；**`fina_indicator` 绝不能用公告日区间**（P0 实测：窗口 20250101-20251231 返回了 ann_date=20260417 的报告期 20251231，其公告日在窗口外）。

- 调 `income` / `balancesheet` / `cashflow`，参数 `ts_code` + `period`（按 `freq` 推：quarterly→季报期末，annual→年报期末）
- **公告日过滤**：`ann_date <= as_of_date`（`as_of_date` 为 None 则不过滤，但 clamp 到今天）
- **去重**：P0 实测 `cashflow period=20250930` 返回 2 行完全相同的数据。渲染前按整行字段元组去重
- 同一 `end_date` 有多行时，取 `ann_date` 最大的一行（最近公告的版本）
- 输出的每一行都带 `Period End | Announced | <指标列>`，**公告日必须在表里**（Review Focus #2 的落点）
- **输出格式与引擎的 SEC EDGAR 版一致**（`vendors/sec_edgar.py` 的 `_statement()`）——分析师读的是同一份结构：
  ```
  # {Title} for {ts_code} ({freq}), CNY in millions unless the row says otherwise
  # Tushare {api_name} announced on or before {as_of_date}, at the values announced then

  {label},{period},{period},...
  {label},{value},{value},...
  ```
  金额**按百万元计**（元 ÷ 1e6），与美股路径的 "USD in millions" 同量级——**不要用亿元**，
  否则 A 股和美股的数字量级不同，跨市场比较时分析师要多做一次心算
  数字是**纯数字**（不带千分位逗号——那会把 CSV 字段切开），照 SEC 版 `f"{value:.0f}"` 的做法
- 指标列：从映射表里挑该接口最核心的若干列（`income` 取 `revenue`/`operate_profit`/`total_profit`/`n_income`/`n_income_attr_p`；`balancesheet` 取 `total_assets`/`total_liab`/`total_hldr_eqy_exc_min_int`/`money_cap`；`cashflow` 取 `n_cashflow_act`/`n_cashflow_inv_act`/`n_cash_flows_fnc_act`/`c_fr_sale_sg`）。**以映射表的真实字段名为准**
- 无行 → `NoMarketDataError`

- [ ] **Step 4: 实现 `get_tushare_fundamentals()`**

- 调 `daily_basic`（`pe_ttm`/`pb`/`ps_ttm`/`total_mv`/`circ_mv`/`turnover_rate`/`dv_ttm`）与 `fina_indicator`（`roe`/`roe_dt`/`grossprofit_margin`/`netprofit_margin`/`debt_to_assets`/`current_ratio`/`quick_ratio`/`eps`/`bps`/`ocfps`）
- **`daily_basic` 用日期区间取**（实测支持 `start_date`/`end_date`）：传 `[as_of 的上一交易日, as_of]`，再取 `trade_date` 最大的一行。
  **不要为每一天发一次请求**——单次调用实测中位 1.5 秒，逐日取会变成几分钟
- **`fina_indicator` 用 `period` 取**（`start_date`/`end_date` 在这个接口是**报告期**区间，不是公告日区间，见 §1.1 的日期语义表）。
  取到多行后**按 `ann_date <= as_of` 过滤、去重、取最新报告期**
- ⚠️ **`gross_margin` 是金额不是毛利率**（实测 `117269735582.09` 元），**`grossprofit_margin` 才是毛利率**（实测 `91.29`）。
  两个字段只差一个词，用错会把 1170 亿当成 117% 的毛利率印给分析师。**只用 `grossprofit_margin`**
- 输出照 `vendors/yahoo/fundamentals.py` 的 `fields` 列表风格：`("Label", value)` 逐行渲染
- **同样带公告日**：`fina_indicator` 的数值必须带 `ann_date`
- **未来函数防护**：`daily_basic` 按 `as_of_date` 取那一天的快照（不是今天）；`as_of_date` 在未来 → 用 `clamp_as_of()` clamp 到今天
- **单位必须换算并标注**：`total_mv`/`circ_mv` 是**万元**（茅台实测 180909216.61 万元 = 1809.09 亿），
  换算成**主币种单位**（×10000 得元）并标 `CNY`——与 Yahoo 路径同口径（它给的是主币种单位 + 货币代码），
  这样同一个数字在两个 provider 下含义一致；`total_share` 是**万股**，换算成股
  ⚠️ 别用"亿元"：Yahoo 路径给的是主币种单位，混用会让跨市场比较失去可比性

- [ ] **Step 5: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 全部 PASS

- [ ] **Step 6: 提交**

```bash
git add backend/deskapp/tushare_statements.py backend/tests/test_tushare.py
git commit -m "Tushare vendor: filter statements by announcement date and label every figure with it"
```

---

### Task 6: 公告与新闻

**Files:**
- Create: `backend/deskapp/tushare_news.py`
- Modify: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: `TushareClient.call()`、`tushare_symbol()`
- Produces:
  ```python
  def get_tushare_news(symbol: str, start_date: str, end_date: str) -> str
  def get_tushare_global_news(as_of_date: str, look_back_days: int | None = None, limit: int | None = None) -> str
  ```
  ⚠️ **参数顺序必须与引擎的位置调用一致**：引擎是
  `route_to_vendor("get_news", ticker, start_date, end_date)` 和
  `route_to_vendor("get_global_news", as_of(...), look_back_days, limit)`
  （见 `TradingAgents/tradingagents/agents/tools.py:191` 与 `:215`）。
  写反了窗口会颠倒，而**不会报错**——是最难发现的那类错。

  **`get_global_news` 为什么也要做**：新闻分析师**同时**调用 `get_news`（关于该标的）和
  `get_global_news`（宏观面新闻）。若只换前者，A 股 run 的宏观新闻仍是美股头条，
  分析师会拿到"关于中国白酒的研报 + 美股宏观头条"这种混源画面。
  `get_global_news` 用 `major_news`（重点新闻）即可。

- [ ] **Step 1: 写失败的测试**

```python
class TushareNews(unittest.TestCase):
    def test_announcements_come_back_in_the_requested_window(self):
        """Rows outside [start_date, end_date] are dropped."""

    def test_a_row_keeps_its_title_and_date(self):
        """The printed row carries the announcement date and title."""

    def test_no_rows_raises_no_market_data(self):
        """Empty result -> NoMarketDataError, not an empty string."""
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: `ImportError: cannot import name 'tushare_news'`

- [ ] **Step 3: 实现 `get_tushare_news()`**

**接口选择（P0 实测 + 官方文档 doc_id=292 / 415 / 176；计划原定的 `announcement`/`news` 账号无权限）**：

| 接口 | 权限 | 状态 |
|---|---|---|
| `anns_d`（沪深公告） | 独立权限 1000 元/年 | 40203 无权限 |
| `research_report`（券商研究报告，带 `abstr` 摘要） | 独立权限 500 元/年 | 40203 无权限 |
| `report_rc`（券商**盈利预测**） | 积分：10000 分以上无总量限制 | **可用** ✅ |
| `major_news`（重点新闻） | 独立权限 | **可用** ✅ |
| `news` / `cctv_news` / `irm_qa_sh` | 独立权限 | 40203 无权限 |
| `announcement` / `anns` / `news_sentiment` / `stock_news` | — | 40101 接口不存在 |

- 主源用 **`report_rc`**（按 ts_code 过滤，带评级与预测），`major_news` 作为补充
- **必须显式请求 `fields`**：`fields="ts_code,name,report_date,report_title,org_name,quarter,rating,max_price,min_price,eps,pe,roe,ev_ebitda,op_rt,op_pr,tp,np"`。不依赖默认集——P0 实测默认列集在探测当天变过（14 → 16 → 21 字段），与行数上限无关；且按响应里实际返回的 `fields` 读值
- **一份研报多行**：同一份研报按预测报告期（`quarter`）分行（茅台 2027Q4/2026Q4 各一行）。**按研报聚合**再渲染，否则 68 行会被当成 68 份研报
- **字段语义（doc_id=292 权威口径，别按名字猜）**：`op_rt`=预测营业收入、`op_pr`=预测营业利润、`tp`=预测利润总额、`np`=预测净利润，**这四个单位都是万元**；`eps`=预测每股收益（元）；`rating`=卖方评级（字符串，如"强烈推荐"）；`max_price`/`min_price`=预测最高/最低目标价（元，**常为 null**）；`op_pr` 也常为 null
- **单位必须换算**：万元在茅台这种标的上是 8 位数（19406300 万元 = 1940.63 亿），小盘股是 6 位数 →
  渲染时统一折算并写明单位，否则分析师会把它当脏数据。
  **预测金额（`op_rt`/`op_pr`/`tp`/`np`）按百万元计**（万元 ÷ 100），与 Task 5 的三大报表同量级；
  **目标价（`max_price`/`min_price`）和 `eps` 保持元**（每股口径，Yahoo 路径的每股数字也是本币种元），
  每列标注自己的单位
- **必须带日期区间**：`report_rc` 不带 `start_date`/`end_date` 会撞条数上限；加上区间后 600519.SH 一个月是 68 行
- **日期过滤**：请求参数用 `end_date = as_of`，并且对返回行再按 `report_date <= as_of` 过滤一次（`as_of` 经 `clamp_as_of` 处理）。请求参数里的 `end_date` 和过滤用的 `as_of` 是同一个日期，别混用
- **输出格式与 yahoo 版一致**：
  ```
  ## {ticker} News, from {start_date} to {end_date}:

  ### {title} (source: {org})
  {日期 | 评级 | 目标价 | EPS}
  ```
  （照 `vendors/yahoo/news.py:124` 的 `## ... News, from ... to ...:` 抬头与 `:78` 的
  `### {title} (source: {publisher})` 条目格式）
- **一份研报多行**：同一份研报按预测报告期（`quarter`）分行（茅台 2027Q4/2026Q4 各一行）。
  **按研报聚合**再渲染，否则 68 行会被当成 68 份研报
- 最多 `limit` 条，超出截断但**必须在返回文本末尾写明**"还有 N 条未显示"（不静默截断）
- 无行 → `NoMarketDataError`
- 沪深公告（`anns_d`）与研报摘要（`research_report`）需另购这件事写进 `docs/tushare-a-share.md` 的覆盖缺口章节

- [ ] **Step 3b: 实现 `get_tushare_global_news()`**

- 只用 `major_news`（重点新闻，全市场，不按标的过滤），窗口是 `[as_of - look_back_days, as_of]`
- `look_back_days` 为 None → 取配置里的默认值（引擎的 `global_news_lookback_days`），
  `limit` 为 None → 同理（`global_news_article_limit`）；两者都要能从引擎配置读到
- 输出格式照 yahoo 版（`vendors/yahoo/news.py:137` 的签名与抬头）
- `major_news` 的单次上限是 **800 行**（实测硬上限）→ 客户端会二分日期窗口重查；
  若窗口本身超过 800 行的量级，返回文本里要写明被截断了多少

- [ ] **Step 4: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git add backend/deskapp/tushare_news.py backend/tests/test_tushare.py
git commit -m "Tushare vendor: serve A-share announcements and news within the requested window"
```

---

### Task 7: 接线——注册、变体、token

**Files:**
- Create: `backend/deskapp/tushare_vendor.py`
- Modify: `backend/deskapp/settings.py`（`KEY_ALLOWLIST`、`engine_config()`）
- Modify: `backend/deskapp/variants.py`（`VARIANTS`）
- Modify: `backend/deskapp/api.py`（启动时注册）
- Modify: `.env.example`
- Modify: `backend/tests/test_tushare.py`

**Interfaces:**
- Consumes: Task 2/4/5/6 的函数
- Produces:
  ```python
  # backend/deskapp/tushare_vendor.py
  TUSHARE_METHODS: dict[str, Callable] = {
      "get_stock_data": get_tushare_stock,
      "get_indicators": get_tushare_indicators,
      "get_fundamentals": get_tushare_fundamentals,
      "get_balance_sheet": get_tushare_balance_sheet,
      "get_cashflow": get_tushare_cashflow,
      "get_income_statement": get_tushare_income_statement,
      "get_news": get_tushare_news,
      "get_global_news": get_tushare_global_news,
  }

  def install_tushare_vendor() -> int:
      """Register the Tushare vendor into the engine's VENDOR_METHODS. Returns the count."""
  ```
  以及变体 id **`tushare_cn`**（`VARIANTS["tushare_cn"]`，带 `label` 与 `detail`）。

- [ ] **Step 1: 写失败的测试**

```python
class TushareWiring(unittest.TestCase):
    def test_the_variant_is_listed_for_the_ui(self):
        """VARIANTS carries a tushare_cn entry with a label and a detail."""

    def test_the_variant_routes_every_tushare_method(self):
        """engine_config(variant="tushare_cn") names tushare for every method in TUSHARE_METHODS."""

    def test_a_run_without_the_variant_keeps_the_default_vendors(self):
        """tool_vendors stays empty by default, so the US path is untouched."""

    def test_the_token_is_allowlisted(self):
        """TUSHARE_TOKEN is in KEY_ALLOWLIST, so load_keys() will read it from .env."""

    def test_install_registers_the_vendor_in_the_engine(self):
        """After install_tushare_vendor(), the engine's VENDOR_METHODS carry a 'tushare' key."""
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 失败（`VARIANTS` 里没有 `tushare_cn`，`KEY_ALLOWLIST` 里没有 `TUSHARE_TOKEN`）

- [ ] **Step 3: 实现 `tushare_vendor.py`**

```python
"""The Tushare vendor: the engine's tool implementations, registered at runtime.

The TradingAgents clone is never edited (see deskapp/variants.py). This module
registers the Tushare implementations into the engine's VENDOR_METHODS, and a
run selects them through the ``tushare_cn`` variant's ``tool_vendors``.
"""
```

- `TUSHARE_METHODS` 按上面的接口块定义
- `install_tushare_vendor()`：`from tradingagents.dataflows import router as interface`，然后对每个 method 做 `interface.VENDOR_METHODS.setdefault(method, {})["tushare"] = fn`；返回注册的条数（应为 8）

- [ ] **Step 4: 接线 settings / variants / api / .env.example**

- `settings.py` 的 `KEY_ALLOWLIST`：在元组里加 `"TUSHARE_TOKEN"`
- `settings.py` 的 `engine_config()`：加分支
  ```python
  if variant == "tushare_cn":
      from .tushare_vendor import TUSHARE_METHODS
      cfg["tool_vendors"] = {m: "tushare" for m in TUSHARE_METHODS}
  ```
  （放在既有的 `if variant in ("pit_valuation", ...)` 分支之后）
- `variants.py` 的 `VARIANTS`：加
  ```python
  "tushare_cn": {"label": "Tushare A 股", "detail": "行情、三大报表、财务指标和公告走 Tushare（中国版端点）。仅适用于 A 股标的（.SH/.SZ）；美股标的请用默认变体。"},
  ```
- `api.py`：在 `lifespan()` 里 `load_keys()` 之后（`api.py:43`）调用 `install_tushare_vendor()`。
  必须在任何 run 之前注册——`route_to_vendor` 是按 `VENDOR_METHODS[method][vendor]` 取实现的，缺了就抛 ValueError。
  注意 `install_variants()` 是在 **run 时**（`runner.py:40`，`RunManager` 构造时）调的，它会遍历
  `VENDOR_METHODS["get_fundamentals"]` 把每个 vendor 都包一层 `_with_valuation`。
  **这不冲突**：一次 run 只有一个变体 id（`CURRENT_CAPTURE.variant`），
  `_with_valuation` 的 `pit_valuation` 分支只在变体正好是 `pit_valuation` 时才触发，而那是 SEC 专属的。
  Tushare 的 `get_tushare_fundamentals(ticker, as_of_date=None)` 位置参数顺序与包装器调用的
  `fn(ticker, curr_date, *args, **kwargs)` 一致，不会错位
- `.env.example`：加 `TUSHARE_TOKEN=`（放在 LLM provider 段之后，注释说明它是 token 不是 API key）

- [ ] **Step 5: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: 全部 PASS

- [ ] **Step 6: 跑一遍既有测试，确认没弄坏东西**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest discover -s tests -v`
Expected: 全部 PASS（尤其 `test_variants.py`、`test_runconfig.py`、`test_free_data.py`）

- [ ] **Step 7: 提交**

```bash
git add backend/deskapp/tushare_vendor.py backend/deskapp/settings.py backend/deskapp/variants.py backend/deskapp/api.py .env.example backend/tests/test_tushare.py
git commit -m "Tushare A-share variant: register the vendor at runtime and route the run's tools to it"
```

---

### Task 8: 端到端验证与用户文档

**Files:**
- Create: `docs/tushare-a-share.md`
- Modify: `backend/tests/test_tushare.py`（补一个离线的端到端用例）

**Interfaces:**
- Consumes: 全部前置任务
- Produces: `docs/tushare-a-share.md`

- [ ] **Step 1: 写一个离线的端到端测试**

```python
class TushareEndToEnd(unittest.TestCase):
    def test_a_run_configured_for_tushare_reaches_the_tushare_implementation(self):
        """engine_config(variant='tushare_cn') + route_to_vendor lands on the Tushare function.

        Install the vendor, build the run config, then call the engine's router
        with a stubbed client and assert the Tushare implementation was used.
        """
```

- [ ] **Step 2: 运行测试确认通过**

Run: `cd /projects/glassbench/backend && ../.venv/bin/python -m unittest tests.test_tushare -v`
Expected: PASS

- [ ] **Step 3: 手工端到端验证（需要真实网络与 token）—— 由控制者执行，不是实现代理**

  这一步要重启服务、跑一次真实 run（消耗 LLM 额度、耗时 4–9 分钟），而且要碰 `.env` 里的凭证。
 实现代理只做 Step 1/2/5/6（离线测试 + 文档 + 提交）；控制者（会话）在评审通过后执行本步。

重启服务，跑一个 A 股标的：

```
! systemctl restart glassbench.service
```

在 New run 里：变体选 "Tushare A 股"，provider 选 "MiniMax (CN)"，ticker 填 `600519.SH`，模型 id 填 `MiniMax-M3`。

Expected: run 跑完不报错；`/api/runs/<id>/events` 里能看到 `variant.applied` 且 `variant="tushare_cn"`；事件流里每个数据调用能看出走的是 tushare vendor。

- [ ] **Step 4: 确认美股链路未受影响**

同样重启后，用**默认变体**跑一个美股标的（如 `NVDA`），与改动前的行为比对。

Expected: 与改动前一致（美股走的仍是 yfinance / sec_edgar）。

- [ ] **Step 5: 写用户文档**

`docs/tushare-a-share.md` 至少包含：
1. 怎么申请 token、怎么放进 `.env`（`TUSHARE_TOKEN`）
2. 怎么在 New run 里选变体（"Tushare A 股"）与 A 股标的（`.SH`/`.SZ`）
3. **已知偏差**：A 股报表的数值是"截至今天追溯调整后的值"，与"当时所见的值"可能不同；每期都标了公告日，点时研究请以公告日为准。
   **并写明这与美股路径不对称**——SEC EDGAR 的 XBRL 是严格点时的，两边的数据时点口径不同，跨市场配对实验要谨慎解读
4. 哪些数据 Tushare 没有（A 股情绪、公告、研报摘要），因此这些 agent 在 A 股标的上会拿到 `NO_DATA_AVAILABLE`
5. 复权口径：以 as-of 当天的复权因子为基准的前复权价；复权因子按交易日发布，as-of 非交易日取其之前最近一个
6. **覆盖缺口与升级路径**：沪深公告 `anns_d` 需单独开通（1000 元/年，只有标题和 PDF 链接，正文不在返回里）；
   券商研报摘要 `research_report` 需单独开通（500 元/年，带 `abstr`）——现有 `report_rc` 只有评级和预测数字，没有摘要。
   **本实现走 `report_rc` + `major_news`**（现有权限），新闻分析师在 A 股上因此偏薄
7. **接口限制**：单次条数上限（`major_news` 800、`report_rc` 3000 文档值、`anns_d` 2000），客户端撞上限会二分日期窗口重查；
   单次调用延迟约 1.5 秒（中位），所以首跑慢、之后走 `state/cache/`
8. **港股不支持**：Tushare 的港股代码是 5 位补零（`00700.HK`），与引擎 Yahoo 路径的 4 位（`0700.HK`）不同。
   输错的港股代码会得到 0 行 → `NO_DATA_AVAILABLE`，不会编数据，但港股暂不可用
9. **默认值别依赖**：Tushare 的默认列集在探测当天变过（14 → 16 → 21 字段），vendor 显式请求所需字段
10. 字段与单位的坑：`gross_margin` 是金额、`grossprofit_margin` 才是比率；报表金额是元（万元口径需折算）、
    `daily.vol` 是手、`daily.amount` 是千元、`total_mv`/`circ_mv` 是万元——本文档写清楚各接口的单位与换算

- [ ] **Step 6: 提交**

```bash
git add docs/tushare-a-share.md backend/tests/test_tushare.py
git commit -m "Tushare A-share: document the setup, the point-in-time caveat and the coverage gaps"
```

---

## 自检

**Spec 覆盖**：目标 1（完整链路）→ Task 4/5/6/7；目标 2（时点正确）→ Task 4/5 的公告日与复权因子测试；目标 3（不弄坏美股）→ Task 7 的 `test_a_run_without_the_variant_keeps_the_default_vendors` + Task 8 Step 4；目标 4（零新依赖）→ Global Constraints；目标 5（缺失走哨兵）→ Task 4/5/6 的 `NoMarketDataError` 测试。非目标全部未实现，符合 spec。

**Review Focus 五条归属**：#1 → Task 3；#2 → Task 4 + Task 5；#3 → Task 3；#4 → Task 4；#5 → Task 3。

**类型一致性**：`tushare_symbol()` / `TushareClient.call()` / 七个 vendor 函数 / `install_tushare_vendor()` 的名字与签名在引入处与使用处一致；变体 id 全程为 `tushare_cn`，vendor key 全程为 `tushare`。

**比例**：计划 8 个任务、约 55 个步骤，正文无函数体（只有测试断言与接口签名），实现细节留给执行者。
