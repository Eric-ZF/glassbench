# Raw Tushare probe output

This directory is the raw evidence behind [`../tushare-field-map.md`](../tushare-field-map.md),
recorded on **2026-12-01** against `https://api.tushare.pro` with the account in the
repo's `.env` (ticker `600519.SH`). `probe1-output.txt` and `probe2-output.txt` are
sections 1–2 of the committed probe script `backend/tools/tushare_probe.py` (it
reproduces both in one run); `probe3-output.txt` sweeps `research_report` / `report_rc`
/ `major_news` (source `probe3-source.py`, which reads the token from the
`TUSHARE_TOKEN` environment variable); `probe4b-output.txt` shows `report_rc` with the
default field set versus an explicit `fields` request and the `major_news` 800-row cap
(source `probe4b-source.py`); `probe5-output.txt` shows which rows survive a cap
(source `probe5-source.py`); `probe6-output.txt` measures `daily_basic` with a single
`trade_date` versus a `start_date`/`end_date` window (source `probe6-source.py`); and
`probe7-output.txt` measures `report_rc`'s field count under a capped (5000-row) and an
uncapped (68-row) response plus the `major_news` cap (source `probe7-source.py`, added in
the fix round). `probe8-output.txt` sweeps the Chinese macro interfaces — `cn_gdp`,
`cn_cpi`, `cn_ppi`, `cn_m`, `shibor` and the candidates that do not exist
(`cn_unemployment`, `cn_industrial_production`, `cn_retail_sales`, `cn_m2`,
`cn_cpi_monthly`) plus `yc_cb`, the government-bond curve whose permission this account
does not have (source `probe8-source.py`, a copy of `backend/tools/tushare_probe_macro.py`;
recorded **2026-12-02**).
`probe9-output.txt` measures what a statement window by **announcement date**
answers -- how many rows come back, whether their announcement dates fall inside
the requested window, and whether any report period carries two announcement
dates (source `probe9-source.py`, a copy of `backend/tools/tushare_probe_statements.py`;
recorded **2026-12-02**). Every file contains field names, sample rows and API messages only — the
token is never printed and does not appear in any of them. To re-run: the probe script
with `TUSHARE_TOKEN=<token> python3 -I backend/tools/tushare_probe.py`, probe 3 with
`TUSHARE_TOKEN=<token> python3 -I docs/tushare-probe/probe3-source.py`, and probes 4b, 5,
6, 7, 8 and 9 the same way (`TUSHARE_TOKEN=<token> python3 -I docs/tushare-probe/probe4b-source.py`,
and the same for the others). Every script reads the token from the `TUSHARE_TOKEN`
environment variable and stops with a clear message when it is not set; none of them
reads the repository's `.env` by path any more, so they do not depend on where the
repository lives. The only change made to the copied sources is that token source: probe 3 was
recorded reading `TUSHARE_API_TOKEN` first, and its copy reads `TUSHARE_TOKEN` like
every other script; everything else is byte-identical to the scripts that produced
the outputs.
