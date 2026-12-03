# 前端新建回测表单 —— 方案

> 2026-12-04。目标：把"建回测走接口"变成"页面上能直接建"。
> 现状：只有 `POST /api/backtests` ✓，界面上的 **Backtests** 页只列已有的 ✓。
> 相关：`docs/user-guide.md`（§3 现在的用法 ✓）、`docs/a-share-user-guide.md` ✓。

---

## 1. 范围

**做**：在 **Backtests** 页加一个"新建回测"对话框 ✓，字段覆盖 `BacktestRequest` 的全部可用项 ✓，
建完直接出现在列表里 ✓（和现有卡片一样有 Start / Pause / Cancel ✓）。

**不做**：改回测的算法 ✓、改回放的规则 ✓、加"变体选择"（见 §8 的取舍 ✓）✓。

---

## 2. 为什么要"预算预览"

回测**建完不自动跑** ✓（要按 Start ✓）→ 所以建的过程是安全的 ✓。
但**预算在建的时候定死** ✓（建完不能改 ✗ → 只能重建一个 ✓），
而预算定得对不对，取决于**要跑多少次 run** ✓：

| 网格 | 格子数 | × 代码数 | 大约多少钱（$0.03~0.06 一次） |
|---|---|---|---|
| 一年周网格（52 周） | 52 | 1 | $1.6 – $3.1 |
| 两年周网格 | 104 | 1 | $3.1 – $6.2 |
| 两年周网格 | 104 | 2 | $6.2 – $12.5 |

**所以表单应该在建之前就告诉用户"这要跑多少次、大概要多少钱"** ✓ —— 否则预算只能瞎填 ✓。

→ **后端加一个预览接口**（§5 ✓）✓，表单据此显示并**建议一个预算** ✓。

---

## 3. 表单长什么样

样式**照 `New run` 的对话框抄** ✓（`RunsPage.tsx` 的 `NewRunDialog` ✓，类名 `dialog` / `field` /
`row2` / `seg` / `checks` / `input` / `select` / `hint` / `dialog-foot` ✓ 全部现成 ✓）✓。
因为字段更多，对话框比 run 的宽一点 ✓（`min(720px, 100%)` ✓，需要加一条 `.dialog-wide` ✓）。

| 字段 | 控件 | 默认值 | 说明 |
|---|---|---|---|
| **Name** | `input` | 自动生成：`600519.SH · 2024-06-01→2025-11-28` ✓ | 回测在列表里靠名字认 ✓，可以改 ✓ |
| **Tickers** | `input`（逗号分隔 ✓） | 空 ✓ | 和 New run 一样 ✓；A 股写 `.SH`/`.SS` ✓ |
| **Start / End** | 两个 `date` ✓ | start = 一年前 ✓、end = 今天 ✓ | end 必须晚于 start ✓ |
| **Sample** | `number`（可空 ✓） | 空 = **全网格** ✓ | 填了就是**试点**：在网格上均匀取 n 个日期 ✓ |
| **Analysts** | `checks` ✓ | market + fundamentals ✓ | 至少一个 ✓ |
| **Debate rounds** | `seg` 1/2/3 ✓ | 1 ✓ | 越深越贵 ✓ |
| **Provider** | `select` ✓ | `meta.providers[0]` ✓ | **新增** ✓（回测早先是写死 DeepSeek 的 ✓） |
| **Models · quick / deep** | 两个 `input` + `datalist` ✓ | 该 provider 的第一个 ✓ | 和 New run 同一套 ✓ |
| **Budget (USD)** | `number` ✓ | **按预览算的建议值** ✓ | 硬上限 ✓；超了就停 ✓ |

**不暴露的**：`variant` ✓（A 股代码自动选 ✓，和 New run 一致 ✓）、`engine` ✓（只有 TradingAgents ✓）。

### 表单里的三句提示（`hint` ✓）

1. **A 股日历**：填了 A 股代码时提示 *"A 股回测用 A 股的交易日历 ✓"*——
   因为周网格是**每周最后一个开市日** ✓，美股日历会把春节那周算进去 ✓。
2. **试点提示**：*"先填 Sample 跑几个日期试试 ✓——试点跑过的 run 后面能复用 ✓，不重复花钱 ✓"*
3. **预算**：*"预算花完就停 ✓，不会超 ✓"* ✓

### 预览那一块（表单下半部分的一行）

```
将跑 78 个日期 × 1 只 = 78 次 run，单次约 $0.03（历史同配置的平均）→ 预计 $2.34
建议预算：$3.00
```

*（数字来自预览接口 ✓；没填完就显示"填完上面就能算" ✓）*

---

## 4. 交互流程

1. 点 **New backtest**（页头 ✓ 和空状态里各一个 ✓ —— 现在空状态只写一句 "No backtests yet." ✓）
2. 对话框打开 ✓（默认值已填好 ✓，改 ticker 和日期就能用 ✓）
3. **改了日期/代码/分析师/轮数 → 400ms 防抖 → 调预览接口** ✓ → 显示次数与预估 ✓ → 自动填建议预算 ✓
   （**只在你改过预算之后才不再自动填** ✓ —— 否则会覆盖你想设的数 ✓）
