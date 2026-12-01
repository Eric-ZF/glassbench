# Tushare field map

The contract for the Tushare vendor: what the API actually returns — real field
names, units, date-parameter semantics, error codes — measured against the live
endpoint rather than recalled.

**This file wins.** Task 4/5/6 must use the field names below. Where the plan
body and this file disagree, this file is right.

- Probe script: `backend/tools/tushare_probe.py` (read-only; the token comes from
  the `TUSHARE_TOKEN` environment variable and is never printed).
- Probe run: 2026-12-01, ticker `600519.SH` (贵州茅台), account with the full
  interface set.
- Raw output: `.superpowers/sdd/2026-12-01-tushare-a-share/probe1-output.txt`
  and `.../probe2-output.txt` (workspace scratch, not committed).

---

## 1. Read this before writing the vendor

### 1.1 The date parameters mean different things per interface

`start_date` / `end_date` are **not** the same filter everywhere. On the three
statements they bound the **announcement date** (`ann_date`); on `fina_indicator`
they bound the **report period** (`end_date`).

| Interface | `start_date`/`end_date` bound | `period` | Row limit |
|---|---|---|---|
| `income` / `balancesheet` / `cashflow` | **announcement date** (`ann_date`) | works — one report period | 100 (per the plan; not hit) |
| `fina_indicator` | **report period end** (`end_date`) | works — one report period | 100 (per the plan; not hit) |
| `daily` / `adj_factor` | trading date (`trade_date`) | n/a | 6000 (per the plan; not hit) |
| `daily_basic` | n/a — ask for one `trade_date` | n/a | n/a |
| `trade_cal` | calendar date (`cal_date`) | n/a | n/a |

Evidence, all from the probe:

**(a) The same window against every statement endpoint** (`start_date=20250930,
end_date=20250930`, probe1 §1):

| Endpoint | Rows |
|---|---|
| `fina_indicator` | 1 (report period 20250930) |
| `income` | **0** |
| `balancesheet` | **0** |
| `cashflow` | **0** |

The Q3 report was *announced* on 20251030, so an announcement-date window of
20250930–20250930 matches nothing. Had the window been the report period, all
four would have matched.

**(b) The row whose `ann_date` falls outside the requested window.**
`fina_indicator` with `start_date=20250101, end_date=20251231` returned a row
with `end_date=20251231` and **`ann_date=20260417`** (probe2 §C). The
announcement date is four months past the window, so the window can only have
filtered on the report period.

**(c) A report period older than the window start, admitted anyway.**
`balancesheet` with `start_date=20250101, end_date=20251231` returned 4 rows,
one of them `end_date=20241231, ann_date=20250403` — a report period that
*starts* before the window but whose announcement date falls inside it. Same
shape for `income` (4 rows, `end_date=20241231, ann_date=20250403`).

**(d) Announcement-date queries work.** `income ann_date=20251030` and
`income start_date=20251030, end_date=20251030` both returned exactly the one
row for report period 20250930.

**Consequence for the vendor:** never hand an announcement-date window to
`fina_indicator`, and never hand a report-period window to the three
statements. Ask every statement interface with `period=<quarter end>` and filter
`ann_date <= as_of` on the returned rows.

**The comparison syntax is not honoured.** `income` with
`ann_date="<= 20251030"` returned `code=0` and **zero rows** for every as-of
tried — including 20251231, which should have matched the 20251030
announcement. Filter client-side; do not push the comparison into the query.

### 1.2 Point-in-time: one row per period, and it is already corrected

- Each report period came back as **one** row per query — `income` for
  20250630 / 20250930 / 20241231, `balancesheet` for 20250930, both when queried
  by `period=` and through an announcement-date window.
- Every `income` row carried **`update_flag = "1"`**: the value Tushare holds is
  the **corrected** one. The originally published figures are not recoverable —
  there is no version history to query and no "as published" snapshot. (The
  probe sampled `update_flag` on `income` only; `balancesheet` and `cashflow`
  expose the same field but the probe did not print its value.)
- `ann_date` equalled `f_ann_date` in every observed row, so the final
  announcement date and the first one coincide for this ticker.

