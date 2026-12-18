<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. -->

# Core DOX

## Purpose

`core/` owns broker connection helpers, scoring primitives, option decision logic, risk/evidence gates, the wheel runner and its immutable run model, caches, logging, and shared pure utilities.

## Ownership

- Own business-critical trading logic that should not depend on Flask.
- Own reusable decision functions for Wheel strategy signals, scoring factors, Greeks, and evidence-gated advice.
- Own executable-bid capital-return and premium-velocity calculations plus quote-evidence gates; quality/event tiers classify risk, while ranking is capital return per day first with bid velocity as the tie-break. `scoring_factors.py` owns the pure shortlist `rank_key`, `candidate_field`, and CSP tail-risk gate helpers (research-only new puts without `event_safe` earnings) re-exported by `api/services/recommendation_ranking.py`; the event tier never changes `rank_key`.
- Own OpenD connection lifecycle helpers and shared runtime utilities. `MoomooConnection` additionally exposes the read-only deal/fee/cash-flow queries (`get_history_deals`, `get_order_fees`, `get_cash_flow`, plus `resolve_portfolio_identity` for account-scoped persistence); these remain query-only members of `broker_protocol.QUERY_SDK_MEMBERS`, which also allowlists `get_history_kl_quota` for the research tool `tools/replay_signals.py`.
- Own the growth cockpit pure logic: `exit_playbook` (HOLD/TAKE_PROFIT/ROLL/CLOSE verdicts, including the 2x loss stop and ex-dividend early-assignment rule for ITM short calls; `captured_profit_pct_for_short` is signed — negative is a loss — because a zero floor makes a stop unreachable), `position_diff` + `portfolio_snapshot` (per-run snapshots and trade-event inference), `sizing` (exposure/concentration arithmetic), `growth_mode.growth_pace` (account-size milestone only), `growth_accounting` (flow-adjusted investment multiple: chained Modified-Dietz after dated capital movements; unknown with named gaps when cash-flow coverage is short). All are pure and broker-free.
- Own decision identity and change data: `action_plan.build_next_actions` stamps each next action with a stable `action_id` (its subject: held contract, free share lot, odd lot, or `CASH`), a content-derived `revision`, and a `deadline`; `rank` is display order only. `run_changes.diff_actions` turns two published action lists into `new`/`changed`/`resolved`/`unchanged_count` so reordering alone reports nothing.
- Own `strategy_evidence.summarize_evidence`: a pure summariser of the offline replay report (verdict, sample size, after-cost outcome, limitations, age) with explicit `no_evidence` when no report exists. It is display-only and can never change a rank, gate, or published decision.
- Own `strategy_lab.py`: the pure research-lane math behind the dashboard's Strategy lab. It selects the nearest expiry in a declared DTE window, reproduces the source guide's 0.20-delta iron condor with executable bid/ask credit and one symmetric wing width, ranks short-dated momentum by gamma per premium dollar, and ranks far-OTM lottos by 52-week drawdown. It has no broker, database, Flask, or clock access; the caller supplies the market date and quoted rows. These lanes are research-only and never produce a copyable wheel ticket.
- Own `account_pnl.py`: the broker-truth account P&L read model (cash plus mark per underlying, reconciliation to broker positions, unknown-not-zero for unreconciled rows, income, and NAV change since the last capital movement). Pure and broker-free.
- Own pure broker-verified outcome attribution in `outcome_attribution.py`: combined per-recommendation net P&L (option premium P&L + underlying share P&L − fees), slippage/leakage, capital-days accounting, and the owner-efficiency summary (net P&L / capital-days, net dollars, open losses, drawdown). Missing cost basis ⇒ explicitly UNKNOWN (never fabricated); deposits/withdrawals never enter trading P&L; the capital-days denominator uses per-tranche arithmetic so partial closes and assignments cannot flatter results (rules documented in the module docstring).
- `wheel_campaign.py` owns pure holdings basis math from broker positions and account-scoped fills. It preserves Moomoo `avg_cost`, excludes open-leg credits from realized basis, and requires reconciled shares, current successful fill evidence, known counted fees, reconciled open short options, and explicit measured capability evidence before using adjusted basis. G1 capability defaults off; never infer worthless expiry while it is unmeasured.

## Local Contracts

- Keep `core` free of `api` and `db` imports entirely: api-layer composition is injected into `WheelRunner` as callables (see `api/services/roll_diagnostics.py`), and persistence is injected as a value or callable. `core.scan_ledger` stays pure; `db.scan_ledger_repository` owns its table I/O.
- Preserve live-trading safety assumptions and source-of-truth boundaries. Broker marks that are absent stay `None` (`get_portfolio`, `portfolio_snapshot`); a measured zero stays `0.0`. Account P&L treats a missing mark as unreconciled, never zero.
- Scoring changes must preserve or deliberately update the methodology documented in `SCORING.md`; midpoint is display-only and never a ranking basis.
- Connection logic must avoid leaking handles and should be safe under repeated route/service calls. `MoomooConnection.get_option_chain(..., force_refresh=True)` is the explicit seam for closed-market last-session reads; it must remain query-only.

