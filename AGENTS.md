# AllYouNeedIsWheel_moomoo agent contract

## Operating Standard

- Apply the global `AGENTS.md` operating standard supplied by the agent environment.
- This file is the nearest-owning contract. It refines the parent policy with repository-specific facts and cannot weaken a mandatory parent rule; conflicts resolve to the parent.
- Walk from the repository root to each target path and read every `AGENTS.md` along the way (see Child contracts). When a change alters purpose, ownership, contracts, workflows, verification, or durable structure, update the closest owning `AGENTS.md`.

## Scope and Ownership

AllYouNeedIsWheel is a wheel desk: it publishes ordered next actions for broker holdings, one capped cash allocation, and the top 3 cash-secured put and covered-call opportunities ranked by executable return on deployed capital per day, via local Moomoo OpenD. Signals-only: it never places, modifies, or cancels orders; outputs are manual copy-to-ticket suggestions. The scan universe is the watchlist union, never a broad market scan.

- `app.py` — Flask application factory, config load, SQLite data layer, one-screen dashboard, redirects for retired /portfolio and /options paths. Explicit application startup recovers persisted active refresh attempts when no process-local worker owns them, preserving published snapshots. Runtime services start only via explicit entry points (`run_api.py`, `python app.py`); importing never opens the DB or starts threads.
- `config.py` — application defaults and environment overrides, including the wheel risk preset default.
- `api/` — route blueprints and service orchestration (run, settings, watchlist, options, portfolio, earnings, source policy, strategy lab); `api/services/recommendation_ranking.py` exposes shortlist ordering, backed by pure ranking and CSP gate helpers in `core/scoring_factors.py`.
- `core/strategy_lab.py` + `api/services/strategy_lab_service.py` + `api/routes/strategies.py` — on-demand research lanes for the r/optionstrading guide: 0-3 DTE index/ETF iron condors, 0-2 DTE momentum gamma, and 3-10 DTE far-OTM lottos. Pure selection math lives in `core`; the service reads Moomoo prices/types/chains; `POST /api/strategies/scan` is the only entry point. Bounded to five symbols per lane, top three signals per lane, and the same signed-in Moomoo watchlist group as the wheel scan. Query-only to the broker; discovered contract ranges persist through the shared directory cache (7-day retention), as in the wheel scan. Same-day expiries drop out of the condor and momentum lanes once the session has closed. Display-only chain context (put/call OI ratio, 25-delta skew, near-spot IV) and selected-contract IV come from the same Moomoo quotes and never gate or reorder signals. Intraday order flow, the guide's dip-rebound entry, news/rumour catalysts, and monthly-close timing are deliberately unmodelled (no Moomoo evidence), and nothing in this lane is copyable.
- `core/` — trading, scoring, connection, cache, wheel runner, immutable run model, presets, exit playbook, growth math, decision logic.
- `db/` — SQLite schema, migrations, pooling, repositories.
- `frontend/` — Jinja templates, CSS, static assets, browser JS for the one-screen dashboard.
- `execution/` + `run_execution.py` — isolated, opt-in automated wheel execution capability (`execution/ledger.py`, `execution/broker.py`, `execution/probe.py`, `execution/engine.py`, `execution/daemon.py`, `execution/monitor.py`). Completely isolated from the read-only Flask web app and scanner (`api/`, `core/`, `db/` never import `execution/`). Defaults safely to `SIMULATE`, `dry_run=True`, `exits_only`, and US RTH; `execution/broker.py` is the sole module allowed to call Moomoo order/unlock SDK members. `execution/monitor.py` provides a read-only `/health`, `/api/status`, and monitor dashboard UI over the ledger, daemon heartbeat, OpenD TCP probe, and `logs/moomoo`.
- `docs/architecture/README.md` + `docs/architecture/capabilities.json` — the capability map and architectural rules. `scripts/architecture.py` makes them executable (boundary direction, module/function budgets, coverage, and test-impact mapping).
- `tests/` — Python, frontend, fixture, and e2e verification.
- `tools/probe_option_chain_cost.py` — manual query-only Step-0 capability gate for ranged contract discovery and 400-code option snapshots; no scan redesign proceeds until its closed-market measurements pass.
- `tools/oracle.py`, `tools/oracle_shadow.py` and `tools/oracle_archive.py` — offline scoped evidence audit, local experiment registration, simulated CSP portfolios and optional broker cache preservation. Reports stay private under `_tmp/oracle/`. Imports stay free of application logging and SDK profile bootstrap. No promotion, execution or scanner inputs. See `docs/oracle.md`.
- `tools/replay_signals.py` — manual walk-forward replay of persisted CSP signals (hold to expiry, broker-calibrated fees, slippage grid, pool/stock/SPY/cash baselines, predeclared verdict). Reads `options.db` read-only and Moomoo daily candles (query-only); private output goes to `_tmp/replay/`.
- `tools/replay_wheel.py` — pure, simulated one-contract CSP → assignment → captured covered-call paths for the replay report. Uses account-scoped published Moomoo evidence, records unknown/open paths, and leaves the CSP verdict and runtime decisions unchanged. See `tests/README.md` for assumptions and verification.
- `tools/verify_returns.py` — manual query-only reconciliation of the dashboard's return figures against raw broker deals, order fees, positions, NAV, and cash flows. It recomputes P&L independently; private output goes to `_tmp/verify/`.
- `.github/` — GitHub Actions workflows.
- `core/scheduler.py` and out-of-scope features (LLM, macro, catalyst, dynamic screening) were removed in the 2026-08-02 consolidation; long options and spreads remain out of scope as wheel decisions, with research-only condor, momentum, and lotto lanes in `core/strategy_lab.py`. See `docs/migration-ledger.md`.
- `Dockerfile`, `compose.yaml`, `docker/opend/`, `docker/tailscale/serve.json`, and `docs/truenas-deployment.md` — TrueNAS Linux container stack (`tailscale` Serve sidecar + shared-loopback `opend` + `web` + `exec-daemon` + `monitor`), while preserving Windows loopback single-process local runs.
- `README.md`, `API.md`, `SCORING.md`, `CHANGELOG.md`, and `docs/intent/application-purpose.md` are durable human docs; update only when their public contracts or user-facing behavior change.

