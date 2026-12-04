# Running A-shares through Glassbench (Tushare)

How to put an A-share through the desk with Tushare as its data vendor, what the
numbers in such a run actually mean, and what the path does not cover.

Every measured claim here comes from [`tushare-field-map.md`](tushare-field-map.md),
which was written from probes against the live API on 2026-12-01; the raw probe
output is in [`tushare-probe/`](tushare-probe/). **Where this page and the field map
disagree, the field map is right.**

The code: `backend/deskapp/tushare_vendor.py` (the registration),
`tushare_client.py` (the API client), `tushare_market.py` / `tushare_statements.py` /
`tushare_news.py` (the vendors), `backend/deskapp/variants.py` (the variant),
`backend/deskapp/api.py` (how a run is routed), `backend/deskapp/settings.py` (the
run's engine config).

---

## 1. What the A-share path is

A run on an A-share ticker is served by a **Tushare vendor** instead of the engine's
US ones. The run carries the variant `tushare_cn` (shown as **"Tushare A 股"** in the
UI), and that variant names the vendor key `tushare` for nine of the engine's tool
methods:

| Engine tool | On the A-share path | Tushare interface |
|---|---|---|
| `get_stock_data` | daily bars, adjusted on the as-of basis | `daily`, `adj_factor` |
| `get_indicators` | the engine's thirteen indicators, on those bars | `daily`, `adj_factor` |
| `get_fundamentals` | market snapshot of the last trading day + the latest report | `daily_basic`, `fina_indicator` |
| `get_balance_sheet` / `get_cashflow` / `get_income_statement` | the statements, as announced | `balancesheet`, `cashflow`, `income` |
| `get_news` | the broker research reports about the ticker | `report_rc` |
| `get_global_news` | the market headlines of the last few days | `major_news` |
| `get_macro_indicators` | **China's** macro series (§4.7) | `cn_cpi`, `cn_gdp`, `cn_ppi`, `cn_m`, `shibor` |

Two tools are **not** routed to Tushare and keep their default vendor, because
Tushare has no equivalent for them:

| Engine tool | Stays on | What that means for an A-share run |
|---|---|---|
| `get_prediction_markets` | Polymarket | market-implied odds for US-centric topics. |
| `get_insider_transactions` | Yahoo | Yahoo has no A-share insider filings; the answer says so. |

The US path is untouched. A ticker that is not `.SH` / `.SZ` / `.SS` runs the stock
framework (Yahoo, SEC EDGAR) exactly as before; the Tushare variant is only ever chosen
for an A-share ticker.

### 1.1 The verification snapshot

The market analyst is an LLM that can confabulate exact numbers, so the engine hands it
a deterministic snapshot — the latest OHLCV row on or before the analysis date, the
common indicators, the recent closes — and tells it to treat that as the source of truth
for any exact claim. The engine builds that snapshot itself, and the desk substitutes
the data behind it:

- On the A-share path the snapshot is built from **the same adjusted bars as the price
  table** (see §5): the factor in force on the as-of date, no row after it. The analyst
  cannot read a price in the snapshot that contradicts the price table.
- The **engine renders** the snapshot, so the analyst sees one shape on both paths: the
  same indicator set, the same tables, the same wording.
- The substitution is **per run**, decided from the run's config. The desk runs two runs
  at a time and compares them, so a global switch would leak one run's data into the
  other. A run on any other path gets the engine's own snapshot, unchanged.
- The helper the desk substitutes is a private name in the engine's clone. If a future
  engine drops it, the desk keeps the engine's behaviour and says so in the log
  (`deskapp.tushare_snapshot`), rather than breaking every run.

### 1.2 The local store

Everything the desk fetches is kept, per ticker, under the engine's state directory
(`state/tushare_store/`), so a second run of the same window fetches only what the
store is missing:

```
state/tushare_store/
  600519.SH_贵州茅台/
    daily.csv                  raw daily bars
    daily.index.json           the ranges this desk holds in full, and their types
    adj_factor.csv
    income.csv                 one row per (report period, announcement date)
  _market/                     data that belongs to no ticker
    major_news.csv             the market headlines
    cn_cpi.csv                 the Chinese macro series
```

The **CSV is meant to be read**: the header is the field names, the rows are in date
order, and a person can open it. Beside it, a small index says which ranges the
dataset holds **in full**, how many rows it holds, and the type of every field — so a
number comes back out of the store as a number rather than as text.

The directory is named after the ticker and, where the vendor could tell the desk, the
company's Chinese name (`600519.SH_贵州茅台`); a ticker whose name could not be
fetched gets the directory `600519.SH` alone, and the data is stored just the same.

**Only raw data is stored.** The bars are the raw bars and the adjustment factors are
the raw factors; the adjusted price is worked out per run, on the factor in force on
the as-of date (§5). Storing an adjusted price would put today's factor into
yesterday's price and rewrite the history under the analyst.

**A range is confirmed by a whole answer, not by the span of the rows.** A trading
window holds no bar for the weekend in it, so a store that read the span of the rows as
its coverage would believe the history is short on every run and fetch the whole window
again — and nothing would ever be saved. The index therefore records the range the
desk *asked for and got whole*.

**An answer that is not whole confirms nothing.** That covers four cases, and in each
of them the range is asked for again rather than being quietly claimed:

- an answer that came back at the interface's row cap may have dropped rows;
- an answer the store had to leave a row out of (a row it cannot place) is not whole;
- an answer with no rows at all is not an answer about the data — the window may fill
  up later (today's bar is not published yet, a suspension ends);
- **the one exception** is the headline feed: it keeps only its newest rows, so the
  rows it dropped are the old end of the window and can never be fetched again.
  Re-asking for them would spend the account's tightest quota for nothing, so that
  feed's short answer keeps its range.

**The newest days are fetched again every time.** A dataset that refreshes its tail
(the prices, the adjustment factors, `daily_basic`, the research reports, the Chinese
macro series) re-fetches the last five days of the window on every run, so that a
report published during the day reaches the store and is in the answer of the run that
follows it. The statements are fetched whole every time instead, because a statement
may have been restated.

**What it saves is calls.** The same window a second time asks only for the part the
store does not hold — for a tail dataset that is the last few days, and for the
headline feed it is nothing at all — instead of the whole window, so a wider window
does not cost more calls than a narrow one; and the statements went from one call per
report period (up to two dozen) to **one** announcement-date window. The exact saving
in calls and seconds has **not been measured** — it needs a live run against the
account, because the calls themselves cost about 1.5 s each and the quota is the
binding constraint. What is verifiable without a run is the shape of the saving: the
second request for a window is for the gap, not for the window.

---

## 2. Setup: the token

1. **Get a token.** Register at <https://tushare.pro> and copy the token from your
   account's token page. The token is a single string, e.g. `a1b2c3...`.
2. **Put it in `.env`** at the repository root:

   ```
   TUSHARE_TOKEN=a1b2c3...
   ```

   Only the allowlisted keys are read from that file, and `TUSHARE_TOKEN` is one of
   them (`backend/deskapp/settings.py`, `KEY_ALLOWLIST`; `backend/deskapp/keys.py`).
3. **Restart Glassbench.** The keys are read once, at startup:

   ```
   ! systemctl restart glassbench.service
   ```

4. **Check it loaded.** The Settings page lists every key with `loaded · N chars` or
   `not set`; `TUSHARE_TOKEN` is in that table. The value never reaches the browser
   and never reaches a log: the client scrubs the token out of every message it
   raises, including the ones the server echoes back.

**The account needs access to the interfaces this path calls**: `daily`, `adj_factor`,
`daily_basic`, `income`, `balancesheet`, `cashflow`, `fina_indicator`, `report_rc`,
`major_news`, and — for the macro tool — `cn_cpi`, `cn_gdp`, `cn_ppi`, `cn_m` and
`shibor`. `stock_basic` is called once per ticker, to put the Chinese name in the
directory the data is stored in (§1.2). If one is missing, the API answers `40203` and
the **call** fails loudly — the vendor raises the engine's "unavailable" error rather
than returning an empty answer — while the **run** carries on and reports that data
as unavailable (see §7). The same code also answers when the account has spent an
interface's call quota, which is a different problem with a different fix (§6.1). The
points/permission table is <https://tushare.pro/document/1?doc_id=290>; the
per-interface quota is <https://tushare.pro/document/1?doc_id=108>.

---

## 3. Starting a run

In **New run**:

- **Tickers**: `600519.SH` (Shanghai) or `000001.SZ` (Shenzhen).
- **Analysis date**: the trade date of the run. It becomes the as-of date for every
  vendor call — the prices, the announcement filter and the adjustment basis all
  hang off it.
- **Provider / models**: anything. The provider decides which model reads the data;
  it does not change where the data comes from. (MiniMax (CN) with `MiniMax-M4` for the
  deep model and `MiniMax-M3.1-Flash` for the quick one is the natural pairing for a
  China-hosted run; that endpoint bills in renminbi.)
- **Analysts**: any subset. All of them run on the Tushare path.

**There is no variant picker in the dialog.** The ticker decides: a ticker ending in
`.SH`, `.SZ` or `.SS` is routed to `tushare_cn`, and anything else to the stock framework
(`backend/deskapp/api.py`, `_run_variant`).

So the suffix is not decoration — it is the switch:

| Typed in New run | Path taken |
|---|---|
| `600519.SH` | A-share path (Tushare) |
| `000001.SZ` | A-share path (Tushare) |
| `600519.SS` | A-share path (Tushare) — Yahoo's spelling of the same Shanghai listing; the code reaches Tushare as `600519.SH` |
| `600519` (bare code) | **stock framework** — a bare code is not exchange-qualified, and Tushare cannot infer the exchange from it either |
| `NVDA` | stock framework (Yahoo / SEC EDGAR) |

**Why `.SS` goes to Tushare too.** `.SS` is Yahoo's spelling of a Shanghai listing (the
engine's own `symbols.py` rewrites `.SH` into `.SS` for Yahoo), and the desk's own
answers quote it back — the insider-transaction block says
`No insider transactions reported for symbol '600519.SS'`. The two spellings name **one
instrument**, and the two paths do not price it the same way: the A-share path prices on
the as-of adjustment basis and the Yahoo path prices today. Serving one spelling from
Tushare and the other from Yahoo would put two different vintages of one company in front
of the analyst without saying so.

The review of this branch offered two ways out — refuse a `.SS` ticker, or warn about it.
Neither was chosen, because both leave the instrument split:

- **Refusing** takes away a ticker that works today and teaches the user a spelling rule
  before it teaches them anything about the data.
- **Warning** still serves the other vendor, so the warning is the only thing standing
  between the analyst and a differently-priced answer.

So the desk does the third thing: the `.SS` spelling is rewritten into Tushare's `.SH`
and takes the A-share path, exactly like `.SH` does. The answers name both spellings
(`600519.SH (from 600519.SS)`), so the reader can see which ticker they asked about and
which code answered. The cost is that a Shanghai listing can no longer be run through
the Yahoo path from the desk — which is the branch's point: an A-share is analysed
through the vendor that serves A-shares.

**How to confirm a run took the A-share path.** The run's record carries the variant:
the Database page shows it as *Tushare A 股*, and `/api/runs/<id>/events` carries
`"variant": "tushare_cn"` in the `run.queued` event. In the run's own reports the
Tushare tables are unmistakable — the price table's header
(`# Prices in CNY, adjusted with the factor in force on <date>`), the fundamentals
header (`# Company Fundamentals for 600519.SH`) and the news header
(`## 600519.SH News, from ... to ...`).

### 3.1 Backtests take the same path

A backtest applies the same rule as a New run: a backtest on an A-share ticker with no
variant of its own takes the Tushare path (`backend/deskapp/api.py`,
`_backtest_variant`). Before this was fixed, the same ticker behaved differently in the
two entry points — a New run on `600519.SH` went to Tushare, while a backtest on
`600519.SH` went to Yahoo and came back with nothing.

A backtest runs **every ticker through one variant**, so the rule can only be applied
when every ticker is an A-share. A backtest that mixes an A-share with another market is
**refused** with a message asking for the two to be split, rather than half-served: one
vendor cannot serve both, and the stock framework's answer for an A-share is a different
vintage of the same company. A variant named in the backtest's variant picker always
wins, as it does on the New-run path.

---

## 4. What the numbers mean

This is the part to read before you quote a figure out of an A-share run.

### 4.1 The statements hold the version that had been announced by the as-of date

A report is announced once and may be **announced again**: a company restates a
figure and the vendor publishes a second version under a new announcement date. The
two versions are different numbers, and only one of them was knowable on any given
day.

The desk keeps **both**. The local store holds one row per *(report period,
announcement date)*, so a restatement adds a row rather than replacing one, and a run
asks for **the version that had been announced by its date** — of the versions the
store holds, the one with the largest announcement date that is not after the as-of
date.

What that buys: a run dated 2025-11-01 reads the figures as they were published on
2025-10-30, not the ones a restatement on 2025-11-26 put in their place. Reading the
later version would be reading the future.

**What it costs, stated plainly.** The store can only serve the version it holds. If a
report period was restated **before this machine ever fetched it**, the store holds
only the corrected version, whose announcement date is after the as-of date — so that
period has **no row** in an earlier run's table. The desk does not fall back to the
corrected version: that number was not knowable on the run's date, and serving it
would be exactly the mistake this rule exists to prevent. A report period can
therefore be missing from a historical run's table and present in a later one's.

The desk does not ask the vendor for the pre-correction version: the probe measured
that interface, and it is empty for six of the seven tickers, and where it answered,
the numbers were identical to the corrected ones. The versions coexist because the
store accumulates them over time, not because the vendor serves the history.

### 4.2 The announcement date is the vintage of the figure

Every statement row the desk prints carries its announcement date (`ann_date`), and
the fundamentals block prints `(announced YYYY-MM-DD)` beside every reported figure.
That date is the day **the version in that row was published** — it is the vintage of
the figure, not only of the announcement. The numbers in a row are the numbers that
were published on that day; a later restatement is a different row with a later date.

On every row the probe saw, the two announcement dates coincided (`ann_date ==
f_ann_date`); which of the two is earlier was never established. The desk prints
`ann_date` and does not request `f_ann_date` at all — visible in the field list the
vendor sends — so the date in a run is the one the vendor asked Tushare for.

A report announced **after** the as-of date is invisible: rows are filtered on
`ann_date <= as-of`, so a quarter that was not yet filed cannot leak into a past
run. The filter is on the date, not on the content — and for the reported
fundamentals (`fina_indicator`), whose interface bounds its window by the *report
period* rather than the announcement date, that filter is the only thing standing
between a past run and a figure that was published later.

### 4.3 A Tushare quarter is year-to-date, not a quarter

The income statement and the cash-flow statement are **cumulative from the start of
the year**: the 2025-09-30 row covers nine months, not the third quarter alone. A
single-quarter figure has to be subtracted from the previous cumulative period. The
balance sheet is the exception — its figures are the balances as of the period end, a
position rather than a flow, and nothing is subtracted from them.

The tables say so on every row: the two flow statements print the span their figures
cover (`2024-03-31 (3 months)`, `2024-06-30 (6 months)`) and the balance sheet prints
`(as of period end)`, so a quarter is never silently read as a US quarter and a balance
is never read as a flow.

### 4.4 The two markets are now on the same vintage

The US path serves statements **as they were filed with the SEC** (the engine's
`sec_edgar` vendor). The A-share path serves the version that had been **announced**
by the run's date (§4.1), which is the same thing on the other side of the Pacific:
what a reader could have known on that day.

**A run that compares the two markets is therefore comparing them on the same
vintage** — each market's own disclosure practice decides what that vintage looks
like. What still differs is the disclosure itself: A-share interim figures are
year-to-date cumulative (§4.3) where a US 10-Q covers three months, and the two
markets publish on different calendars.

### 4.5 The units behind the numbers

Tushare does not use the units the tables are read in. The rendered tables carry
their own labels; this is what sits behind them, and what a raw API answer holds.

| Where | Tushare's unit | What the run shows |
|---|---|---|
| statement amounts (`income`, `balancesheet`, `cashflow`) | 元 (yuan) | **CNY in millions** — the header says so, and a revenue of 130,903,889,634.88 元 is printed as `130904` |
| market capitalisation (`total_mv`, `circ_mv`) | 万元 (ten thousand yuan) | **CNY** — `180909216.61` 万元 is printed as `1809092166100 CNY` |
| share count (`total_share`) | 万股 (ten thousand shares) | **shares** — `125227.0215` 万股 is printed as `1252270215 shares` |
| research-report forecasts (`op_rt`, `op_pr`, `tp`, `np`) | 万元 | **CNY in millions** — `19682800.0` 万元 is printed as `revenue: 196828 CNY mn` |
| per-share figures (`eps`, `bps`, `ocfps`, the target prices) | 元 per share | yuan per share — e.g. `eps: 76.96 CNY/share`, and a target price as a range in yuan (`1600.00-1800.00 CNY`) |
| daily volume (`daily.vol`) | 手 (a lot is 100 shares) | **shares** (§5) |
| daily turnover (`daily.amount`) | 千元 (thousand yuan) | **not in the run**: the engine's price table has no turnover column, so the desk does not ask for the field |

Two of Tushare's field names are easy to misread, because the amount and the ratio
differ by one word:

- **`gross_margin` is an amount in 元, not a margin.** For the 2025-09-30 report it
  was 117,269,735,582.09 — a gross profit of 117 billion yuan. The **percentage** is
  the separate field `grossprofit_margin` (91.29 %), and that is the one the
  fundamentals block prints as `Gross Margin`. The amount-named field is never
  printed.
- `profit_dedt` and `extra_item` are amounts in 元 as well, despite looking like
  ratios. They are not printed either.

### 4.6 The columns are the desk's, not the vendor's

Tushare's **default column set is not stable**. The same `report_rc` query returned
**14** columns in one probe run, at least **16** in the next and **21** in the last —
all on 2026-12-01, and the capped and the uncapped answers carried the same 21
columns, so what changed was the interface rather than the query.

Every vendor here therefore names the columns it wants, and the client turns a
response that is missing one of them into an error rather than a row with a hole in
it. A run's tables therefore have the same columns every time, even though the
vendor's own answers do not.

### 4.7 The macro series are China's, and they arrive late

The macro tool asks for series by their American names (`cpi`, `unemployment`,
`10y_treasury`, `core_pce`, ...). On the A-share path those names are answered from
**China's own** series, or refused with a reason:

| The engine asks for | On the A-share path |
|---|---|
| `cpi` | `cn_cpi`, the national consumer price index (`nt_yoy`, year over year) |
| `ppi` | `cn_ppi`, the producer price index (`ppi_yoy`) |
| `gdp` | `cn_gdp`, at current prices (`gdp_yoy`) |
| `m2`, `money_supply` | `cn_m`'s M2 (`m2_yoy`) — there is no `cn_m2` interface; M2 is a field of `cn_m` |
| `fed_funds_rate`, `federal_funds_rate`, `fed_funds` | `shibor`, the interbank rate, overnight (`on`) |

Every other name the engine uses is answered with **"this indicator has no Chinese
equivalent"** — and with *which kind* of "no", because they are different problems:

- **a measure only the United States publishes** (`pce`, `core_pce`, `vix`,
  `dollar_index`, `consumer_sentiment`, the US labour statistics — `nonfarm_payrolls`,
  `payrolls`, `initial_claims`);
- **an indicator Tushare has no interface for** (`unemployment`, `unemployment_rate`,
  `industrial_production`, `retail_sales`, `housing_starts`,
  `inflation_expectations`);
- **an interface this account has no permission for** (`2y_treasury`, `10y_treasury`,
  `30y_treasury`, `yield_curve`, `10y_2y_spread` — the Chinese government bond yield
  curve, `yc_cb`, is a separately licensed interface);
- **a series that exists but measures something else** (`core_cpi`: `cn_cpi` breaks the
  index down by area, not into core and headline; `real_gdp`: `cn_gdp` is at current
  prices and there is no constant-price series here);
- and a measure of **another economy** (the euro-area aliases).

An American value is never passed off as a Chinese one.

**The figures arrive late, and the desk says by how much.** None of Tushare's macro
interfaces carries a publication date: the fields are the period and the number, and
nothing says when the number became public. FRED pins the vintage of every
observation; there is no such thing here, so the desk applies a release lag of its
own — **monthly figures 15 days after the period ends, quarterly figures 20 days
after, daily figures the next day** — and states it in the answer. The rule is an
approximation of the official calendar (the month's CPI is published somewhere between
the 9th and the 15th of the next month), and it is deliberately late: a few days late
is a missing data point, a few days early is information from the future. A period
that had not been published by the as-of date is **not in the answer**, and every
period in the table carries the day it was published.

### 4.8 The shared memory settles against the CSI 300

The engine settles a past decision once its holding window has traded: it takes
the instrument's closes and the benchmark's closes, and writes a reflection
into the memory log. The shared memory is on by default, so that reflection is
read by every later run.

**An A-share decision is now scored against the CSI 300 total-return index**
(`300收益`, `H00300.CSI`), on **Tushare's** prices: the stock's closes are the
store's raw bar times the raw adjustment factor (the total-return series
Yahoo's `auto_adjust` serves), and the benchmark's are the index's points — an
index has no adjustment factor of its own, and a total-return index's points
already include the dividends, so there is nothing to adjust.

The benchmark is the **total-return** version of the index, and that is what
keeps the two legs comparable: the stock's leg is a total-return series, so a
**price** index as the benchmark would make the excess return look better than
it is — by about the index's dividend yield (about 2% a year for the CSI 300;
roughly 0.04% over a five-day window). Both legs are total returns now, so an
A-share excess return means what a US one means.

Before this it was scored against **SPY**: the engine picks the benchmark by
the exchange suffix, and its map has no `.SH`, `.SZ` or `.SS`. The reflection
therefore compared an A-share decision with the US market, in dollars, and it
went into the shared log where every later A-share run reads it.

**This is not a look-ahead.** Every number a settlement used carries the
`resolution_date` of the last bar it read, the engine filters on
`resolved <= as_of`, and the returns are ratios, so the adjustment factors
cancel. It is a question of the data being right, not of the future leaking in.

A US decision is unchanged: still SPY, still Yahoo.

The path follows the **symbol**, not the run's variant: the shared log holds
the decisions of both markets, and a run settles the pending entries of every
ticker in it.

The macro series live in the store's market directory (§1.2) — they belong to no
ticker — and their period is stored as the **end** of the period, because the release
lag is counted from there.

**What the release lag does not do.** It says when a period *becomes visible*; it does
not say which *value* is visible. A macro series carries no version marker, so a
figure the vendor revises replaces the stored one, and a run dated before the
revision reads the revised number. The desk cannot tell: the vendor does not say.
The same is true of the daily bars and the adjustment factors — they are keyed by
their date, with no version marker either. The statements are the exception, and
only because they carry an announcement date (§4.1): there the versions coexist,
and the as-of date picks the one that had been announced.

---

## 5. Prices: the adjustment basis

Prices are **forward-adjusted to the adjustment factor in force on the as-of date**
(前复权, with the as-of day's factor as the base): every bar is scaled by
`factor(day) / factor(as-of)`, where the factor in force on a day is the last one
published on or before it.

Consequences:

- The price **on the as-of day is the price that was traded**. The earlier series is
  put on that same basis, so the series does not show the drop at an ex-dividend date.
- A factor published **after** the as-of date is never used. A dividend paid after
  the run date does not rewrite the history the analyst sees.
- The table names the basis it used: `# Prices in CNY, adjusted with the factor in
  force on <as-of date>`.
- The **indicator values are computed on those same adjusted prices**, and the
  indicator answer says so — otherwise an analyst comparing an indicator with the
  price table cannot tell the two are on one basis.
- Volume is converted: Tushare's `vol` is in lots (手, 100 shares) where the Yahoo
  path's `Volume` is in shares. The table says which.
- A frame whose last bar is more than **20 calendar days** before the as-of date is
  **refused as stale** rather than served — a suspended stock would otherwise be
  analysed as if it were trading. (Twenty days, not the engine's ten, because a
  Chinese New Year closure leaves eleven calendar days between two trading days.)
- The **verification snapshot** the market analyst reads (§1.1) is built from those
  same adjusted bars, on the same as-of cutoff.

---

## 6. What Tushare does not serve

These are gaps in the data, not in the desk. Each of them changes what an A-share
run can say.

| Missing | Why | What the run shows instead |
|---|---|---|
| **Exchange announcements** (交易所公告) | the A-share announcement interface (`anns_d`) is behind a separately paid permission; it returned `40203` on the probe account | the news feed carries **no announcements** — the ticker feed has the broker research reports, the global feed the market headlines |
| **Research-report text** (研报正文/摘要) | the `research_report` library, which carries the abstract and the PDF link, is behind a separately paid permission (`40203`) | each report appears as its title, broker, rating, forecast figures and target price — **no body, no abstract, no link** |
| **Retail sentiment** (StockTwits, Reddit) | those services list US tickers; a Chinese code has no stream and no cashtag | the sentiment analyst's social blocks come back empty — `<stocktwits unavailable: HTTPError>` or `<no Reddit posts found mentioning 600519.SH across ...>`; its news block is Tushare's broker research reports, the ticker feed |
| **Insider transactions** | not a Tushare interface | the tool stays on Yahoo: `No insider transactions reported for symbol '600519.SS'` |
| **China macro data** | the five Chinese series Tushare carries are served (§4.7), but most of what the engine asks for has **no Chinese counterpart** — the US labour statistics, the core-PCE price index, the government bond yield curve | the macro answer says which kind of "no" it is, per indicator (§4.7); an American value is never used in its place |
| **Hong Kong stocks** | Tushare spells its Hong Kong codes with five digits, zero-padded (`00700.HK`), where the Yahoo path uses four (`0700.HK`); a wrong code comes back as **no rows**, not as an error | the Hong Kong market is **not available on this path**: only `.SH`, `.SZ` and `.SS` tickers take it (§3), so a `.HK` ticker runs the Yahoo path, and it needs Yahoo's four-digit spelling |

### 6.1 The row caps, the call quotas and the local store

**The headline feed is market-wide.** `major_news` carries no ticker, so its headlines
are about the market and not about an instrument: they are served by the **global**
feed, never by the ticker feed, whose entries are the broker research reports about
the instrument. The global answer says "market-wide headline" on every line.

**Row caps.** A response that comes back at the interface's cap is not the whole
window, so the client splits the date window in half and asks again for each half,
then merges the halves: the answer no longer depends on which end of the window the
server kept. The split is **bounded to one level** — every level doubles the calls, and
the tightest interface allows forty calls a day — so a window costs at most three
calls. The caps are:

| Interface | Rows per call | Where the number comes from |
|---|---|---|
| `major_news` | 800 | **measured** — a 2-day, a 6-day, a 9-day, a 40-day and an 11-month window all came back at exactly 800 |
| `report_rc` | 3000 | the documentation's 单次最大3000条; **5000** was measured on this account, so the desk splits at the smaller number |
| `daily`, `adj_factor`, `daily_basic` | 6000 | the documentation (the field map's §1.5 table); the desk's own windows are far narrower, so this cap is a safety net |
| `income`, `balancesheet`, `cashflow` | 100 | the documentation; the statements are asked for one announcement window at a time, which brings back about two dozen rows, so they never come near it |
| `anns_d` | 2000 | the documentation; the desk cannot read this interface at all (no permission) |

The headline feed keeps the **newest** rows, so widening the window does not recover
older headlines. The research-report feed is always asked with a date window, because
a query without one comes back at the interface's cap.

**A window that cannot be split is answered, not refused.** One busy day can exceed
the feed's cap on its own — the probe measured a two-day window at exactly 800 rows,
all of them inside a single 13-hour stretch on 2025-11-27 — so there is no smaller
window left to ask for. The desk serves the rows the feed kept (the newest ones) and
**says in the answer that some headlines in the window may be missing**:

> The feed came back at its cap of 800 rows for this window, so some headlines in the
> window may be missing; the feed does not say how many it dropped. The feed keeps the
> newest rows.

The count of the missing rows is not knowable — the feed does not report it — and the
answer says so rather than guessing. The answer also says how many of the rows it
holds were not shown, because of the article limit (`N more news entries were not
shown (the limit is 10)`).

**Call quotas — the headline feed is the fragile one.** On this account `major_news`
allows **40 calls a day, 30 an hour and 20 a minute**. In the live run the global news
was called seven times and **every one of those calls failed, the first one included**
— the server answered with `频率超限(40次/天)`, `频率超限(20次/分钟)` and
`频率超限(30次/小时)` — so that run's global news came back unavailable throughout.

**Buying more quota does not fix it, and the reason is in the probe output.** The split
was the wall: every level of it doubled the calls, so a seven-day window cost up to
1+2+4+8 = 15 calls and a fourteen-day window up to 31. One run used six distinct
windows, so a single run could need 90–190 calls against a cap of forty a day. And
because one busy day exceeds the cap by itself, no amount of quota would let the desk
fetch the window whole — the split would bottom out at a one-day window and there would
be nothing left to split.

So the desk now spends at most three calls on a window, and answers the windows it
cannot fetch whole with the rows the feed kept and a note that says what may be
missing. What is left of the quota problem:

- the **research-report feed is the reliable one** — it is the ticker feed, and its
  quota is not the tight one;
- the **headline feed goes unavailable** once its quota is spent, and the run then
  reports the global news as unavailable rather than inventing it;
- the ways out are **buying more quota** for the account, and **using the reports**.

**The pacing.** The client spaces its calls: at least 0.12 s apart for the ordinary
interfaces (Tushare's documented 500 calls a minute) and at least 3 s apart for the
headline feed (its own 20 calls a minute). Each vendor module holds **one** client, so
the spacing survives from one call to the next — a client built per call would pace
nothing.

**The local store.** The desk keeps what it has fetched, per ticker, under the
engine's state directory (`state/tushare_store/<code>_<name>/`), one file per dataset
plus a small index beside it — §1.2 has the layout and the rules. What it holds is
the **raw** answer: the raw daily bars and the raw adjustment factors, never an
adjusted price (§5). The store is also what makes the as-of rule in §4.1 possible —
it is where the two versions of a restated report live side by side.

What the store saves is **calls**: a window it already holds is not fetched again,
only the part it does not hold. Two things are always fetched again — the newest days
of a window, so that a restatement of them reaches the store, and the whole of a
statement window, because a statement may have been restated. The headline feed is
the exception: it keeps no tail, so the same window is read from the store without a
call, and a short answer keeps the range it was asked for — the feed keeps only its
newest rows, so the headlines it dropped can never be fetched again.

---

## 7. When a call has no data

The engine has three distinct "nothing here" answers, and they mean different things.

**No data** — the vendor answered, and there is nothing for that ticker or window. The
agent is given the engine's sentinel and is told to report the data as unavailable
rather than estimate it:

```
NO_DATA_AVAILABLE: No usable market data for '600519.SH' from any configured vendor (...).
```

On the A-share path this is what a ticker Tushare does not know, a report period with
no announcement by the as-of date, a news window with no research report, and a price
frame that is stale all look like.

The ticker feed's empty answer names what was actually checked — *no broker research
report* — because that feed (`report_rc`) carries broker research reports and nothing
else. The absence of a research report is not the absence of news: the announcements
and the headlines this account cannot read are a different matter, and the analyst is
told the data is unavailable rather than that the company had no news.

**Unavailable** — the vendor could not be served: the account was throttled, the
network failed, the account has no permission for the interface, or the interface's
call quota was spent:

```
DATA_UNAVAILABLE: no configured vendor could serve get_income_statement right now (...).
```

A missing permission shows up here, not as an empty table. The run continues and the
agent is told the data is unavailable; it does not silently fall back to another
provider. The message carries the server's own reason, and the reasons are different
problems with different fixes: a spent quota says the quota was exceeded and names it
(`the quota it named is 40 calls/day`), a missing permission says that the account has
no access to the interface, and a refusal the desk cannot classify says only that the
server refused the call — it never guesses at a reason it cannot support.

**Not configured** — the token is missing from the environment, or the API rejected
it. This is a setup problem, not a data problem: the router re-raises it and the run
**fails** rather than reporting "no data". If an A-share run dies with a
not-configured error, check §2 first.

---

## 8. Reviewing an A-share run later

**The caveats that apply to every A-share run:**

1. The statement figures are the versions that had been **announced by the run's date**
   (§4.1) — so they are what was knowable then, with one honest exception: a report
   period that was restated before this machine first fetched it has **no row** in an
   earlier run's table, because the desk will not serve a corrected version to a date
   that predates the correction.
2. The announcement date on each figure is the **vintage of the figure** (§4.2).
3. The income and cash-flow figures are **year-to-date cumulative**; the balance
   sheet's are balances at the period end (§4.3).
4. The prices are on the **as-of adjustment basis**, and a factor published after the
   as-of date was not used (§5). The indicator values are computed on those same
   adjusted prices, and the indicator header says so (§5).
5. The news feed has **no announcements and no report bodies**; the ticker feed carries
   the broker research reports and the global feed the market-wide headlines (§6).
6. The social sentiment and insider-transaction inputs are **empty** (§6).
7. It is **comparable with a US run** on the same vintage, but not on the same
   disclosure: A-share interim figures are year-to-date cumulative where a US 10-Q
   covers three months (§4.3, §4.4).
8. The macro figures are **China's** (§4.7) and they are **late**: a month is
   published about 15 days after it ends, a quarter about 20 days after, a day the
   next day, so the newest macro figure in the answer is not the newest one in the
   world — and a period that had not been published by the run's date is not in the
   answer at all.
9. The global headlines may be **a day old**: the store keeps the window it already
   has, so a window that ends today keeps serving the morning's headlines (§6.1).
10. The global headlines may be **a short answer**: when the feed comes back at its
    800-row cap the answer says that some headlines in the window may be missing,
    because the feed does not say how many it dropped — and, for this feed, that it
    keeps the newest rows (§6.1).
11. Every figure is on Tushare's own scale — the units and the conversions are in
    §4.5, and the tables carry their own labels. A field the answer does not carry is
    printed as `n/a`, never as a zero and never left out.

**Cost and time.** One sequential Tushare call took a median of **1.5 s**
(10 calls, 1.2–4.7 s) and the client sustains roughly **30–50 calls/minute**; an
A-share run makes several calls per instrument (bars, factors, three statements, a
snapshot, an indicator row, the reports), so the data part of a run is measured in
minutes, not seconds. The account's concurrency ceiling is untested — no two calls
were ever in flight during the probe.

**One deviation from the plan, on the frontend.** The plan said the frontend would not
be touched. `frontend/src/components/RunFilters.tsx` was changed by one line: the
variant's **label** (`Tushare A 股`) was added to `VARIANT_LABELS`, so the Database page
shows the name instead of the raw variant id (`tushare_cn`). Nothing else in the
frontend changed.

---

## 9. Where the evidence is

- [`tushare-field-map.md`](tushare-field-map.md) — the contract: the real field
  names, the units, the date-parameter semantics per interface, the row caps, the
  error codes, the measured latency, and what the probe could **not** settle.
- [`tushare-probe/`](tushare-probe/) — the raw probe output behind it.
- `backend/tools/tushare_probe.py` — the probe script. It is read-only, it takes the
  token from the environment and never prints it.
- `backend/tools/tushare_probe_macro.py` — what the Chinese macro interfaces
  answer, and which of them this account cannot read (`docs/tushare-probe/probe8-output.txt`).
- `backend/tools/tushare_probe_store.py` — the local store against the real API: what
  it holds, what comes back out of it, and what a second call for the same window asks
  the vendor for.
- `backend/tools/tushare_probe_statements.py` — what a statement window by
  announcement date answers, and whether a report period ever carries two announcement
  dates.