4. **Create backtest** ✓ → `POST /api/backtests` ✓ → 卡片出现在列表里 ✓
5. **卡片上的 Start** ✓（现成的 ✓）→ 跑起来 ✓

**要不要"建完直接开跑"？** —— 见 §8 的取舍 ✓（建议：**两个按钮** ✓，"Create" 和
"Create and start" ✓；开跑前那一眼"要跑 78 次、大概 $2.3"已经在预览里看过了 ✓ ✓）。

---

## 5. 后端要加什么

**只有一个接口** ✓（其余全在前端 ✓）——

```python
@app.post("/api/backtests/preview")
def preview_backtest(req: BacktestRequest):
    """What this backtest would run: how many dates, how many runs, what it would cost.

    Nothing is created and no run is started: the preview only counts, so a
    budget can be set before anything is spent.
    """
    variant = _backtest_variant(req.tickers, req.variant)
    grid = weekly_dates(req.start, req.end, a_share=variant == TUSHARE_VARIANT)
    dates = sample_evenly(grid, req.sample) if req.sample else grid
    per_run = backtests.estimate_per_run(req.analysts, req.depth)
    runs = len(dates) * len(req.tickers)
    return {"grid_size": len(grid), "dates": len(dates), "runs": runs,
            "estimate_per_run_usd": per_run, "estimate_total_usd": per_run * runs}
```

* `weekly_dates` / `sample_evenly` / `estimate_per_run` **都是现成的** ✓（`backtest.py` ✓）✓
* **不产生副作用** ✓：不建回测、不跑 run ✓；A 股的日历请求会进本地存储 ✓（第二次预览就免费 ✓）
* 错误与 `create_backtest` 一样 ✓（日历取不到 → 502 带厂商的理由 ✓）

**测试**（`backend/tests/test_tushare.py` 或新文件 ✓）：
- 预览的**日期数 × 代码数 = run 数** ✓
- `sample` 生效时**日期数 = sample** ✓
- **不建任何东西** ✓（回测列表不变 ✓）
- A 股的预览用 A 股日历 ✓

---

## 6. 前端要改哪些文件

| 文件 | 改什么 |
|---|---|
| `frontend/src/api.ts` | 加 `createBacktest(body)` ✓ 和 `previewBacktest(body)` ✓ + 两个类型 ✓ |
| `frontend/src/pages/BacktestsPage.tsx` | 加 `NewBacktestDialog` 组件 ✓（放在这个文件里 ✓ —— 和 `NewRunDialog` 住在 `RunsPage.tsx` 里是同一个做法 ✓）+ 页头和空状态各一个按钮 ✓ |
| `frontend/src/styles.css` | 加一条 `.dialog-wide` ✓（其余类都现成 ✓ ✓） |

**不动** ✓：`BacktestResultsPage.tsx` ✓、卡片组件 ✓、路由 ✓ ✓。

---

## 7. 怎么验

前端没有测试框架 ✓（只有 `typecheck` 和 `build` ✓）→ 验证靠这三样 ✓：

```bash
cd frontend && npm run typecheck && npm run build     # 类型与构建 ✓
cd ../backend && ../.venv/bin/python -m unittest discover -s tests -v   # 后端 ✓
```

**手工过一遍** ✓：开页面 ✓ → 新建 ✓ → 看预览数字 ✓ → 建 ✓ → 卡片出现 ✓ →
Start ✓ → 进度动 ✓ → 点进去看收益 ✓。

---

## 8. 分步与取舍

### 分步

| 步 | 内容 | 大小 |
|---|---|---|
| 1 | 后端预览接口 + 测试 ✓ | 小 ✓ |
| 2 | 前端 api.ts 的两个函数 ✓ | 很小 ✓ |
| 3 | 对话框组件 + 页头按钮 ✓ | **主要工作量** ✓ |
| 4 | 预览那一块（防抖 + 显示 + 建议预算 ✓） | 中 ✓ |
| 5 | 文档（`docs/user-guide.md` 的 §3.2 改成"页面上建" ✓） | 小 ✓ |

第 3 步做完，第 4 步没做之前，表单也能用 ✓（只是没有预览 ✓）→ **可以先合 1-3 ✓**，
预览作为第二步 ✓（这样第一次能用得更快 ✓）。

### 要你拍板的三点

1. **预算怎么给默认值？**
   - (a) 按预览算的建议值（**我建议这个** ✓：跑 78 次约 $2.3 → 建议 $3 ✓，
     留一点余量给价格估算的偏差 ✓ ✓）
   - (b) 固定 $2 ✓（简单 ✓，但网格一变就不合适 ✓）
   - (c) 空着让人自己填 ✓（最保险 ✓，但第一次用的人会卡住 ✓）
2. **要不要"建完直接开跑"？** 我建议**两个按钮** ✓（Create / Create and start ✓）。
3. **要不要暴露 variant？** 我建议**不暴露** ✓（A 股自动选 ✓，
   和 New run 保持一致 ✓；要做变体对比实验的人走接口 ✓）。

---

## 9. 一句话

**后端加一个"算账"的预览接口，前端加一个照着 New run 抄的对话框** ✓——
回测的算法一行不动 ✓，只是把"只有接口能用"变成"页面上能建" ✓。