## Constraints

- Signals-only web dashboard and scanner: `api/`, `core/`, `db/`, `frontend/`, `app.py`, `config.py`, `run_api.py`, and `tools/` remain structurally read-only (`core/broker_protocol.py` forbids unlock/order/cancel/modify members; `readonly=False` is rejected; `tests/test_no_execution_surface.py` enforces both the read-only runtime boundary and that all order/unlock SDK calls stay confined solely to `execution/broker.py`).
- Opt-in isolated execution (`execution/` + `run_execution.py`, owner-authorized 2026-11-28): defaults to `SIMULATE`, `dry_run=True`, `exits_only`, and US RTH; `REAL` requires explicit dual opt-in (`--realmoney --confirm-real`), explicit `MOOMOO_ACCOUNT_ID`, and a runtime trade PIN via `MOOMOO_TRADE_PIN_FILE` or interactive `getpass` (never stored in config/DB/logs/CLI args). Hard risk caps, idempotent SQLite order ledger, strict legged/combo roll safety, and a persistent kill switch are enforced in code. Human security review and `SIMULATE` soak (`python -m execution.probe` + `SIMULATE` `--live-submit`) are required before enabling `REAL`.
- Moomoo/OpenD is the sole source of truth for portfolio, positions, account capital, option chains, and tradeable broker data. Never introduce mock, fake, or simulated portfolio data into production behavior. Moomoo-only actionability: external data may diagnose but never create a pick; complete-union coverage and fresh Moomoo quotes gate copy actions, and stale broker time blocks actionable candidates while the market is open. Runs that cannot fit the OpenD quota are labeled `planning` — never silently truncated.
- Shortlist ordering after hard gates is descending executable return on deployed capital per day (`capital_velocity_per_day`), then descending executable-bid premium per day as tie-break, then canonical ticker, expiration, strike, option type (see `rank_key` and SCORING.md "Authoritative order of precedence"). Quality tier, midpoint, and composite score are display-only and never gate or influence ordering. CSP tail-risk gate (owner decision 2026-10-23): a new cash-secured put is research-only when its underlying is in `leveraged_etf_tickers` or it is a single stock without `event_safe` earnings; `rank_key` is unchanged, and a held position may still roll into a gated contract (`risk_gate`).
- Strategy-lab signals are research-only. They never enter a `WheelRunSnapshot`, `next_actions`, the copy/ticket surface, or the execution ledger; the scan runs only on an explicit `POST /api/strategies/scan` (never during a wheel refresh) and uses only Moomoo price, security-type, contract-directory, and option-quote reads. Named skip reasons cover every watchlist symbol that produced no signal. Chain context (`put_call_oi_ratio`, `skew_pts`, `atm_iv`) is display-only and missing evidence stays `null`.
- Covered calls use reconciled premium-adjusted basis only with successful current-refresh fill evidence, known counted fees, explained lots/open shorts, and measured broker-history capability; otherwise use Moomoo average cost with named reasons; when no positive cost basis is available the covered call is blocked (`basis_unavailable`) and cannot be copied. Repair calls require delta at most 0.20 and `event_safe` earnings: a fresh, successful earnings date after expiry (broker ETF/index exempt). No-loss calls take precedence per holding without changing rank order. Fills are pulled on every refresh (query-only, owner decision 2026-10-17), with a one-time backfill from `broker_history_start` in 90-day query windows; cash flows refresh in a budgeted slice on each refresh. Account P&L (`core/account_pnl.py`) is cash plus broker marks, reconciled to positions; unreconciled rows are unknown, never zero. Expiry inference and premium-adjusted basis remain disabled while G1 is unmeasured (docs/broker-history-capability.md).
- Keep the immutable run contract: one persisted `WheelRunSnapshot` per refresh, published atomically; refresh attempts are separate and never relabel old data.
- Presets are versioned and immutable; effective values are read-only in the UI.
- Import direction is acyclic and enforced by `scripts/architecture.py`: `core` must not depend on `api` or `db`; `db` may depend on `core` but not `api`; `api.services` may depend on `core` and `db` but never on the `api` package root or `api.routes`; `api.routes` call services rather than duplicating business logic. Persistence and composition enter `core` as injected callables or values. Use existing service factories and route patterns; no global runtime state.
- Keep expensive broker and market-data calls behind the existing cache, rate-limit, and source-policy mechanisms.
- Prefer deterministic pure helpers for scoring, risk, and formatting so tests run without broker connectivity. Preserve Windows local-run ergonomics (OpenD on Windows, loopback-only).
- Never commit secrets, `.env` files, broker credentials, local databases, logs, caches, virtualenvs, generated bytecode, `plan.md`, or `.pi-subagents/`.
- No push, deploy, publish, merge, or destructive actions without explicit authorization. For auth/payment/trust-boundary changes, state that human security review is required. Security controls must be enforced by implementation, not guidance alone.

