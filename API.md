# API Reference — All You Need Is Wheel (as built 2026-08-02)

Single-user loopback app. Read-only queries are the default; the state-changing
endpoints are signals-only (nothing places, modifies, or cancels an order) and
cover run control, settings, the app-managed watchlist, and earnings-gate
metadata:

- `POST /api/run/refresh` — start one bounded background refresh
- `POST /api/settings/preset` — persist the selected preset
- `POST /api/watchlist` / `DELETE /api/watchlist/<symbol>` — add/remove an app-managed symbol
- `POST /api/earnings/refresh` — update earnings-gate metadata

There is no order, unlock, or trading-password endpoint.

## Endpoints

### System
- `GET /health` — top-level `healthy`/`degraded` status plus database and OpenD dependency states
- `GET /api/system/opend-status` — OpenD probe

### Wheel run
- `GET /api/run` — latest refresh attempt plus immutable last-good snapshot; response recomputes effective `tradeable`, `effective_status`, and stale symbols at read time. Closed-market runs normally publish `planning` status but may stage tickets with complete coverage and direct broker evidence, subject to copy-time OpenD confirmation; incomplete coverage and persisted fallback remain review-only. The snapshot's optional `cash_available_for_csp`, `broker_buying_power`, and `cash_reserved_for_csp` preserve the scan's broker-derived capital for card calculations and the cash header; older snapshots without these fields report them unavailable. `watchlist_cash_fit` summarizes watchlist names with no affordable OTM CSP strike at current CSP cash and the maximum affordable strike; the dashboard uses it as a warning only. Recommendation cards omit the unused `iv_adjusted_return` and `remaining_gap_to_target` metrics; covered-call expected value is unavailable (`null`) until assignment-aware modeling exists.
- `snapshot.changes` — read-time diff against the previous published run for the same account: `new`, `changed` (each with `fields`/`labels`, e.g. verdict, quantity, price, deadline, blocking reason), `resolved`, `unchanged_count`, `previous_published_at`, or `first_publication`. Actions carry a stable `action_id` (the subject: contract, share lot, odd lot, or `CASH`), a content `revision`, and a `deadline`; rank is display order only, so reordering alone reports no change.
- `snapshot.evidence` — what the decision was computed from: `account_observation` (`run_id`, `captured_at`, `position_count`, `source`), `policy` (`preset` as `key@version`, `ranking`, quote age), `scan_coverage`, `decided_at`, `published_at`. Older snapshots without it return `{}` (unavailable, not fabricated).
- `GET /api/run/revision` — small polling token (`revision`, `run_id`, `published_at`, `status`, `attempt`). It changes on a new publication, a refresh attempt state/stage change, a 10% progress step, a new minute of read time while a run exists (read-time quote freshness can flip a view to stale with no publication), or a recorded taken link for the run on screen. The dashboard polls this and fetches `GET /api/run` only when it changes (no snapshot transfer while nothing moved).
- `GET /api/run/strategy-evidence` — read-only evidence behind the ranking in use, summarised from the offline walk-forward replay report (`_tmp/replay/report.json`). Returns `status` (`available` / `no_evidence`), `ranking` (always `capital_velocity_per_day`), `verdict`, simulated after-cost `outcome` (excess per capital-day, 90% interval, cohorts/trades, vs pool/pool-all/SPY), `sample`, `age_days`, and `reasons` when absent. Offline analysis only: it never changes a rank, a gate, or a published decision.
- `POST /api/run/refresh` — start one background refresh (202; 409 if running); failed attempts never overwrite the last-good snapshot
- `GET /api/run/link-suggestions` — read-only: unlinked recent short fills that match a published pick (same ticker and side, within the suggestion window), from local SQLite. Records nothing; each suggestion is confirmed through `POST /api/run/taken`.
- `POST /api/run/taken` — validate and persist an owner-confirmed recommendation/trade link for a published run; never places or modifies an order.

A quota-infeasible CSP lane retains covered-call diagnostics in the published
planning snapshot. Its `rejected` list includes `scan_infeasible`, coverage stays
incomplete, and every signal is review-only. CSP feasibility charges uncached contract-directory ranges against a separate
900-second discovery budget, independently of quote freshness and free cash.
`GET /api/run` snapshot `active_watchlist.tickers[].status` is `scanned`, `error`, `skipped`, or a named discovery skip: `skipped_leveraged_etf` (non-held leveraged/inverse ETF; new puts are research-only) and `skipped_unaffordable` (non-held, no strike in the OTM window fits free CSP cash; not applied at zero cash). A named skip counts toward coverage and spends no chain call. Snapshot `preflight` includes `chain_calls`, `chain_symbol_count`,
`ranges_per_symbol`, `estimated_scan_sec`, `discovery_budget_sec`, quota/spacing
configuration, feasibility, and estimated capacity. `freshness_window_sec` is
retired. `RefreshAttempt.stage="discover"` reports discovery progress.
Attempt `progress` is a stage-weight estimate, not a precise completion
percentage; the dashboard displays the stage and elapsed time instead.
Explicit application startup marks a persisted queued/refreshing attempt
failed when no process-local refresh worker owns it. This recovery preserves
the last-good snapshot and reports an interruption reason for manual retry.
Unaffordable names appear in `watchlist_cash_fit`, but still get discovery and
scoring; their published picks have zero contracts and review-only eligibility.
Successful empty contract windows count as assessed (`no_contracts_in_window`).
A symbol with no broker evidence after one retry appears in `rejected` with
reason code `broker_data_unavailable`; the coverage reason names the missing
symbols. A covered-call holding whose option data cannot be read appears in
`rejected` with the same reason code and `signal_type` `covered_call`.
Option-contract watchlist entries are listed as unsupported and excluded from
the underlying coverage total.

