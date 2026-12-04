import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, type Backtest, type BacktestCreate, type BacktestItem, type BacktestPreview, type Meta } from "../api";
import { VARIANT_LABELS, modelLabel, versionLabel } from "../components/RunFilters";
import { currencyOf, fmtDuration, fmtMoney, ratingColor } from "../format";
import { StatusCell } from "./RunsPage";

const ANALYST_NAMES: Record<string, string> = { market: "Market", social: "Sentiment", news: "News", fundamentals: "Fundamentals" };
const BT_STATUS: Record<Backtest["status"], [string, string]> = {
  ready: ["pill-quiet", "Ready"],
  running: ["pill-live", "Running"],
  paused: ["pill-quiet", "Paused"],
  finished: ["pill-done", "Finished"],
  cancelled: ["pill-bad", "Cancelled"],
};
/** The suffixes that name an A-share listing: its backtest runs on the Chinese trading calendar. */
const A_SHARE = /\.(SH|SZ|SS)$/i;

/**
 * The budget to suggest: the estimate plus a margin, so a price estimate a
 * little off does not stop the run.
 *
 * Nothing is suggested when the currency has no estimate yet: a made-up
 * number would be a made-up price.
 */
function suggestedBudget(p: BacktestPreview, currency: string): number | null {
  const total = currency === "CNY" ? p.estimate_total_cny : p.estimate_total_usd;
  if (total == null) return null;
  return Math.max(1, Math.ceil(total * 1.3 * 100) / 100);
}

export default function BacktestsPage() {
  const [list, setList] = useState<Backtest[]>();
  const [error, setError] = useState<string>();
  const [meta, setMeta] = useState<Meta>();
  const [metaError, setMetaError] = useState<string>();
  const [creating, setCreating] = useState(false);

  const load = useCallback(() => {
    api.backtests().then(setList).catch((e) => setError(String(e.message ?? e)));
  }, []);

  useEffect(() => {
    load();
    api.meta().then(setMeta).catch((e) => setMetaError(String(e.message ?? e)));
  }, [load]);

  const live = list?.some((b) => b.status === "running" || b.counts.running > 0 || b.counts.queued > 0);
  useEffect(() => {
    if (!live) return;
    const t = window.setInterval(load, 3000);
    return () => window.clearInterval(t);
  }, [live, load]);

  return (
    <>
      <header className="page-head">
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <h1>Backtests</h1>
          <span className="subtitle">Agent decisions on past dates, generated under a hard budget cap. Every run is also kept in Runs with its full log.</span>
        </div>
        <button className="btn btn-primary" disabled={!!metaError} onClick={() => setCreating(true)}>New backtest</button>
      </header>
      {error && <div className="error">{error}</div>}
      {metaError && (
        <div className="error">
          The backtest form needs the desk's settings and they could not be read: {metaError}. The rest of the page still works.
        </div>
      )}
      {list && list.length === 0 && (
        <section className="panel panel-pad">
          <div className="empty">No backtests yet.</div>
          <button className="btn btn-primary" disabled={!!metaError} onClick={() => setCreating(true)}>New backtest</button>
        </section>
      )}
      {list?.map((bt) => <BacktestCard key={bt.id} bt={bt} onChange={load} />)}
      {creating && meta && <NewBacktestDialog meta={meta} onClose={() => setCreating(false)} onCreated={() => { setCreating(false); load(); }} />}
    </>
  );
}

