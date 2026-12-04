export type Stage = { id: string; label: string };
export type AgentMeta = {
  id: string;
  label: string;
  name: string;
  stage: string;
  role: "quick" | "deep" | "rule";
  reads: string[];
  analyst_key: string | null;
};
export type EngineBuild = { version: string; commit: string; adjusted: boolean; changes: string[] };

export type AihfMeta = {
  installed: boolean;
  error?: string;
  version?: string;
  analysts?: { name: string; label: string; kind: "llm" | "quant"; approach: string; what: string }[];
  strategies?: { name: string; display_name: string; mode: string; models: { name: string; weight: number }[] }[];
  models?: { model_name: string; display_name: string; provider: string; key: string | null; present: boolean }[];
  default_model?: string;
  data_key?: { name: string; present: boolean };
  data_sources?: { id: string; label: string; native: boolean; note: string; key: string | null; present: boolean }[];
  rating_rule?: string;
};

export type VibeMeta = { installed: boolean; version?: string | null; providers: string[]; modes?: string[]; rating_rule?: string; dir?: string };

export type VibeSession = {
  kind: "session" | "swarm"; id: string; key: string; prompt: string; started: number; status?: string | null;
  tool_calls?: number | null; answered: boolean; imported_run?: string | null;
};

export type Meta = {
  version: string;
  stages: Stage[];
  agents: AgentMeta[];
  analysts: string[];
  models: { quick: string[]; deep: string[] };
  providers: { id: string; label: string; key: string | null; present: boolean; quick: string[]; deep: string[]; currency: string }[];
  /** What a model costs per million tokens, in the currency the provider bills in. */
  pricing: Record<string, { input: number; output: number; currency: string; cache_read?: number }>;
  default_trade_date: string;
  engine_version?: string;
  engine_builds?: Record<string, EngineBuild>;
  keys: { name: string; present: boolean; length: number }[];
  variants?: Record<string, { label: string; detail: string }>;
  engines?: { ai_hedge_fund?: AihfMeta; vibe_trading?: VibeMeta };
};

export type Decision = {
  research?: { recommendation?: string | null; rationale?: string | null; strategic_actions?: string | null };
  trader?: { action?: string | null; reasoning?: string | null; entry_price?: number | null; stop_loss?: number | null; position_sizing?: string | null };
  portfolio?: { rating?: string | null; executive_summary?: string | null; investment_thesis?: string | null; price_target?: number | null; time_horizon?: string | null } | null;
  // AI Hedge Fund runs
  engine?: string;
  status?: "executed" | "pending";
  as_of?: string;
  conviction?: number;
  stance?: "Long" | "Flat" | "Short";
  target_weight?: number;
  final_weight?: number;
  rating_rule?: string;
  data_source?: string;
  data_label?: string;
  data_native?: boolean;
  clamps?: { limit: string; ticker: string | null; before: number; after: number }[];
  signals?: { analyst: string; strategy: string; signal: string | null; confidence: number | null; conviction: number; abstained: boolean }[];
  strategies?: { name: string; slice: number; conviction: number | null; weight: number; flat_reason: string | null }[];
  execution?: { as_of?: string; fills?: { ticker: string; side: string; quantity: number; price: number }[]; nav?: number; executed_weight?: number; refreshed_as_of?: string; pending?: string; scheduled?: string | null };
};

export type Run = {
  id: string;
  ticker: string;
  trade_date: string;
  analysts: string[];
  depth: number;
  deep_model: string;
  quick_model: string;
  status: "queued" | "running" | "finished" | "failed" | "cancelled";
  engine: string;
  engine_version: string;
  provider: string;
  purpose?: "live" | "backtest" | "imported";
  backtest_id?: string | null;
  memory?: "shared" | "off";
  variant?: string;
  /** AI Hedge Fund: where the numbers came from (empty or financial-datasets = native, yahoo = Glassbench's free adapter). */
  data_source?: string;
  models_served?: string[] | null;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  rating: string | null;
  decision: Decision | null;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  /** The renminbi cost, for a provider that bills in renminbi. Empty for the runs that cost dollars. */
  cost_cny: number | null;
  /** The currency this run was billed in: "USD" or "CNY". */
  currency: string;
  llm_calls: number;
  tool_calls: number;
  flags: number;
  error: string | null;
  progress?: { order: string[]; state: Record<string, string> };
};

export type DeskEvent = {
  run_id: string;
  seq: number;
  ts: number;
  type: string;
  agent: string | null;
  payload: Record<string, any>;
};

export type IbkrConfig = { host: string; port: number; client_id: number };
export type BrokerId = "none" | "alpaca" | "ibkr";
export type DeskSettings = { broker: BrokerId; ibkr: IbkrConfig; brokers: Record<BrokerId, { label: string; detail: string }> };
export type BrokerCheck = { ok: boolean; summary: string; details: string[] };