### Strategy lab (research)
- `POST /api/strategies/scan` — explicit, bounded scan for the three research lanes: 0-3 DTE index/ETF iron condors (`condor`), 0-2 DTE momentum gamma (`momentum_gamma`), and 3-10 DTE far-OTM lottos (`lotto`). Query-only to Moomoo; discovered contract ranges persist through the shared read-through directory cache with the same 7-day retention as wheel scans. Rate-limited to 4/min. It reads only Moomoo prices, security types, contract directories, and option quotes for the signed-in watchlist group, with at most five symbols and three signals per lane. Same-day (0-DTE) expiries are excluded from the condor and momentum lanes once the US session has closed. Crossed markets (ask below bid) are dropped as broker junk. `no_signal_reason` claims a universe property only when every watchlist symbol was measured and rejected by that lane's own gate; a blocked scan or a data failure gets a pointer to the section status or the skipped list. Returns `success`, `research_only: true`, `source: "moomoo"`, `session`, `universe` (group name/status/explanation/count), `strategies[]` (`key`, `scanned`, `signals[]`, `more_count`, `skipped[]` with `ticker`/`reason_code`/`reason`, `no_signal_reason`), and `diagnostics[]`. Condor signals carry four legs, one symmetric wing width, executable credit, maximum loss, return on risk/day, settlement, and display-only `chain_context` (`put_call_oi_ratio`, `skew_pts` as put minus call in vol points, and `atm_iv` as a decimal mean of the nearest quoted put/call IVs) computed from the same Moomoo expiry quotes; momentum signals carry direction, session change, strike, ask, cost, delta, gamma per premium dollar, implied volatility, and breakeven; lotto signals carry 52-week drawdown/range position, the cheapest qualifying call, delta, implied volatility, and breakeven. Missing chain-context or IV evidence is `null`, never zero; none of it gates or reorders a signal. Nothing here enters `/api/run`, the copy-check route, a taken link, the snapshot, or the execution ledger; this endpoint has no copy or order surface. Internal failures return a sanitized `503` with `error_code: "strategy_scan_failed"`.

### Settings
- `GET /api/settings` — presets, active key, effective read-only values
- `POST /api/settings/preset` — persist `{preset: conservative|balanced|aggressive}`; service startup uses a valid saved selection before the configured default
- `POST /api/settings/watchlist-group` — persist `{group}` as the Moomoo watchlist group the scan reads

### Watchlist
- `GET /api/watchlist` — sources (moomoo/app/config), canonical union, origins
- `POST /api/watchlist` — add app-managed symbol `{symbol}`
- `DELETE /api/watchlist/<symbol>` — remove app-managed symbol

### Options / research
- `GET /api/options/connection-status` — query-only OpenD/Moomoo connection status
- `GET /api/options/analytics/lifecycle` — inferred trade-lifecycle journal counts. Shortlist cards are served only by `/api/run`; there is no parallel recommendation cache endpoint.
- `GET /api/options/analytics/outcomes` — broker-verified outcome journal (local SQLite; no OpenD gate). Joins published recommendation signals to ingested option fills: quoted vs. filled credit, slippage, net-of-fee outcomes (unknown fees ⇒ unknown outcome), capital-days, `owner_efficiency` (measured net dollars / capital-dollar-days of measured records, null when unknown; a decimal daily rate displayed as basis points/day, not $/day), and groups by preset / DTE bucket / ticker / event tier (display-only). Also returns `link_suggestions` for short fills sharing ticker and option type within 7 days after a preceding published run, with one best match per short fill; these are suggestions only and persist only after owner confirmation through `POST /api/run/taken`. `dte_comparisons` compares matching 21–45 DTE owner fills with candidates retained in that run's saved shortlist; comparisons with no retained alternative are omitted. This is comparison-only, never fetches extra chains, and is not a full-chain ranking. Filter params: `ticker`, `preset`, `event_tier`, `dte_bucket`, `limit`. This is not lifetime portfolio performance: the default reads the latest 500 published runs and up to 5,000 fills per security type; `limit` only changes the run window (1–2,000).
- `POST /api/options/analytics/outcomes/ingest?days=90&cash_flow_days=7` — query-only pull of broker fills, order fees, and cash movements from OpenD (OpenD-gated, 6/min). `days` is 1–3,650; the pull is split into 90-day windows that overlap by one day, because one broker deal query covers at most 90 days. `cash_flow_days` is 0–30 and is paced below the broker quota of 20 cash-flow queries per 30 seconds, so a large value can take up to about 30 seconds. `ok` is false when any clearing date fails. Ingestion only ever reads; nothing is placed, modified, or cancelled.
- `GET /api/options/analytics/pnl` — broker-truth account P&L (local SQLite; no OpenD gate). Per underlying: `option_pnl` (option cash plus open option marks), `share_pnl` (share cash plus share marks), known `fees`, `net_pnl`, `status` (`reconciled`, `partial_history` when shares predate the fill history and are valued at broker cost basis, or `unreconciled`), and `notes`. A `partial_history` row with a window share sale is `unreconciled`, because the sold shares may have been old lots. A row with unknown fees keeps a numeric `net_pnl` (net excludes the unknown fees), `fees_unknown` gives the count, and `notes` says so. Contracts reconcile to the latest snapshot positions by strict quantity equality; an `unreconciled` row has `null` P&L (unknown, never zero) and is excluded from `totals`. Also `income` (interest and dividends by currency; `usd_total`; `unclassified` flow types, which are not counted), `capital_movements` (deposits/withdrawals, excluded from P&L), `nav_since_last_capital_movement` (`null` when any capital movement has no date; `verified` only when cash-flow coverage spans the window; `null` after a capital movement with no date), `as_of` (positions snapshot time), `history_from`, `fill_coverage`, and `cash_flow_coverage`.