Measured `income` figures (元):

| Report period (`end_date`) | `ann_date` | `f_ann_date` | `n_income_attr_p` | `total_revenue` |
|---|---|---|---|---|
| 20250930 | 20251030 | 20251030 | 64,626,746,712.18 | 130,903,889,634.88 |
| 20250630 | 20250813 | 20250813 | 45,402,962,298.10 | 91,093,762,553.97 |
| 20250331 | 20250430 | 20250430 | 26,847,474,238.76 | 51,443,450,583.77 |
| 20241231 | 20250403 | 20250403 | 86,228,146,421.62 | 174,144,069,958.25 |

Two things follow:

1. **The amounts are year-to-date cumulative**, not per-quarter: 20250331 <
   20250630 < 20250930. A single-quarter figure must be subtracted from the
   previous cumulative period.
2. **A period announced after the as-of must be filtered out** (`ann_date <=
   as_of`). The values for periods announced before it are already the
   retroactively corrected ones, so a point-in-time study can trust the
   announcement date but not the numbers as they were published. Every figure a
   vendor renders must carry its announcement date.

`fina_indicator` also returned a future period in the window query
(`end_date=20251231`, `ann_date=20260417`) — it must be filtered by `ann_date`
the same way.

### 1.3 Duplicate rows

Tushare returns the same row more than once on some queries. Deduplicate the
whole row before rendering.

| Query | Rows | Observed |
|---|---|---|
| `cashflow` `period=20250930` | 2 | the two rows carry identical `end_date`, `ann_date`, `n_cashflow_act`, `n_cash_flows_fnc_act` |
| `fina_indicator` `start_date=20250101, end_date=20251231` | 5 for 4 periods | the 20250331 row appeared twice with identical values |
| `income` announcement window | 4 for 4 periods | no repeat seen |

### 1.4 Error codes observed

Every non-zero `code` the probe saw, with its message verbatim:

| code | msg | Interfaces that produced it | Meaning |
|---|---|---|---|
| `40101` | 请指定正确的接口名 | `announcement`, `anns`, `announcement_d`, `news_sentiment`, `stock_news` | the interface name does not exist for this account |
| `40203` | 抱歉，您没有接口(news)访问权限，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。 | `news`, `anns_d`, `cctv_news`, `irm_qa_sh` | the interface exists, the account has no access (the message embeds the interface name) |

**An invalid or unsupported parameter value is not an error.** It returns
`code=0` with zero rows:

- `income` with `ann_date="<= 20251030"` → `code=0`, 0 rows (§1.1).
- The three statements with a report-period window → `code=0`, 0 rows (§1.1a).
- `daily` for `NVDA` → `code=0`, 0 rows, `msg=''` (§1.5).

So `code == 0` does not mean "the query was understood". Zero rows must be
treated as *no data* — and a client must never read "zero rows" as "the filter
was applied".

Codes the probe did **not** produce — treat them as unverified:

- `40003` — the probe's own note says it means the frequency limit was hit. The
  30-call burst returned codes `{0}` only, so it was never observed.
- `-2001` / `40002` (invalid token) and `40202` (rate limit) — named by the
  plan for Task 3 to map, but the probe never produced them.

### 1.5 Interface availability

| Interface | Result | Fields | Rows returned |
|---|---|---|---|
| `stock_basic` | OK | 10 | 1 |
| `trade_cal` | OK | 4 | 6 |
| `daily` | OK | 11 | 7 |
| `adj_factor` | OK | 3 | 7 |
| `daily_basic` | OK | 18 | 1 |
| `fina_indicator` | OK | 108 | 1 |
| `income` | OK | 85 | 0 (wrong window) / 1 (by `period=`) |
| `balancesheet` | OK | 152 | 0 (wrong window) / 1 (by `period=`) |
| `cashflow` | OK | 97 | 0 (wrong window) / 2 (by `period=`) |
| `report_rc` | OK | 14 | 5000 |
| `major_news` | OK | 4 | 800 |
| `announcement`, `anns`, `announcement_d`, `news_sentiment`, `stock_news` | `40101` | — | interface does not exist |
| `news`, `anns_d`, `cctv_news`, `irm_qa_sh` | `40203` | — | no permission |