## Verification

- `.venv` is the canonical local Python environment, created and used through `start_local.ps1` via `uv sync --locked --all-groups`; `uv.lock` is the dependency source of truth. Remove any stale top-level `venv/` directory — it is git-ignored and can hide dependency drift.
- Python lint/format: `uv run ruff check .` and `uv run ruff format --check .`
- Architecture contract: `uv run python scripts/architecture.py check`; test impact: `uv run python scripts/architecture.py impact` (or `--base HEAD^1`).
- Python tests: `uv run python scripts/ci_pytest.py tests/ -q` (or `pytest tests/` directly).
- Frontend unit tests: `npm test` (vitest run).
- E2E smoke: `npm run test:e2e` (Playwright; needs the app on 127.0.0.1:8000 and `npx playwright install chromium`; asserts dashboard scaffolds, the read-only signal, and no execution-capable controls).
- Stack HTTP smoke: `uv run python verification/stack_smoke.py` starts `run_api.py` and `python -m execution.monitor` on loopback with temporary state and a stand-in OpenD listener, then proves the health/trust/auth contract over real HTTP (no SDK, OpenD, or Docker needed). Run it before a TrueNAS trial and after deploying.
- Repo verification control: `bash verification/run.sh` drives the real app through the e2e fixture server for the account-observation, change-view, polling-token, and fail-closed refresh contracts (see `verification/features/README.md`); it must be green before review, handoff, or completion. Override the port with `VERIFY_PORT=NNNN`.
- Strategy lab: `uv run python scripts/ci_pytest.py tests/test_strategy_lab.py tests/test_routes_strategies.py -q`; `npm test -- tests/frontend/strategy-lab.test.js`; `PATH=... npx playwright test tests/e2e/strategy-lab.spec.js` (fixture server).
- Run the narrowest relevant pytest/Vitest file first, then broaden when touching shared contracts.
- Manual UI/OpenD smoke steps are documented in `tests/README.md`; exercise them for dashboard and OpenD-state changes. Unit tests require no live OpenD.

## Known gaps

- Review item S03 is now RESOLVED on both halves: the ranking half by owner
decision (capital-return-first ordering in `core/scoring_factors.py`, re-exported by `api/services/recommendation_ranking.py`),
and the actionability/state-table half by implementation (read-time
session/coverage resolution in `core/run_model.py`, live/staged/review_only
signal modes, and copy revalidation at `api/routes/run.py::evaluate_copy_check`,
matched by the state/action table in `SCORING.md`). No code-level gap remains
open; the only unexercised surface is the owner-run live Windows/OpenD
acceptance runbook (`docs/acceptance-runbook.md`).

## Child contracts

These refine this file and cannot weaken the global operating standard:

- `.github/AGENTS.md`
- `api/AGENTS.md`
- `core/AGENTS.md`
- `db/AGENTS.md`
- `frontend/AGENTS.md`
- `tests/AGENTS.md`