### Portfolio / positions
- `GET /api/portfolio/` — portfolio summary (broker truth)
- `GET /api/portfolio/weekly-income`
- `GET /api/portfolio/history` — persisted portfolio snapshot history (one per completed run) plus two separate growth measures. `pace` is the ACCOUNT-SIZE milestone from `core.growth_mode.growth_pace` (baseline, target, progress); its unadjusted `annualized_pace`, `eta_days`, `required_premium_per_day` and `on_track` are retired and returned as `null` with `retired_reason`. `investment` is flow-adjusted performance from `core.growth_accounting.flow_adjusted_growth` (chained Modified-Dietz over persisted NAV plus ingested broker cash flows): `status` (`measured` / `unknown` / `insufficient` / `no_data`), `investment_multiple`, `investment_return_pct`, `window`, `balance_change`, `contributed` (`complete` false when coverage is short), `unexplained_change`, `gaps` (named reasons such as `cash_flow_coverage_incomplete`, `undated_capital_movement`, `unparseable_capital_movement_amount`, `unsupported_currency`), `since_last_capital_movement`, and `coverage`. A deposit cannot raise the multiple; missing cash-flow coverage returns unknown with a named gap instead of an unadjusted ratio. `goal` summarises target multiple, baseline, and whether performance was measured.

### Earnings calendar (risk metadata for the earnings gate)
- `GET /api/earnings/status`
- `POST /api/earnings/refresh` — refresh the earnings calendar

## Retired endpoints (removed 2026-08-02)

`/api/options/catalyst-watch`, `/api/options/vix-regime`,
`/api/earnings/vol-signals`, `/api/risk/*`, `/api/signals/*`, `/api/macro/*`,
`/api/llm/*`, `/api/options/prefilled-close`. See docs/migration-ledger.md.


## Wheel desk snapshot and manual tickets (schema 3)

`GET /api/run` includes defaulted `campaigns`, `roll_candidates`,
`deployment_plan` (lines, skipped reasons, total_cash, total_credit, reserve_cash,
cash_left, capital_weighted_return_per_day), and `next_actions`. Old snapshots
load with empty sections. Actions carry holding state, verdict, reasons,
optional manual ticket legs, follow-up, campaign, and read-time eligibility.
The retired `capital_recovery` field is no longer produced (saved snapshots may
still carry it and are not read for it); the screen uses campaign records.
Held-leg actions also carry a display-only `position` object (quantity, entry
credit, mark, delta, DTE, OTM %, roll pressure, days to earnings) as of that
refresh; it is never part of the action revision. Presets are v10; settings
still expose one tunable.

`GET /api/run/copy-check` adds `kind=open|close|roll` (default open).
All kinds send run_id,ticker,option_type,expiration,strike. Close also sends the
exact held quantity. Roll's contract fields identify the target and additionally
send close_expiration,close_strike,quantity. Responses retain mode, reasons,
matched_run,matched_contract,contract; rolls add close_contract and net_credit
in dollars per share. Close and roll query the current broker short position
and direct executable bid/ask, reject stale open-session quotes/changed quantity,
and never execute an order. Cash-plan copying checks every line separately.

Fill history remains manually ingestible while G1 is unmeasured. Missing fees
produce unknown outcomes and block adjusted basis; they do not invalidate
successfully ingested deal history. Outcome suggestions use preceding runs and
one best match per fill; empty DTE comparisons are omitted. Financial evidence
(fills, cash flows, portfolio snapshots, published runs, and trade events) is
retained across startup without an age cutoff; caches and operational diagnostics
still expire. Growth baselines persist per account, and invalid NAV samples are
excluded. Growth pace uses unadjusted NAV: it does not remove
deposits/withdrawals and is not a strategy return. Retention does not recover
already-deleted history or remove the outcome API's read-window limits.