**There is no A-share announcement interface on this account.** The design's
`get_news` must be served by `report_rc` (broker research reports: filterable by
`ts_code`, carrying the rating `op_rt`, target price `op_pr` and forecasts
`tp`/`np`) with `major_news` as the supplement. `major_news` has no `ts_code`,
so it cannot be filtered to one ticker.

`report_rc` returned **exactly 5000 rows for a single ticker** — a suspiciously
round number that looks like the interface's row cap. The probe cannot tell
whether more rows exist behind it; treat 5000 as "possibly truncated".

A US ticker behaves cleanly: `daily` for `NVDA` → `code=0, msg='', 0 rows`;
`stock_basic` for `NVDA` → `code=0, msg=''` (no error, no exception).

### 1.6 Latency and units

**Latency** (single-threaded, sequential calls):

- 10 consecutive `daily` calls: `[4660, 1610, 1463, 1239, 1301, 1215, 2469, 1554, 1299, 1252]` ms → median **1463 ms**, mean 1806 ms.
- 30 consecutive `daily` calls: **55.34 s** → **0.5 calls/second**, all `code=0`.
- Statement calls in the same run: 1244–3377 ms.

A single client therefore sustains roughly 30–50 calls/minute. The design's
assumption of "500–1000 calls/minute" was not observed — cache and serialize
calls rather than firing them in parallel. No rate limit was reached at
0.5 calls/s, so the account's actual ceiling is above that.

**Units** — every numeric field, checked against the sampled rows:

| Field | Unit | Cross-check |
|---|---|---|
| `daily.open/high/low/close/pre_close/change` | 元 | `close - pre_close = change` (1450.5 − 1447.3 = 3.2) |
| `daily.pct_chg` | % | `change / pre_close × 100` = 0.2211 % |
| `daily.vol` | **手** (100 shares) | 23211.21 手 = 2,321,121 shares |
| `daily.amount` | **千元** | 2,321,121 shares × 1450.46 = 3,366,696,622 元 = 3366696.622 千元 |
| `daily_basic.close` | 元 | 1444.65 |
| `daily_basic.turnover_rate`, `turnover_rate_f` | % | |
| `daily_basic.volume_ratio`, `pe`, `pe_ttm`, `pb`, `ps`, `ps_ttm` | ratio | |
| `daily_basic.dv_ratio`, `dv_ttm` | % | 3.80 % |
| `daily_basic.total_share`, `float_share`, `free_share` | **万股** | 125227.0215 万股 = 1,252,270,215 shares |
| `daily_basic.total_mv`, `circ_mv` | **万元** | `total_share (万股) × close (元) = total_mv (万元)` → 180,909,217 万元 = 1.81 万亿元 |
| `adj_factor.adj_factor` | dimensionless ratio | 8.3056 (cumulative since listing) |
| `fina_indicator.roe`, `roe_dt`, `roe_waa`, `roa`, `npta`, `roic`, `grossprofit_margin`, `netprofit_margin`, `debt_to_assets`, `assets_to_eqt`, … | % | `grossprofit_margin` 91.29, `debt_to_assets` 12.81 |
| `fina_indicator.current_ratio`, `quick_ratio`, `cash_ratio`, `ar_turn`, `ca_turn`, `fa_turn`, `assets_turn` | dimensionless ratio | `current_ratio` 6.62 |
| `fina_indicator.eps`, `dt_eps`, `bps`, `ocfps`, `cfps`, `retainedps`, `*_ps` | 元 per share | `eps` 51.53; `total_revenue_ps` 104.53 = `total_revenue` / shares |
| `fina_indicator.gross_margin`, `profit_dedt`, `extra_item` | **元** — amounts, not ratios, despite the names | `gross_margin` 117,269,735,582.09 is a gross-profit **amount**; the percentage is the separate field `grossprofit_margin` (91.29 %) |
| `fina_indicator.turn_days` | days | |
| `fina_indicator.*_yoy` | % growth | |
| `fina_indicator.op_income`, `ebit`, `ebitda`, `fcff`, `fcfe`, `netdebt`, `interestdebt`, `tangible_asset`, `working_capital`, `networking_capital`, `invest_capital`, `retained_earnings`, `fixed_assets` | **not established** — amount-shaped names the probe never sampled | check against a live row before rendering |
| `income` / `balancesheet` / `cashflow` amounts | **元** | `total_revenue` 130,903,889,634.88 = 1309.04 亿元 |
| `income.basic_eps`, `diluted_eps` | 元 per share | |
| `income.report_type`, `comp_type`, `end_type` | strings (`"1"` observed) | |
| `trade_cal.is_open` | int (1 on an open day) | |