function NewBacktestDialog({ meta, onClose, onCreated }: { meta: Meta; onClose: () => void; onCreated: () => void }) {
  const today = new Date().toISOString().slice(0, 10);
  const yearAgo = new Date(Date.now() - 365 * 86400000).toISOString().slice(0, 10);
  const [name, setName] = useState("");
  const [nameSet, setNameSet] = useState(false);
  const [tickers, setTickers] = useState("");
  const [start, setStart] = useState(yearAgo);
  const [end, setEnd] = useState(today);
  const [sample, setSample] = useState("");
  const [analysts, setAnalysts] = useState<string[]>(["market", "fundamentals"]);
  const [depth, setDepth] = useState(1);
  const providers = meta.providers ?? [{ id: "deepseek", label: "DeepSeek", key: "DEEPSEEK_API_KEY", present: true, quick: meta.models.quick, deep: meta.models.deep, currency: "USD" }];
  const [provider, setProvider] = useState(providers[0].id);
  const prov = providers.find((p) => p.id === provider) ?? providers[0];
  const [quick, setQuick] = useState(prov.quick[0] ?? "");
  const [deep, setDeep] = useState(prov.deep[0] ?? "");
  const [budget, setBudget] = useState("1");
  // The currency the runs will be billed in: the budget has to be in it, or
  // the cap would sit in a currency nothing is ever spent in.
  const currency = currencyOf([deep.trim(), quick.trim()], provider, meta);
  // Whether the user has set the budget themselves. A ref, not a state: the
  // preview does not depend on it, so typing in the budget box must not send
  // another preview request.
  const budgetSet = useRef(false);
  const [preview, setPreview] = useState<BacktestPreview>();
  const [previewError, setPreviewError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  // The number of the newest preview request. An answer whose number is not
  // the current one is stale and must not land.
  const previewSeq = useRef(0);

  const list = tickers.split(/[\s,;]+/).map((t) => t.trim().toUpperCase()).filter(Boolean);
  const aShare = list.some((t) => A_SHARE.test(t));
  const autoName = `${list[0] ?? "Backtest"} · ${start}→${end}`;
  const budgetValue = Number(budget);
  const ready = list.length > 0 && !!start && !!end && start < end && budgetValue > 0 && analysts.length > 0;
  // The estimate in the currency the runs will be billed in. The other currency's
  // estimate is about other runs, not about this backtest.
  const perRun = preview ? (currency === "CNY" ? preview.estimate_per_run_cny : preview.estimate_per_run_usd) : undefined;
  const total = preview ? (currency === "CNY" ? preview.estimate_total_cny : preview.estimate_total_usd) : undefined;
  const suggested = preview ? suggestedBudget(preview, currency) : null;

  const body = (): BacktestCreate => ({
    name: nameSet ? name : autoName,
    tickers: list,
    start,
    end,
    sample: sample && Number(sample) > 0 ? Number(sample) : null,
    analysts,
    depth,
    deep_model: deep.trim(),
    quick_model: quick.trim(),
    provider,
    budget_usd: currency === "CNY" ? null : budgetValue,
    budget_cny: currency === "CNY" ? budgetValue : null,
  });

  // The preview is debounced: every keystroke in the dates would otherwise be
  // a request for the trading calendar. A calendar request is one call to the
  // vendor every time -- the Chinese calendar is fetched whole, because a
  // calendar changes -- so the debounce is what keeps the preview cheap.
  useEffect(() => {
    if (!ready) {
      setPreview(undefined);
      setPreviewError(undefined);
      return;
    }
    const seq = ++previewSeq.current;
    const timer = window.setTimeout(() => {
      api.previewBacktest(body()).then((p) => {
        // A newer request has been made while this one was in flight: this
        // answer is about an older window, and the budget it suggests is
        // about that older window too.
        if (seq !== previewSeq.current) return;
        setPreview(p);
        setPreviewError(undefined);
        const suggested = suggestedBudget(p, currency);
        if (!budgetSet.current && suggested != null) setBudget(String(suggested));
      }).catch((e: any) => {
        if (seq !== previewSeq.current) return;
        setPreview(undefined);
        setPreviewError(String(e.message ?? e));
      });
    }, 400);
    return () => {
      window.clearTimeout(timer);
      // Whatever is in flight is stale now: a newer request is on its way, or
      // the dialog is going away. Its answer must not land.
      previewSeq.current += 1;
    };
  }, [ready, tickers, start, end, sample, analysts.join(","), depth, provider, quick, deep]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && !busy && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy]);

  const create = async (andStart: boolean) => {
    setBusy(true);
    setError(undefined);
    try {
      const bt = await api.createBacktest(body());
      if (andStart) await api.backtestAction(bt.id, "start");
      onCreated();
    } catch (e: any) {
      setError(String(e.message ?? e));
      setBusy(false);
    }
  };

  const blocked = !list.length || start >= end || budgetValue <= 0 || !analysts.length || !quick.trim() || !deep.trim() || (!!prov.key && !prov.present) || !(nameSet ? name : autoName).trim();

  return (
    <div className="scrim" onMouseDown={(e) => !busy && e.target === e.currentTarget && onClose()}>
      <div className="dialog dialog-wide" role="dialog" aria-modal="true" aria-labelledby="new-backtest-title">
        <h2 id="new-backtest-title">New backtest</h2>
        <div className="field">
          <label htmlFor="bt-name">Name</label>
          <input id="bt-name" className="input" value={nameSet ? name : autoName} onChange={(e) => { setName(e.target.value); setNameSet(true); }} />
          <span className="hint">How the backtest is told apart in the list. Follows the ticker and the dates until you change it.</span>
        </div>
        <div className="field">
          <label htmlFor="bt-tickers">Tickers</label>
          <input id="bt-tickers" className="input" value={tickers} onChange={(e) => setTickers(e.target.value)} autoFocus placeholder="600519.SH, 000001.SZ" />
          <span className="hint">{list.length > 1 ? `${list.length} tickers, two at a time` : "Separate several with commas"}</span>
        </div>
        <div className="row2">
          <div className="field">
            <label htmlFor="bt-start">Start</label>
            <input id="bt-start" className="input" type="date" value={start} onChange={(e) => setStart(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="bt-end">End</label>
            <input id="bt-end" className="input" type="date" value={end} onChange={(e) => setEnd(e.target.value)} />
          </div>
        </div>
        <div className="field">
          <label htmlFor="bt-sample">Sample (dates)</label>
          <input id="bt-sample" className="input" type="number" min={1} max={520} value={sample} onChange={(e) => setSample(e.target.value)} placeholder="all of them" />
          <span className="hint">Empty runs every date on the weekly grid. A pilot is the cheap way to try a setup.</span>
        </div>
        <div className="field">
          <span className="label">Analysts</span>
          <div className="checks">
            {(meta.analysts ?? []).map((a) => {
              const on = analysts.includes(a);
              return (
                <button
                  key={a}
                  className={`check${on ? " on" : ""}`}
                  aria-pressed={on}
                  onClick={() => setAnalysts((cur) => (on ? cur.filter((x) => x !== a) : (meta.analysts ?? []).filter((x) => x === a || cur.includes(x))))}
                >
                  {ANALYST_NAMES[a] ?? a}
                </button>
              );
            })}
          </div>
        </div>
        <div className="row2">
          <div className="field">
            <span className="label">Debate rounds</span>
            <div className="seg">
              {[1, 2, 3].map((d) => (
                <button key={d} className={depth === d ? "on" : ""} onClick={() => setDepth(d)}>{d}</button>
              ))}
            </div>
            <span className="hint">More rounds cost more.</span>
          </div>
          <div className="field">
            <label htmlFor="bt-provider">Provider</label>
            <select id="bt-provider" className="select" value={provider} onChange={(e) => { const p = providers.find((x) => x.id === e.target.value) ?? providers[0]; setProvider(p.id); setQuick(p.quick[0] ?? ""); setDeep(p.deep[0] ?? ""); }}>
              {providers.map((p) => <option key={p.id} value={p.id}>{p.label}{p.key && !p.present ? " (no key)" : ""}</option>)}
            </select>
          </div>
        </div>
        <div className="field">
          <label htmlFor="bt-quick-model">Models · quick / deep</label>
          <div style={{ display: "flex", gap: 8 }}>
            <input id="bt-quick-model" className="input" list="bt-quick-model-ids" value={quick} onChange={(e) => setQuick(e.target.value)} placeholder="quick model id" style={{ flex: 1, minWidth: 0 }} />
            <datalist id="bt-quick-model-ids">{prov.quick.map((m) => <option key={m} value={m} />)}</datalist>
            <input className="input" list="bt-deep-model-ids" aria-label="Deep model" value={deep} onChange={(e) => setDeep(e.target.value)} placeholder="deep model id" style={{ flex: 1, minWidth: 0 }} />
            <datalist id="bt-deep-model-ids">{prov.deep.map((m) => <option key={m} value={m} />)}</datalist>
          </div>
          <span className="hint">Any model id your provider serves. The quick model reads and debates, the deep model is called by the two managers.</span>
        </div>
        <div className="row2">
          <div className="field">
            <label htmlFor="bt-budget">Budget ({currency === "CNY" ? "CNY ¥" : "USD $"})</label>
            <input id="bt-budget" className="input" type="number" min={0.01} step={0.01} value={budget} onChange={(e) => { setBudget(e.target.value); budgetSet.current = true; }} />
            <span className="hint">A hard cap in {currency}: the backtest stops when it is spent.</span>
          </div>
          <div className="field">
            <span className="label">This backtest would run</span>
            {preview ? (
              <>
                <div className="hint">
                  {preview.dates} date{preview.dates === 1 ? "" : "s"} × {list.length} ticker{list.length === 1 ? "" : "s"} = {preview.runs} run{preview.runs === 1 ? "" : "s"}
                  {perRun != null ? `, about ${fmtMoney(perRun, currency)} each (the average for this configuration) → about ${fmtMoney(total, currency)}` : ""}
                </div>
                {perRun == null ? (
                  <div className="hint">No estimate for {currency} yet: the cap is checked against what has actually been spent.</div>
                ) : (
                  <div className="hint">Suggested budget: {fmtMoney(suggested, currency)}</div>
                )}
              </>
            ) : previewError ? (
              <div className="hint" style={{ color: "var(--warn)" }}>Could not work out the cost: {previewError}</div>
            ) : (
              <span className="hint">Fill the fields above and this turns into a cost.</span>
            )}
          </div>
        </div>
        <p className="muted" style={{ fontSize: 11.5, margin: 0 }}>
          {aShare ? "An A-share backtest runs on the A-share trading calendar. " : ""}
          Try a Sample first: the runs a pilot made are reused later, so they are not paid for twice.
        </p>
        {error && <div className="error">{error}</div>}
        <div className="dialog-foot">
          <span className="muted" style={{ fontSize: 12 }}>
            Creating a backtest spends nothing. The runs start when you press Start.
          </span>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="btn btn-ghost" disabled={busy} onClick={onClose}>Cancel</button>
            <button className="btn" disabled={busy || blocked} onClick={() => create(false)}>Create backtest</button>
            <button className="btn btn-primary" disabled={busy || blocked} onClick={() => create(true)}>{busy ? "Starting…" : "Create and start"}</button>
          </div>
        </div>
      </div>
    </div>
  );
}

function BacktestCard({ bt, onChange }: { bt: Backtest; onChange: () => void }) {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const c = bt.config;
  const done = bt.counts.finished + bt.counts.failed + bt.counts.cancelled;
  const inFlight = bt.counts.running + bt.counts.queued;
  // The currency the provider bills in: the cap that applies is the one in it.
  const currency = bt.currency || "USD";
  const spent = currency === "CNY" ? bt.spent_cny : bt.spent_usd;
  const budget = currency === "CNY" ? bt.budget_cny : bt.budget_usd;
  const perRun = currency === "CNY" ? bt.estimate_per_run_cny : bt.estimate_per_run_usd;
  const remaining = currency === "CNY" ? bt.estimate_remaining_cny : bt.estimate_remaining_usd;
  const committed = perRun != null && budget != null ? Math.min(spent + inFlight * perRun, budget) : spent;
  // A cap in the other currency is shown too: it is a cap, even if nothing is spent in it.
  const otherCaps = [
    currency !== "USD" && bt.budget_usd != null ? { currency: "USD", budget: bt.budget_usd, spent: bt.spent_usd } : null,
    currency !== "CNY" && bt.budget_cny != null ? { currency: "CNY", budget: bt.budget_cny, spent: bt.spent_cny } : null,
  ].filter((x): x is { currency: string; budget: number; spent: number } => x != null);
  const [pillClass, pillLabel] = BT_STATUS[bt.status];
  const dated = c.grid.sample ? `${c.dates.length} of ${c.grid.grid_size} weekly dates` : `${c.dates.length} weekly dates`;

  const act = async (action: "start" | "pause" | "cancel") => {
    setBusy(true);
    setError(undefined);
    try {
      await api.backtestAction(bt.id, action);
      onChange();
    } catch (e: any) {
      setError(String(e.message ?? e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel panel-pad bt">
      <div className="bt-head">
        <div>
          <h2>
            {bt.name} <span className={`pill ${pillClass}`}>{pillLabel}</span>
          </h2>
          <div className="bt-config">
            TradingAgents {versionLabel(c.engine_version)} · {c.variant ? `${VARIANT_LABELS[c.variant] ?? c.variant} · ` : ""}{c.tickers.join(" + ")} · {dated} from {c.grid.start} to {c.grid.end} · {c.analysts.map((a) => ANALYST_NAMES[a] ?? a).join(" + ")} · memory {c.memory} ·{" "}
            <span className="mono" style={{ fontSize: 11.5 }}>{modelLabel(c.quick_model)} · {modelLabel(c.deep_model)}</span> · debate rounds {c.depth}
            {c.provider ? <> · <span className="mono" style={{ fontSize: 11.5 }}>{c.provider}</span></> : null}
          </div>
        </div>
        <div className="bt-actions">
          {(bt.status === "ready" || bt.status === "paused") && (
            <button className="btn btn-primary" disabled={busy} onClick={() => act("start")}>{bt.status === "ready" ? "Start" : "Resume"}</button>
          )}
          {bt.status === "running" && <button className="btn" disabled={busy} onClick={() => act("pause")}>Pause</button>}
          {(bt.status === "running" || bt.status === "paused" || bt.status === "ready") && (
            <button className="btn btn-ghost" disabled={busy} onClick={() => act("cancel")}>Cancel</button>
          )}
        </div>
      </div>

      <div className="metrics">
        <div className="metric"><span className="cap">Runs done</span><b>{done} / {bt.items.length}</b></div>
        <div className="metric"><span className="cap">In flight</span><b>{inFlight}</b></div>
        <div className="metric"><span className="cap">Failed</span><b style={{ color: bt.counts.failed ? "var(--bad)" : undefined }}>{bt.counts.failed}</b></div>
        <div className="metric"><span className="cap">Est. per run</span><b>{fmtMoney(perRun, currency)}</b></div>
        <div className="budget">
          <span className="cap">Spent {fmtMoney(spent, currency)} of {fmtMoney(budget, currency)} cap</span>
          <div className="budget-bar" role="img" aria-label={`Spent ${fmtMoney(spent, currency)} of ${fmtMoney(budget, currency)}`}>
            <em style={{ left: 0, width: `${budget ? (committed / budget) * 100 : 0}%` }} />
            <i style={{ width: `${budget ? Math.min(spent / budget, 1) * 100 : 0}%` }} />
          </div>
          <span className="muted" style={{ fontSize: 11.5 }}>
            {perRun != null ? `About ${fmtMoney(remaining, currency)} still to spend` : `No estimate for ${currency} yet: the cap is checked against what has actually been spent`}
          </span>
          {otherCaps.map((o) => (
            <span key={o.currency} className="muted" style={{ fontSize: 11.5 }}>
              Also capped at {fmtMoney(o.budget, o.currency)} (spent {fmtMoney(o.spent, o.currency)})
            </span>
          ))}
        </div>
      </div>

      {bt.counts.finished > 0 && (
        <div className="cta-center">
          <button className="btn btn-primary btn-lg" onClick={() => navigate(`/backtests/${bt.id}`)}>
            View results →
          </button>
          <span className="muted">Equity curves, trades with reasons, benchmarks and the placebo, from {bt.counts.finished} finished decision{bt.counts.finished === 1 ? "" : "s"}. No extra LLM cost.</span>
        </div>
      )}

      {bt.note && <div className="bt-note">{bt.note}</div>}
      {error && <div className="error">{error}</div>}

      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Decision date</th>
              <th>Ticker</th>
              <th>Status</th>
              <th>Rating</th>
              <th className="r">Cost est.</th>
              <th className="r">Duration</th>
              <th>Note</th>
            </tr>
          </thead>
          <tbody>
            {bt.items.map((it) => (
              <ItemRow key={`${it.date}-${it.ticker}`} it={it} currency={currency} onOpen={() => it.run_id && navigate(`/runs/${it.run_id}`)} />
            ))}
          </tbody>
        </table>
      </div>

      <p className="bt-honesty">
        This page generates the decisions; View results replays them into trades, returns and benchmarks at no extra LLM cost. Prices are
        cut at each decision date and today's company profile is withheld. Financial statements may include figures filed after the date, and the model may
        already know how these dates played out. Failed runs are retried once and never counted as Holds.
      </p>
    </section>
  );
}

function ItemRow({ it, currency, onOpen }: { it: BacktestItem; currency: string; onOpen: () => void }) {
  const dash = <span className="muted">—</span>;
  const cost = currency === "CNY" ? it.cost_cny : it.cost_usd;
  const notes = [it.reused && "reused earlier run", it.attempts > 1 && `${it.attempts} attempts`].filter(Boolean).join(" · ");
  return (
    <tr onClick={onOpen} style={{ cursor: it.run_id ? "pointer" : "default" }}>
      <td className="num">{it.date}</td>
      <td style={{ fontWeight: 700 }}>{it.ticker}</td>
      <td>{it.status === "pending" ? <span className="muted">Waiting</span> : <StatusCell status={it.status} />}</td>
      <td className="rating" style={{ color: ratingColor(it.rating) }}>{it.rating ?? dash}</td>
      <td className="r">{cost ? fmtMoney(cost, currency) : dash}</td>
      <td className="r">{it.duration_s != null ? fmtDuration(it.duration_s) : dash}</td>
      <td className="muted">{notes || ""}</td>
    </tr>
  );
}