export type SearchSnippet = { agent: string | null; type: string; seq: number; snippet: string };
export type SearchResult = { query: string; total_hits: number; runs: { run_id: string; hits: number; snippets: SearchSnippet[] }[] };

export type RunFile = { path: string; label: string | null; bytes: number; group: "artifacts" | "tool_outputs" | "prompts" };

export type BacktestItem = {
  ticker: string;
  date: string;
  status: Run["status"] | "pending";
  reused: boolean;
  attempts: number;
  run_id: string | null;
  rating: string | null;
  cost_usd: number;
  cost_cny: number;
  duration_s: number | null;
};
export type Backtest = {
  id: string;
  name: string;
  created_at: number;
  status: "ready" | "running" | "paused" | "finished" | "cancelled";
  /** Each budget caps the currency it is in. Empty means no budget in that currency. */
  budget_usd: number | null;
  budget_cny: number | null;
  /** The currency the provider bills in: the budget that caps this backtest is the one in it. */
  currency: string;
  note: string | null;
  config: {
    tickers: string[];
    dates: string[];
    analysts: string[];
    depth: number;
    deep_model: string;
    quick_model: string;
    memory: string;
    engine_version: string;
    variant?: string;
    /** The provider that served the models: two providers can suggest the same model ids. */
    provider?: string;
    grid: { frequency?: string; start?: string; end?: string; grid_size?: number; sample?: number | null };
  };
  items: BacktestItem[];
  counts: Record<string, number>;
  spent_usd: number;
  spent_cny: number;
  estimate_per_run_usd: number | null;
  estimate_per_run_cny: number | null;
  estimate_remaining_usd: number | null;
  estimate_remaining_cny: number | null;
  estimate_total_usd: number | null;
  estimate_total_cny: number | null;
};

export type SimMetrics = {
  total_return: number;
  annual_return: number | null;
  volatility: number | null;
  sharpe: number | null;
  max_drawdown: number;
  time_in_market: number;
  trades: number;
  costs: number;
  days: number;
};
export type SimTrade = { date: string; side: "buy" | "sell"; price: number; weight_before: number; weight_after: number; cost: number; reason: string; run_id: string | null; n?: number };
export type SimPeriod = {
  start: string;
  end: string;
  start_price: number;
  end_price: number;
  weight: number;
  stock_return: number;
  book_return: number;
  verdict: "held" | "missed gain" | "avoided loss" | "flat";
  ongoing: boolean;
  opened_by: { n: number; side: "buy" | "sell"; reasons: string[]; run_id: string | null; price: number; weight_before: number; weight_after: number } | null;
};
export type SimStrategy = { key: string; label: string; equity: number[]; weights: number[]; drawdown: number[]; trades?: SimTrade[]; periods?: SimPeriod[]; metrics: SimMetrics };
export type BacktestSibling = { id: string; name: string; variant: string; status: Backtest["status"]; finished: number; total: number; spent_usd: number; spent_cny: number; currency: string };
export type VariantCompare = {
  variants: (BacktestSibling & {
    views: Record<string, { ratings: Record<string, number>; levels: SimMetrics | null; rating_only: SimMetrics | null; buy_hold: number | null }>;
  })[];
};
export type SimPlacebo = { p5: number[]; p50: number[]; p95: number[]; sims: number; exhaustive: boolean; agent_percentile: number | null };
export type SimDecision = { date: string; rating: string | null; status: string; run_id: string | null; entry: number | null; stop: number | null; close: number | null; forward_return: number | null };
export type SimTicker = {
  ticker: string;
  dates: string[];
  close?: number[];
  decisions?: SimDecision[];
  strategies: SimStrategy[];
  placebo: SimPlacebo;
  sensitivity?: { key: string; label: string; metrics: SimMetrics }[];
  by_rating?: { rating: string; n: number; mean_forward_return: number; share_up: number; hit_rate: number | null }[];
  notes?: string[];
};
export type BacktestResults = {
  backtest_id: string;
  name: string;
  config: Backtest["config"];
  spent_usd: number;
  spent_cny: number;
  currency: string;
  tickers: SimTicker[];
  combined: SimTicker | null;
  siblings?: BacktestSibling[];
  assumptions: { cost_bps: number; fill: string; cash_return: number; hold_add: number; prices: string; placebo_sims: number; ma: number[]; risk_free: number };
};

/** What the form sends to create a backtest, and what it sends to price one first. */
export type BacktestCreate = {
  name: string;
  tickers: string[];
  start: string;
  end: string;
  sample?: number | null;
  analysts: string[];
  depth: number;
  deep_model: string;
  quick_model: string;
  provider: string;
  /** The budget in each currency. At least one of them has to be given. */
  budget_usd?: number | null;
  budget_cny?: number | null;
};
/** What a backtest would run, and what it would cost. Nothing is created to get it. */
export type BacktestPreview = {
  grid_size: number;
  dates: number;
  runs: number;
  /** The currency the provider bills in: the estimate that counts is the one in it. */
  currency: string;
  estimate_per_run_usd: number | null;
  estimate_total_usd: number | null;
  estimate_per_run_cny: number | null;
  estimate_total_cny: number | null;
};