## Work Guidance

- Prefer pure functions and small data transformations for scoring/risk logic.
- Keep thresholds, weights, and profile choices explicit and covered by regression tests.
- Decision helpers for read-only panels should prefer plain-English blockers/rationale and preserve the ability to surface research-only outcomes.
- CSP `max_contracts` is bounded by net broker cash, the preset cash budget, and remaining per-underlying exposure. It is distinct from the recommended quantity; buying power must not enlarge cash-secured capacity.
- Avoid import-time network calls, thread starts, or DB writes.
- Reuse `ticker_utils`, `rate_limiter`, and logging helpers instead of local one-off versions.
- `core/logging_config` owns both per-module handlers (`get_logger`, which stops propagation) and the root sink (`configure_root_logging`) for loggers that never configure their own handlers. `api.create_app` installs the sink so service/core records — scan `[TIMING]` lines, discovery and fill warnings, run publish/failure — reach `logs/api/` exactly once. Keep per-contract scoring detail at DEBUG; INFO is the operator-visible log.
- `core/moomoo_sdk_log` owns the SDK client-log directory. The SDK opens `%APPDATA%\com.moomoo.OpenD\Log\py_<date>.log` inside `import moomoo` and lets `PermissionError` escape, so a denied write killed every entry point at boot. Importing that module probes the directory and, only when the SDK cannot write there, points the SDK's `APPDATA`/`HOME` lookup at `logs/moomoo_sdk/`. Any module that imports `moomoo` must import `core.moomoo_sdk_log` first; `tests/test_import_side_effects.py` enforces the order.
- `MoomooConnection.get_option_contracts` discovers both option rights in inclusive ranges of at most 30 days through the chain limiter and gate. `OptionChainCache` reuses covered ranges only on the exact US market date; quote force-refresh never invalidates this metadata. `get_option_quotes` batches fresh snapshots at 400 codes and preserves broker timestamps. Core never persists directories; services supply SQLite read-through. A failed discovery stores the broker reason by code in `_contract_discovery_errors` for service diagnostics.
- `WheelRunner` persists discovery progress separately from its immutable published snapshot; snapshot `preflight` reports discovery-budget arithmetic independently of quote freshness.
- `WheelRunner.refresh` fails when the broker portfolio read fails (`portfolio_error` set on the refresh context); nothing is published or persisted from that zeroed context, and the last published snapshot is kept. A failed positions query fails `get_portfolio` (returns `None` with `last_error`); an OK empty positions frame remains a valid empty book.
- `WheelRunSnapshot` preserves recommendation-result `cash_available_for_csp`, `broker_buying_power`, and `cash_reserved_for_csp` for published-run display. Missing legacy fields stay `None`; measured zero remains zero.
- `recover_interrupted_refresh` runs only at explicit application startup. It fails persisted queued/refreshing attempts when no process-local worker owns the refresh lock, leaves published snapshots unchanged, and never infers failure from elapsed time alone. The app is single-process; do not reuse this process-local ownership check for a multi-worker deployment.
- `start_background_refresh` persists the accepted queued attempt before starting the worker. The worker continues that same attempt ID without writing a second queued row; if worker startup fails, the attempt is marked failed and the process-local lock is released.
- Cross-layer composition (e.g. roll diagnostics needing registered services) is injected as a provider callable at factory time (`api/__init__.py` → `WheelRunner(roll_diagnostics_provider=...)`); never import `api` from `core`.

## Verification

- Scoring/decision changes: run `pytest tests/test_wheel_decision.py tests/test_score_regression.py`.
- Connection changes: run `pytest tests/test_connection.py tests/test_import_side_effects.py`.
- Cache/rate-limit changes: run the matching focused tests such as `tests/test_rate_limiter.py`.
- Before adding or moving a module, update `docs/architecture/capabilities.json`, run `uv run python scripts/architecture.py docs`, then `uv run python scripts/architecture.py check`.
- Before significant edits: question requirements, delete duplication, then simplify; compatibility needs concrete consumer evidence. Structural readonly (`core/broker_protocol.py`) is non-negotiable. After edits, report changes, verification, assumptions, and risks; note any owning contracts intentionally unchanged.

## Child DOX Index

No child DOX files yet.

- `action_plan.py` owns deterministic holding/free-lot/odd-lot/cash next actions with manual open/close/roll text tickets. Snapshot schema 3 preserves defaulted `campaigns`, `roll_candidates`, `deployment_plan`, and `next_actions` sections. `wheel_campaign.py` owns pure reconciled premium/basis math with a fail-closed capability gate.
- The exit playbook supports LET_ASSIGN for profitable call assignment and defends threatened repair calls with a screened net-credit roll or close. Profit progress uses captured premium, never elapsed DTE. Preset v9 roll windows are 21/10/5 days.
- `sizing.deployment_plan` is the sole combined allocator: published CSP lane, one strike per ticker, 35% ticker/group caps, 10% reserve, rank-order sizing, and named skips for underwater share holdings.
