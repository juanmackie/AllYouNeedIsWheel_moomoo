# All You Need Is Wheel (Moomoo Edition)

A wheel desk for holdings decisions and capped cash allocation, powered by
[Moomoo OpenAPI](https://openapi.moomoo.com/moomoo-api-doc/en/intro/intro.html)
via local OpenD. One screen, one broker truth boundary, one ranked wheel
decision flow.

**The app is signals-only and structurally read-only.** It never places,
modifies, or cancels orders and never unlocks a trading context. Outputs are
manual copy-to-ticket suggestions for your broker UI.

## The one daily workflow

1. Start OpenD and log in, then launch the app.
2. Open the dashboard and check scan status (environment, read-only state,
   market state, coverage, quote freshness). Next actions summarizes live/staged/blocked tickets,
   optional cash, and HOLD/WAIT decisions. Unchanged tickets can still require attention; the summary
   never implies an all-clear. Check deadlines and review live, staged, or review-only ticket status before copying. Then review the ranked
   cash-secured put and covered-call signals, account capital, weekly premium, and open short
   options with exit-playbook verdicts. Section links move through the page in
   grouped Review and Explore links. Growth, Outcomes, and Watchlist are
   separate expandable areas.
   The active watchlist and scan provenance remain visible at the page foot.
   The Strategy lab section is separate: click **Run strategy scan** for the
   research condor/momentum/lotto lanes; it never runs during a wheel refresh
   and produces no copyable ticket.
   During refresh, check the current broker step and elapsed time; a long
   discovery call can stay on the same step. Restarting the app marks an
   interrupted attempt failed with retry guidance and retains saved results.
3. Choose a risk preset (Conservative / Balanced / Aggressive; **Balanced by
   default**; effective values are read-only). Each preset carries a growth
   objective (`target_account_multiple`; all presets target **5x**) that sets
   the account-size milestone in Growth. The saved selection also applies after
   an app restart.
4. Refresh before bed in the Australian evening. The closed-market scan fetches
   the freshest available last-session Moomoo chains and publishes a `planning`
   snapshot with the full CSP/covered-call shortlist, visible math, and stale-data
   labels. A completed `WheelRunSnapshot` is persisted atomically alongside one
   portfolio snapshot per run and inferred trade events when positions change.
5. Copy the staged explicit ticket, verify the live quote and event risk at the
   US open when practical, then place the limit order manually in Moomoo. Nothing
   in this app places, modifies, or cancels orders; the resting order may fill
   while you sleep.
6. When awake around the US session, refresh again for fresh Moomoo quotes. At
   the next Australian morning, review fills and open-position verdicts.

Saved signals and run status load immediately when the dashboard opens, while
account and position panels continue loading. Optional earnings/ex-dividend
updates get at most three seconds before the broker scan proceeds; unfinished
provider work stays limited to two workers, and missing or stale event context
keeps its existing warning rather than delaying the run.

## Data and actionability contract

- **Moomoo/OpenD is the only actionable source.** Account, cash, positions,
  quotes, and option chains must come from the broker. External data can
  explain gaps but can never create a pick.
- **The Strategy lab is research, not a wheel decision.** Its condor, momentum,
  and lotto rows come from the same Moomoo broker but never enter the immutable
  wheel snapshot, Next actions, the copy surface, or the execution ledger. The
  scan is explicit and bounded to the same Moomoo watchlist group as the wheel scan (five symbols per lane),
  and it deletes the source strategies' intraday order flow, dip-rebound entries,
  news catalysts, and monthly-close timing because the desk has no Moomoo
  evidence for them. Same-day expiries drop out of the condor and momentum
  lanes once the US session has closed. Each card also shows display-only
  option-chain context from the same Moomoo quotes (ATM IV, 25-delta skew,
  put/call open-interest ratio; selected-contract IV on momentum and lotto);
  missing evidence stays unknown and none of it changes lane ordering.
- The scan universe is the **complete canonical union** of the named Moomoo
  watchlist group + app-managed SQLite symbols (+ legacy config list),
  canonicalized and source-labelled. If the union cannot fit the OpenD quota
  and discovery budget, the run is **planning** with an explicit reason — it
  never silently truncates and claims a global top three. Option-contract
  codes are unsupported underlyings and leave the coverage denominator.
- Every refresh assesses every supported underlying, including at zero cash.
  Contract directories cover every expiry in the preset window, persist across
  restarts, and are reusable only on the same US market date. Discovery uses
  a separate 900-second budget; selected puts then receive fresh Moomoo quotes
  in batches of 400. Successful empty windows count as assessed. Unaffordable
  CSP picks remain visible review-only with zero contracts and copy blocked.
  Cash-fitting CSPs precede review-only CSPs; each group keeps capital-return
  ordering. Net broker cash is not reduced twice for put collateral.
- Failed refreshes, rejected refresh requests, unreachable run status, and
  quota-blocked CSP scans show a visible warning above the signals with the
  reason and recovery step. Previous completed results remain displayed;
  warnings clear on recovery. Complete closed-market planning previews do not
  trigger a failure warning.
- Each hard-gate-passing candidate is classified as `qualified` or `marginal`,
  then receives an event tier (`event_safe`, `event_not_applicable`,
  `earnings_before_expiry`, or `event_unknown`) as visible risk information.
  Ordering is executable return on deployed capital per day, then executable
  bid premium per day as a tie-break, then stable ticker/expiry/strike/option-type
  keys. Tiers and midpoint never influence that order.
- New cash-secured puts are research-only (visible, not copyable) when the
  underlying is a configured leveraged ETF (`leveraged_etf_tickers`) or a single
  stock whose earnings are not confirmed after expiry. Covered calls are not
  gated, and a held put can still roll into such a contract. See SCORING.md.
- Moomoo `update_time` is preserved verbatim and interpreted in
  `America/New_York`; UTC fetch time is carried separately. Missing/invalid/
  stale broker time blocks actionable candidates while the market is open.
  Midpoint is shown only as a non-guaranteed limit target.
- Complete market-closed results can stage tickets for manual review, even with
  a PLANNING label. Incomplete coverage and persisted fallback remain review-only.
  Last-session Moomoo quotes are explicitly not live; verify the live quote at
  market open before manual placement.
- Open-position roll verdicts and targets are manual roll tickets. Copying
  revalidates the exact current broker short quantity and direct executable
  bid/ask, requires a later expiry, a call strike not lower, and non-negative
  fresh net credit, and blocks on changed positions or stale open-session data.

## Interpreting returns and keeping history

Signal yield is gross bid premium per capital per day, not expected net profit
or a verified edge. The Account P&L panel is the account-level truth: cash from
every broker fill plus current broker marks, per underlying, including share
gains and losses after assignment. Outcomes measure supported realized option
legs after known fees; they exclude underlying P&L and unresolved lifecycles. Efficiency is shown
in basis points/day, not dollars/day. Growth keeps two measures apart:
account-size progress uses unadjusted NAV (deposits can look like growth), while
the flow-adjusted investment multiple removes dated deposits/withdrawals and is
unknown with a named gap when cash-flow coverage is short.

Financial evidence (fills, cash flows, portfolio snapshots, published runs and
trade links) now survives startup without age-based deletion. Caches and scan
operational diagnostics still expire. Keep the same configured database and
account and maintain private backups; this cannot recover already-pruned rows.
Outcome reads remain bounded (see API.md), not an all-time performance ledger.
See [the return investigation](docs/returns-investigation.md) for reproduced
defects, validation, and the evidence needed for a real performance evaluation.

## Architecture

```
moomoo servers <-> OpenD (127.0.0.1:11111)
                        |
                 query-only adapter (TrdMarket.NONE; readonly=False rejected)
                        |  one serialized connection + rate-limit boundary
        WheelRunner: RefreshAttempt -> resolve account -> portfolio once ->
                     engine (CSP/CC lanes) -> roll diagnostics ->
                     immutable WheelRunSnapshot -> one SQLite transaction ->
                     atomic publish
                        |  /api/run, /api/settings, /api/watchlist, /health
              Flask dashboard (Jinja + vanilla JS, loopback only)
```

Key pieces:

- `core/run_model.py` — immutable `WheelRunSnapshot` (run id, timestamps,
  env, opaque account identity, preset, market state, per-symbol broker fetch
  freshness, complete-union coverage, picks, rejections) and separate
  `RefreshAttempt` state. `/api/run` recomputes effective stale/tradeable state
  at read time without rewriting history; a failed attempt never relabels or
  erases the last successful snapshot.
- `core/wheel_runner.py` — one bounded background refresh worker; explicit
  account identity resolution (REAL requires a configured `account_id`;
  never "the first account").
- `core/presets.py` — versioned Conservative/Balanced/Aggressive presets,
  each carrying its `target_account_multiple` growth objective.
- `core/exit_playbook.py` — deterministic HOLD/TAKE_PROFIT/ROLL/CLOSE verdicts
  for open short options (profit-capture %, roll DTE window, delta breach,
  deep-ITM, earnings-in-window), surfaced on the Next Actions cards.
- `core/position_diff.py` + `core/portfolio_snapshot.py` — per-run portfolio
  snapshots and trade-event inference (entry/exit/roll/assignment) feeding the
  persisted journal and win-rate analytics.
- `core/growth_mode.py::growth_pace` — account-size milestone from persisted
  snapshots (baseline, target, progress); its unadjusted annualized pace, ETA
  and required premium/day are retired.
- `core/growth_accounting.py::flow_adjusted_growth` — flow-adjusted investment
  multiple from persisted NAV plus ingested broker cash flows; unknown with
  named gaps when cash-flow coverage is short.
- `db/portfolio_snapshots_repository.py` — one snapshot row per completed run;
  served by `GET /api/portfolio/history` (equity curve, pace, and investment payload).
- `core/broker_protocol.py` — the query-only surface; forbidden SDK members
  are enforced by tests and an AST/repository scan.
- `api/services/recommendations.py` — complete watchlist CSP/CC lanes,
  true-cash/share reservation gates, explicit quality/event tiers (display-only
  risk info), and deterministic executable return on deployed capital ranking
  with executable-bid premium velocity as the tie-break.
- `api/routes/` — `run`, `settings`, `watchlist`, `options`, `portfolio`,
  `earnings`, `strategies`, `source_policy`.

## Prerequisites

- **Windows local run (recommended for desktop)**: Windows 10/11, Python 3.10+ (CI and containers use 3.11) and [uv](https://docs.astral.sh/uv/), Node.js 20.19+ / 22.12+ (frontend tests only), Moomoo OpenD running and logged in locally.
- **TrueNAS / Linux container deployment**: Docker Compose with Tailscale sidecar and containerized OpenD — see [docs/truenas-deployment.md](docs/truenas-deployment.md) and [compose.yaml](compose.yaml).

## Quick start (TrueNAS / Linux container)

See [docs/truenas-deployment.md](docs/truenas-deployment.md) for the full TrueNAS Custom App + Tailscale Serve setup (`compose.yaml`, in-container OpenD 2FA persistence, read-only execution monitor on `:8443`, and webhook heartbeats).

## Quick start (Windows)

```powershell
# 1) Clone + install
uv sync --locked --all-groups
npm ci          # frontend tests only

# 2) Configure
copy connection.json.example connection.json   # set host/port/portfolio_env/account_id
copy .env.example .env

# 3) Run (one loopback process on :8000)
.\start_local.cmd     # or: .\start_local.ps1
```

The launcher health-checks `http://127.0.0.1:8000/health` and opens the
dashboard. For a REAL account view you must set `portfolio_env=REAL` and an
explicit `account_id` in `connection.json`; missing or ambiguous accounts
hard-fail with a clear message. Dashboard assets are served locally, so the
screen does not depend on a font/icon/Bootstrap CDN. Option-chain quota
defaults are conservative; tune them only after observing connection
diagnostics. Closed-market scans fetch broker last-session chains for the
Australian-evening review. Complete closed runs may stage tickets; persisted
fallback evidence stays planning and review-only.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `MOOMOO_OPEND_HOST` / `MOOMOO_OPEND_PORT` | `127.0.0.1` / `11111` | OpenD connection |
| `MOOMOO_SECURITY_FIRM` | `FUTUSECURITIES` | Broker region matching your Moomoo account (e.g. `FUTUAU`, `FUTUINC`, `FUTUSG`) |
| `MOOMOO_PORTFOLIO_ENV` | `SIMULATE` | `REAL` or `SIMULATE` (read-only view of the paper account) |
| `MOOMOO_ACCOUNT_ID` | — | Explicit account id; REQUIRED for REAL |
| `PORT` | `8000` | App port (`127.0.0.1` loopback by default) |
| `WHEEL_BIND_HOST` | `127.0.0.1` | Bind host (`0.0.0.0` fails closed without `WHEEL_AUTH_TOKEN`) |
| `WHEEL_AUTH_TOKEN` | — | HTTP Basic/Bearer secret required for non-loopback or `WHEEL_TRUSTED_HOSTS` access |
| `WHEEL_TRUSTED_HOSTS` | — | Comma-separated trusted `Host`/`Origin` names (e.g. `ayniwheel.your-tailnet.ts.net`) |
| `WHEEL_DB_PATH` | `options.db` | Override SQLite database path (e.g. `/data/options.db` in containers) |
| `WHEEL_LOG_DIR` | `logs` | Override the log directory (e.g. `/data/logs` in containers) |
| `CONNECTION_CONFIG` | `connection.json` | Config file |
| `WATCHLIST` | — | Legacy static tickers (merged as the `config` source) |
| `moomoo_watchlist_group` (in config) | `My Watchlist` | Named Moomoo group (merged as the `moomoo` source); set via `POST /api/settings/watchlist-group` or `connection.json` |
| `MOOMOO_CHAIN_RATE_LIMIT_MAX_REQUESTS` | `10` | Conservative option-chain requests per window |
| `MOOMOO_CHAIN_RATE_LIMIT_WINDOW_SEC` | `30` | Option-chain quota window in seconds |
| `MOOMOO_CHAIN_MIN_REQUEST_SPACING_SEC` | `3.0` | Minimum spacing between chain calls |
| `broker_history_start` (in config) | `2025-01-01` | Earliest date the fill and cash-flow backfill requests from OpenD |
| `leveraged_etf_tickers` (in config) | `SOXL, SOXS, MSTU, TSLL, CONL, ETHU` | Leveraged ETFs: combined cash-plan cap, and new CSPs are research-only |
| `wheel_preset` (in config/DB) | `balanced` | Selected risk preset; persisted via `/api/settings/preset` |

## Tests and quality gates

```bash
uv run ruff check . && uv run ruff format --check .
uv run python scripts/architecture.py check
uv run python scripts/ci_pytest.py tests/ -q    # os._exit avoids SDK thread-join hang
npm test --silent
bash verification/run.sh                        # repo verification control (see tests/README.md)
```

CI (`.github/workflows/ci.yml`) runs the lint/format, architecture, pytest,
and frontend gates on Windows plus the stack HTTP smoke
(`verification/stack_smoke.py`), browser E2E smoke, hygiene scans
(no order-capable runtime code, no tracked generated artifacts), and a
fresh-clone import smoke.

## Data, backup, and reset

- SQLite database: `options.db` (git-ignored; WAL mode). Watchlist symbols,
  selected preset, run snapshots, and refresh attempts persist there.
- Backup: stop the app, copy `options.db` (use the SQLite backup API for
  consistency), and store the copy outside the checkout.
- Reset: stop the app, back up first, delete `options.db`.

## Out of scope (removed in consolidation)

Directional long options and spreads as wheel decisions, LLM advisory,
social/catalyst scans, FRED/macro, TradingView dynamic screening, and
multi-worker web serving. The Strategy lab's condor, momentum, and lotto lanes are
research-only exceptions (never in the wheel snapshot or copy surface). Opt-in
automated execution (`execution/` + `run_execution.py` + `execution/monitor.py`)
and the TrueNAS/Tailscale Compose stack (`compose.yaml`, `docs/truenas-deployment.md`)
remain strictly isolated from the read-only web dashboard. The archived donor
`Moomoo Signal v2` and research repos `Swingtrade-Signals` / `PEAD Options`
are preserved read-only; see the migration ledger in `docs/migration-ledger.md`.

## Offline research

[ORACLE](docs/oracle.md) audits saved account evidence and compares simulated put strategies against cash, stock and SPY. It runs locally without broker access. Results never change production signals.