export type FlowNode = { id: string; label: string; kind: "quick" | "deep" | "data" | "rule"; sub?: string };
export type FlowStage = { id: string; label: string; mode: string; nodes: FlowNode[] };
export type FlowSpec = { stages: FlowStage[]; edges: [string, string, string?][]; notes: string[] };
export type FrameworkAgent = { id: string; name: string; stage: string; role: string; reads: string[]; what: string; tools: string | null };
export type Framework = {
  id: string;
  name: string;
  org: string;
  version: string | null;
  status: "connected" | "planned";
  tagline: string;
  summary: string;
  links: { label: string; url: string }[];
  facts: { label: string; value: string; note?: string }[];
  flow: FlowSpec;
  agents: FrameworkAgent[];
  data: { source: string; used_for: string; point_in_time: string }[];
  evidence: { claim: string; source: string; note: string }[];
  runs: number;
};

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      message = typeof body.detail === "string" ? body.detail : Array.isArray(body.detail) ? body.detail.map((d: any) => d.msg).join("; ") : message;
    } catch {
      /* keep status text */
    }
    throw new Error(message);
  }
  return res.json() as Promise<T>;
}

export const api = {
  meta: () => fetch("/api/meta").then((r) => json<Meta>(r)),
  runs: () => fetch("/api/runs").then((r) => json<{ runs: Run[] }>(r)).then((d) => d.runs),
  allRuns: () => fetch("/api/runs?limit=100000").then((r) => json<{ runs: Run[] }>(r)).then((d) => d.runs),
  frameworks: () => fetch("/api/frameworks").then((r) => json<{ frameworks: Framework[] }>(r)).then((d) => d.frameworks),
  run: (id: string) => fetch(`/api/runs/${id}`).then((r) => json<Run>(r)),
  files: (id: string) => fetch(`/api/runs/${id}/files`).then((r) => json<{ files: RunFile[] }>(r)).then((d) => d.files),
  cancel: (id: string) => fetch(`/api/runs/${id}/cancel`, { method: "POST" }).then((r) => json<unknown>(r)),
  start: (body: { tickers: string[]; trade_date: string; analysts: string[]; depth: number; deep_model: string; quick_model: string; provider: string; engine?: string; strategy?: string | null; aihf_analysts?: string[] | null; aihf_model?: string; aihf_data?: string; vt_mode?: string }) =>
    fetch("/api/runs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) =>
      json<{ run_ids: string[] }>(r),
    ),
  vibeSessions: () => fetch("/api/vibe-trading/sessions").then((r) => json<{ home: string; exists: boolean; sessions: VibeSession[] }>(r)),
  vibeImport: (kind: "session" | "swarm", id: string) =>
    fetch("/api/vibe-trading/import", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kind, id }) }).then((r) =>
      json<{ run_id: string }>(r),
    ),
  search: (q: string) => fetch(`/api/search?q=${encodeURIComponent(q)}`).then((r) => json<SearchResult>(r)),
  settings: () => fetch("/api/settings").then((r) => json<DeskSettings>(r)),
  saveSettings: (body: { broker: BrokerId; ibkr?: IbkrConfig }) =>
    fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => json<DeskSettings>(r)),
  checkBroker: (body: { broker: BrokerId; ibkr?: IbkrConfig }) =>
    fetch("/api/broker/check", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => json<BrokerCheck>(r)),
  fileUrl: (id: string, path: string, download = false) => `/api/runs/${id}/files/${path}${download ? "?download=true" : ""}`,
  bundleUrl: (id: string) => `/api/runs/${id}/bundle.zip`,
  eventsUrl: (id: string) => `/api/runs/${id}/events`,
  backtests: () => fetch("/api/backtests").then((r) => json<{ backtests: Backtest[] }>(r)).then((d) => d.backtests),
  backtestResults: (id: string, costBps: number) => fetch(`/api/backtests/${id}/results?cost_bps=${costBps}`).then((r) => json<BacktestResults>(r)),
  backtestCompare: (id: string, costBps: number) => fetch(`/api/backtests/${id}/compare?cost_bps=${costBps}`).then((r) => json<VariantCompare>(r)),
  backtestAction: (id: string, action: "start" | "pause" | "cancel") => fetch(`/api/backtests/${id}/${action}`, { method: "POST" }).then((r) => json<Backtest>(r)),
  createBacktest: (body: BacktestCreate) =>
    fetch("/api/backtests", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) =>
      json<Backtest>(r),
    ),
  previewBacktest: (body: BacktestCreate) =>
    fetch("/api/backtests/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) =>
      json<BacktestPreview>(r),
    ),
};