**Dates are `YYYYMMDD` strings** everywhere they were observed:
`trade_date`, `cal_date`, `pretrade_date`, `ann_date`, `f_ann_date`,
`end_date`, `list_date`. The date format of `report_date` and `pub_time` was
not sampled.

---

## 2. Endpoint field map

Field names are transcribed verbatim from the probe response — a wrong field
name here becomes a wrong number later.

| api_name | request params (as probed) | field names | sample row | notes |
|---|---|---|---|---|
| `stock_basic` | `ts_code=600519.SH` | ts_code,symbol,name,area,industry,cnspell,market,list_date,act_name,act_ent_type | `{"ts_code": "600519.SH", "symbol": "600519", "name": "贵州茅台", "area": "贵州", "industry": "白酒", "cnspell": "GZMT", "market": "主板", "list_date": "20010827", "act_name": "贵州省人民政府国有资产监督管理委员会", "act_ent_type": "地方国企"}` | `symbol` is the bare 6-digit code; `ts_code` carries the exchange. Chinese strings in `area`/`industry`/`market`/`act_ent_type`. |
| `trade_cal` | `exchange=SSE, start_date=20251120, end_date=20251125` | exchange,cal_date,is_open,pretrade_date | `{"exchange": "SSE", "cal_date": "20251125", "is_open": 1, "pretrade_date": "20251124"}` | One row per **calendar** day (6 rows for a 6-day window), closed days included — read `is_open`. |
| `daily` | `ts_code=600519.SH, start_date=20251120, end_date=20251128` | ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount | `{"ts_code": "600519.SH", "trade_date": "20251128", "open": 1446.5, "high": 1455.5, "low": 1443.0, "close": 1450.5, "pre_close": 1447.3, "change": 3.2, "pct_chg": 0.2211, "vol": 23211.21, "amount": 3366696.622}` | `vol` 手, `amount` 千元, prices 元. Rows come back **newest first** (the first row was the window's last day). |
| `adj_factor` | `ts_code=600519.SH, start_date=20251120, end_date=20251128` | ts_code,trade_date,adj_factor | `{"ts_code": "600519.SH", "trade_date": "20251128", "adj_factor": 8.3056}` | One row per trading day, newest first. Cumulative since listing; ratio is dimensionless. |
| `daily_basic` | `ts_code=600519.SH, trade_date=20251125` | ts_code,trade_date,close,turnover_rate,turnover_rate_f,volume_ratio,pe,pe_ttm,pb,ps,ps_ttm,dv_ratio,dv_ttm,total_share,float_share,free_share,total_mv,circ_mv | `{"ts_code": "600519.SH", "trade_date": "20251125", "close": 1444.65, "turnover_rate": 0.2271, "turnover_rate_f": 0.5224, "volume_ratio": 0.91, "pe": 20.9803, "pe_ttm": 20.0949, "pb": 7.0374, "ps": 10.5857, "ps_ttm": 10.1306, "dv_ratio": 3.8023, "dv_ttm": 3.5748, "total_share": 125227.0215}` | Single day only — no window. The sample is truncated at the first 14 fields by the probe, so `float_share`, `free_share`, `total_mv` and `circ_mv` have **no sampled values**. Shares 万股, market cap 万元. |
| `fina_indicator` | `ts_code=600519.SH, start_date=20250930, end_date=20250930` | ts_code,ann_date,end_date,eps,dt_eps,total_revenue_ps,revenue_ps,capital_rese_ps,surplus_rese_ps,undist_profit_ps,extra_item,profit_dedt,gross_margin,current_ratio,quick_ratio,cash_ratio,ar_turn,ca_turn,fa_turn,assets_turn,op_income,ebit,ebitda,fcff,fcfe,current_exint,noncurrent_exint,interestdebt,netdebt,tangible_asset,working_capital,networking_capital,invest_capital,retained_earnings,diluted2_eps,bps,ocfps,retainedps,cfps,ebit_ps,fcff_ps,fcfe_ps,netprofit_margin,grossprofit_margin,cogs_of_sales,expense_of_sales,profit_to_gr,saleexp_to_gr,adminexp_of_gr,finaexp_of_gr,impai_ttm,gc_of_gr,op_of_gr,ebit_of_gr,roe,roe_waa,roe_dt,roa,npta,roic,roe_yearly,roa2_yearly,debt_to_assets,assets_to_eqt,dp_assets_to_eqt,ca_to_assets,nca_to_assets,tbassets_to_totalassets,int_to_talcap,eqt_to_talcapital,currentdebt_to_debt,longdeb_to_debt,ocf_to_shortdebt,debt_to_eqt,eqt_to_debt,eqt_to_interestdebt,tangibleasset_to_debt,tangasset_to_intdebt,tangibleasset_to_netdebt,ocf_to_debt,turn_days,roa_yearly,roa_dp,fixed_assets,profit_to_op,q_saleexp_to_gr,q_gc_to_gr,q_roe,q_dt_roe,q_npta,q_ocf_to_sales,basic_eps_yoy,dt_eps_yoy,cfps_yoy,op_yoy,ebt_yoy,netprofit_yoy,dt_netprofit_yoy,ocf_yoy,roe_yoy,bps_yoy,assets_yoy,eqt_yoy,tr_yoy,or_yoy,q_sales_yoy,q_op_qoq,equity_yoy | `{"ts_code": "600519.SH", "ann_date": "20251030", "end_date": "20250930", "eps": 51.53, "dt_eps": 51.53, "total_revenue_ps": 104.5333, "revenue_ps": 102.5767, "capital_rese_ps": 1.098, "surplus_rese_ps": 38.7327, "undist_profit_ps": 168.3942, "extra_item": -53869719.02, "profit_dedt": 64680616431.2, "gross_margin": 117269735582.09, "current_ratio": 6.6193}` | Window is the **report period**. Has `ann_date` (filter by it). **No `update_flag`** — this endpoint cannot report that a figure was corrected. Ratios are %, per-share lines 元, but `gross_margin` / `profit_dedt` / `extra_item` are amounts in 元 despite their names. |
| `income` | `ts_code=600519.SH, start_date=20250930, end_date=20250930` | ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,end_type,basic_eps,diluted_eps,total_revenue,revenue,int_income,prem_earned,comm_income,n_commis_income,n_oth_income,n_oth_b_income,prem_income,out_prem,une_prem_reser,reins_income,n_sec_tb_income,n_sec_uw_income,n_asset_mg_income,oth_b_income,fv_value_chg_gain,invest_income,ass_invest_income,forex_gain,total_cogs,oper_cost,int_exp,comm_exp,biz_tax_surchg,sell_exp,admin_exp,fin_exp,assets_impair_loss,prem_refund,compens_payout,reser_insur_liab,div_payt,reins_exp,oper_exp,compens_payout_refu,insur_reser_refu,reins_cost_refund,other_bus_cost,operate_profit,non_oper_income,non_oper_exp,nca_disploss,total_profit,income_tax,n_income,n_income_attr_p,minority_gain,oth_compr_income,t_compr_income,compr_inc_attr_p,compr_inc_attr_m_s,ebit,ebitda,insurance_exp,undist_profit,distable_profit,rd_exp,fin_exp_int_exp,fin_exp_int_inc,transfer_surplus_rese,transfer_housing_imprest,transfer_oth,adj_lossgain,withdra_legal_surplus,withdra_legal_pubfund,withdra_biz_devfund,withdra_rese_fund,withdra_oth_ersu,workers_welfare,distr_profit_shrhder,prfshare_payable_dvd,comshare_payable_dvd,capit_comstock_div,continued_net_profit,update_flag | this window returned **0 rows**; by `period=20250930`: `{"end_date": "20250930", "ann_date": "20251030", "f_ann_date": "20251030", "report_type": "1", "comp_type": "1", "total_revenue": 130903889634.88, "n_income": 66898804746.17, "n_income_attr_p": 64626746712.18, "update_flag": "1"}` | Window is the **announcement date** — that is why the report-period window matched nothing. Amounts 元, year-to-date cumulative. `update_flag` ("1" = corrected) is the last field. |
| `balancesheet` | `ts_code=600519.SH, start_date=20250930, end_date=20250930` | ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,end_type,total_share,cap_rese,undistr_porfit,surplus_rese,special_rese,money_cap,trad_asset,notes_receiv,accounts_receiv,oth_receiv,prepayment,div_receiv,int_receiv,inventories,amor_exp,nca_within_1y,sett_rsrv,loanto_oth_bank_fi,premium_receiv,reinsur_receiv,reinsur_res_receiv,pur_resale_fa,oth_cur_assets,total_cur_assets,fa_avail_for_sale,htm_invest,lt_eqt_invest,invest_real_estate,time_deposits,oth_assets,lt_rec,fix_assets,cip,const_materials,fixed_assets_disp,produc_bio_assets,oil_and_gas_assets,intan_assets,r_and_d,goodwill,lt_amor_exp,defer_tax_assets,decr_in_disbur,oth_nca,total_nca,cash_reser_cb,depos_in_oth_bfi,prec_metals,deriv_assets,rr_reins_une_prem,rr_reins_outstd_cla,rr_reins_lins_liab,rr_reins_lthins_liab,refund_depos,ph_pledge_loans,refund_cap_depos,indep_acct_assets,client_depos,client_prov,transac_seat_fee,invest_as_receiv,total_assets,lt_borr,st_borr,cb_borr,depos_ib_deposits,loan_oth_bank,trading_fl,notes_payable,acct_payable,adv_receipts,sold_for_repur_fa,comm_payable,payroll_payable,taxes_payable,int_payable,div_payable,oth_payable,acc_exp,deferred_inc,st_bonds_payable,payable_to_reinsurer,rsrv_insur_cont,acting_trading_sec,acting_uw_sec,non_cur_liab_due_1y,oth_cur_liab,total_cur_liab,bond_payable,lt_payable,specific_payables,estimated_liab,defer_tax_liab,defer_inc_non_cur_liab,oth_ncl,total_ncl,depos_oth_bfi,deriv_liab,depos,agency_bus_liab,oth_liab,prem_receiv_adva,depos_received,ph_invest,reser_une_prem,reser_outstd_claims,reser_lins_liab,reser_lthins_liab,indept_acc_liab,pledge_borr,indem_payable,policy_div_payable,total_liab,treasury_share,ordin_risk_reser,forex_differ,invest_loss_unconf,minority_int,total_hldr_eqy_exc_min_int,total_hldr_eqy_inc_min_int,total_liab_hldr_eqy,lt_payroll_payable,oth_comp_income,oth_eqt_tools,oth_eqt_tools_p_shr,lending_funds,acc_receivable,st_fin_payable,payables,hfs_assets,hfs_sales,cost_fin_assets,fair_value_fin_assets,contract_assets,contract_liab,accounts_receiv_bill,accounts_pay,oth_rcv_total,fix_assets_total,cip_total,oth_pay_total,long_pay_total,debt_invest,oth_debt_invest,update_flag | this window returned **0 rows**; by `period=20250930`: `{"end_date": "20250930", "ann_date": "20251030", "total_assets": 304738184929.86, "total_liab": 39033160057.01, "total_hldr_eqy_exc_min_int": 257069964386.23}` | Window is the **announcement date**. Amounts 元. `total_share` here is share capital, not the `daily_basic` share count — its unit was not sampled. `update_flag` is the last field. |
| `cashflow` | `ts_code=600519.SH, start_date=20250930, end_date=20250930` | ts_code,ann_date,f_ann_date,end_date,comp_type,report_type,end_type,net_profit,finan_exp,c_fr_sale_sg,recp_tax_rends,n_depos_incr_fi,n_incr_loans_cb,n_inc_borr_oth_fi,prem_fr_orig_contr,n_incr_insured_dep,n_reinsur_prem,n_incr_disp_tfa,ifc_cash_incr,n_incr_disp_faas,n_incr_loans_oth_bank,n_cap_incr_repur,c_fr_oth_operate_a,c_inf_fr_operate_a,c_paid_goods_s,c_paid_to_for_empl,c_paid_for_taxes,n_incr_clt_loan_adv,n_incr_dep_cbob,c_pay_claims_orig_inco,pay_handling_chrg,pay_comm_insur_plcy,oth_cash_pay_oper_act,st_cash_out_act,n_cashflow_act,oth_recp_ral_inv_act,c_disp_withdrwl_invest,c_recp_return_invest,n_recp_disp_fiolta,n_recp_disp_sobu,stot_inflows_inv_act,c_pay_acq_const_fiolta,c_paid_invest,n_disp_subs_oth_biz,oth_pay_ral_inv_act,n_incr_pledge_loan,stot_out_inv_act,n_cashflow_inv_act,c_recp_borrow,proc_issue_bonds,oth_cash_recp_ral_fnc_act,stot_cash_in_fnc_act,free_cashflow,c_prepay_amt_borr,c_pay_dist_dpcp_int_exp,incl_dvd_profit_paid_sc_ms,oth_cashpay_ral_fnc_act,stot_cashout_fnc_act,n_cash_flows_fnc_act,eff_fx_flu_cash,n_incr_cash_cash_equ,c_cash_equ_beg_period,c_cash_equ_end_period,c_recp_cap_contrib,incl_cash_rec_saims,uncon_invest_loss,prov_depr_assets,depr_fa_coga_dpba,amort_intang_assets,lt_amort_deferred_exp,decr_deferred_exp,incr_acc_exp,loss_disp_fiolta,loss_scr_fa,loss_fv_chg,invest_loss,decr_def_inc_tax_assets,incr_def_inc_tax_liab,decr_inventories,decr_oper_payable,incr_oper_payable,others,im_net_cashflow_oper_act,conv_debt_into_cap,conv_copbonds_due_within_1y,fa_fnc_leases,im_n_incr_cash_equ,net_dism_capital_add,net_cash_rece_sec,credit_impa_loss,use_right_asset_dep,oth_loss_asset,end_bal_cash,beg_bal_cash,end_bal_cash_equ,beg_bal_cash_equ,update_flag | this window returned **0 rows**; by `period=20250930`: `{"end_date": "20250930", "ann_date": "20251030", "n_cashflow_act": 38196802155.27, "n_cash_flows_fnc_act": -43243803506.28}` | Window is the **announcement date**. The `period=` query returned **2 identical rows** — dedupe. Amounts 元. `update_flag` is the last field. |
| `announcement` | `ts_code=600519.SH, start_date=20251101, end_date=20251128` | — | — | `code=40101` 请指定正确的接口名 — **the interface does not exist for this account**. |
| `news` | `start_date=20251120, end_date=20251122` | — | — | `code=40203` — **no permission**. |
| `report_rc` | `ts_code=600519.SH` | ts_code,name,report_date,report_title,report_type,classify,org_name,author_name,quarter,op_rt,op_pr,tp,np,eps | — | Broker research reports. **5000 rows for one ticker** — likely the interface row cap, so assume truncation. Use it as the `get_news` source. |
| `major_news` | `start_date=20251101, end_date=20251128` | title,pub_time,src,url | — | 800 rows. No `ts_code` — cannot be filtered to one ticker; it is a market-wide feed. |

---

## 3. Per-endpoint notes

### `stock_basic`

One row for `600519.SH`. `symbol` is the bare 6-digit code (`600519`) and
`ts_code` carries the exchange (`600519.SH`) — the vendor's symbol normalizer
must keep Tushare's spelling and not convert `.SH` to Yahoo's `.SS`.
`list_date` is `YYYYMMDD`. `act_name` / `act_ent_type` carry the controlling
shareholder and its type, in Chinese.

### `trade_cal`

One row per **calendar** day in the window — the 6-day window 20251120–20251125
came back as 6 rows, so weekends are included and `is_open` must be read
(`is_open` was 1 on the sampled trading day, `pretrade_date` the day before).
Exchange codes seen: `SSE`.

### `daily`

One row per trading day: the 9-day window 20251120–20251128 came back as 7 rows
(the seven trading days). The **first row was the newest date** (20251128, the
window's last day), so sort ascending before rendering an OHLC table. `change`
and `pct_chg` are redundant with `pre_close`/`close` — recompute rather than
trust them if a rounding check matters.

### `adj_factor`

One row per trading day, same window and same newest-first ordering as `daily`.
The factor is cumulative since listing (8.3056 for 600519). To adjust a price
series to an as-of basis, multiply by `factor / factor_at_as_of`.

### `daily_basic`

A single day's snapshot: `ts_code`, `trade_date` and 16 metrics. It has no
window parameter — ask for one `trade_date`. Valuation multiples (`pe`,
`pe_ttm`, `pb`, `ps`, `ps_ttm`), turnover (`turnover_rate`,
`turnover_rate_f`), volume ratio (`volume_ratio`), dividend yield (`dv_ratio`,
`dv_ttm`), share counts (`total_share`, `float_share`, `free_share` — 万股) and
market caps (`total_mv`, `circ_mv` — 万元).

### `fina_indicator`

108 fields: per-share lines, margin and turnover ratios, liquidity and
solvency ratios, returns, and year-on-year growth. Ratios are %, per-share
lines 元, `turn_days` in days — but watch the amount-named fields: `gross_margin`
is a gross-profit **amount** in 元 (the percentage is `grossprofit_margin`), and
`profit_dedt` / `extra_item` are amounts too. It carries `ann_date`, so it can
be filtered by announcement date, but **not** `update_flag` — unlike the
statements, it cannot tell you that a figure was later corrected.

### `income` / `balancesheet` / `cashflow`

The three statements share a shape: `ts_code`, `ann_date`, `f_ann_date`,
`end_date` (the report period), `report_type`, `comp_type`, `end_type`, then the
line items, and `update_flag` last. `cashflow` swaps the order of `comp_type`
and `report_type` — read by name, never by position.

The columns a vendor actually renders (all present in the field lists above):

| Statement | Columns |
|---|---|
| `income` | `revenue`, `operate_profit`, `total_profit`, `n_income`, `n_income_attr_p` (also `total_revenue`, `ebit`, `ebitda`) |
| `balancesheet` | `total_assets`, `total_liab`, `total_hldr_eqy_exc_min_int`, `money_cap` |
| `cashflow` | `n_cashflow_act`, `n_cashflow_inv_act`, `n_cash_flows_fnc_act`, `c_fr_sale_sg` |

Measured `balancesheet` values for 20250930 (元): `total_assets`
304,738,184,929.86, `total_liab` 39,033,160,057.01, `total_hldr_eqy_exc_min_int`
257,069,964,386.23.

### `report_rc` / `major_news`

The only two news-ish interfaces this account can read. `report_rc` is
filterable by `ts_code` and carries `report_date`, `report_title`, `org_name`
(broker), `op_rt` (rating), `op_pr` (target price), `tp`/`np` (profit
forecasts) and `eps`. `major_news` carries `title`, `pub_time`, `src` and `url`
but no ticker, so it is a market-wide feed.

---

## 4. What the probe could not settle

- **Row limits.** The plan's limits (6000 rows for `daily`, 100 for the
  statements) come from Tushare's documentation, not from this probe — no
  query came close. `report_rc` returning exactly 5000 rows suggests a cap
  there, but the probe cannot confirm it.
- **Untriggered error codes.** `40003`, `-2001`, `40002` and `40202` never
  appeared (§1.4).
- **Unsampled fields.** `daily_basic.float_share/free_share/total_mv/circ_mv`,
  `balancesheet.total_share`, the `report_date` and `pub_time` formats, and the
  `update_flag` value on `balancesheet` and `cashflow`.
- **Whether `daily`/`adj_factor` really are newest-first for every window.** The
  single sampled window supports it; the vendor should sort explicitly anyway.
