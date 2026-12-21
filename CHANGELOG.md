# Changelog

## Unreleased — Signal Desk dashboard visual system

Changed: the dashboard is restyled as **Signal Desk**, a neo-brutalist
instrument panel. Bone paper and hard ink in light mode, near-black and
phosphor ink in dark, one ultramarine accent for active state, rank, focus and
key figures. Zero radius, 2px structural rules, hard offset shadows, solid
fills only (no gradients or blurred shadows). Terminal green remains reserved
for the single live OpenD dot. Section slabs (scan status, next actions,
shortlist, strategy lab, account, disclosures, provenance) now share one
header and border treatment; tables use inverted header rows; the run strip
collapses to a two-column instrument grid on phones. The generic staggered
scroll-reveal was removed so content never animates in as decoration. The
favicon and the frontend CSS/template contracts were updated to match.

## Unreleased — Review-sweep correctness and safety fixes

Fixed:
- The compact dashboard summarizes published decisions and optional cash. HOLD and WAIT totals include idle cash. Blocked tickets omit unchanged badges, and only a confirmed closed session names the next US open.
- Outcome `slippage_dollars` now reports per-contract totals (no second ×100 multiplier); earnings refreshes merge partial dates instead of erasing the other date and report failed saves as failures; held short-put underlyings remain in watchlist discovery for defend rolls; a preset switch during a scan defers to the next scan without overriding a later idle switch.
- Covered calls with a missing or non-positive cost basis are blocked (`basis_unavailable`) and cannot be copied; missing broker marks stay `None` (unknown/unreconciled, never `$0`); zero average cost is not a known campaign basis; dotted class shares (`BRK.B`/`BRK-B`) work through fills, snapshots, campaigns, security-type lookups, and execution option codes; `quote_is_stale` treats future broker timestamps as stale.
- Persisted resolved portfolio identity aligns reads with writes when `account_id` is unset; fill and cash-flow uniqueness is scoped per account (schema v14 migration) with identity-scoped fee updates; `--kill`/`--unkill` supports explicit `--all-envs` while preserving the resolved-scope default; dry-run execution rows are tagged, excluded from reconciliation and daily caps, and do not block live intents; `--once` takes the single-instance lock and exits non-zero on error/killed/halted; the monitor opens the ledger read-only and redacts intent-key account segments; the probe never cancels unrelated orders; auth header compares are byte-safe in the API and monitor.
- Tools `replay_wheel` accepts production broker/persisted-broker labels; `verify_returns` uses live marks even without a stored snapshot; the SQLite pool busy timeout is 10s; the e2e fixture clears ambient config overrides and fails closed outside its temp DB; frontend lane tests and API error sanitization are updated.

## Unreleased — Smaller desk, faster scan, explicit exit discipline

Added: a research **Strategy lab** between the wheel shortlist and Account. Three
on-demand lanes reproduce the r/optionstrading guide without external data:
0-3 DTE index/ETF iron condors near 0.20 delta (`POST /api/strategies/scan`), 0-2
DTE momentum gamma confirmed by a 1% session move, and 3-10 DTE far-OTM
lottos on underlyings at least 25% below their 52-week high (or within 15% of
their 52-week low). The scan is explicit
(never part of a wheel refresh), reads only Moomoo prices, security types,
contract directories, and option quotes (query-only to the broker; discovered
ranges persist in the shared directory cache with the same 7-day retention as
wheel scans), is bounded to five symbols and three signals per lane, and
returns a named skip reason for every watchlist symbol without a signal.
Same-day expiries drop out of the condor and momentum lanes once the session
has closed, and crossed markets (ask below bid) are dropped as broker junk. It writes no snapshot, ticket, or ledger row, and the section
has no copy or order control. The source strategies' intraday order flow, the guide's dip-rebound entry,
news catalysts, and monthly-close timing are deleted rather than simulated
because the desk has no Moomoo evidence for them. The condor lane reproduces the guide's
published SPX example exactly ($318.75 credit → $1,275 for four contracts).

Deleted (no consumer, or proven not to inform a trade; recover from git history):
the Monte Carlo NAV projection (`/api/portfolio/projection`, `core/monte_carlo.py`
and the fan chart); Section 09 "Options table" and its routes (`/api/options/otm`,
`/expirations`, `/stock-price`, `/screening-config`, `/watchlist-tickers`,
`/cash-status`); the live position re-scoring route `/api/portfolio/roll-pressure`,
the ghost `/api/portfolio/alerts` and `/api/portfolio/positions` fetches, the
scan-ledger route/table writers (`/api/ledger/*`, `core/scan_ledger.py`; the SQLite
table stays and is still purged by retention), `/api/options/analytics/leakage`,
four unused earnings routes, the superseded `capital_recovery` snapshot section
(saved snapshots still load), dead cash-panel and positions-table browser code, the
unreachable `ROTATE` verdict, `estimate_target_gap`, and always-empty
`growth_mode` config reads.

Deleted (dead-code pass, no callers): the second dependency list
`requirements.txt` and its CI drift check (`uv.lock` is the only source of truth);
the duplicate IV purge path (`purge_old_data` / `purge_old_iv_data`; retention
already prunes `iv_history`); the unused option-chain snapshot reads, sweeps and
stats on the database facade and repository; and uncalled helpers
(`build_portfolio_context`, `Config.save_to_file`, `WheelDecision.has_blocker` /
`has_warnings`, `iv_environment_multiplier`, the never-set `TickerCache`
failed-ticker half, the campaign-capability setter, `build_research_source_policy`,
the screening-profile delegation, `_csp_target_strike_estimate`, and
`get_cached_stock_price`). Architecture baselines were ratcheted to the reduced
file and function sizes so the deletions cannot silently regrow.

Changed:
- Open short options now appear once, as Next Actions cards carrying credit versus
  mark, delta, DTE and earnings from the published run, instead of a second table
  that re-scored positions against OpenD on every page load. CLOSE, then ROLL and
  TAKE_PROFIT, are visually dominant.
- Collapsed panels (Growth, Outcomes, Watchlist) load only when first opened and
  refresh on publish only while open.
- Presets are v10: the exit thresholds (profit take 50%, loss stop at 2x credit,
  |delta| 0.65, deep ITM 15%) are explicit per preset instead of hidden defaults.
  Values are unchanged.
- Cold-scan pacing: a burst rule equal to the OpenD chain quota (10 per 30 s) no
  longer adds a 5 s cooldown on top of the sliding window. With calls near 3 s the
  simulated 67-symbol discovery drops from ~228 s to ~204 s; the quota is unchanged.
- Chain discovery is skipped, with a named status that still counts as covered, for
  non-held leveraged/inverse ETFs and non-held symbols with no affordable strike at
  positive free CSP cash. At zero cash every symbol is still scanned as a
  research-only plan. This removes the research-only rows those symbols used to show.

Added: a "confirm trade link" prompt above Next Actions for recent short fills that
match a published pick (`GET /api/run/link-suggestions`; the owner confirms each);
a post-assignment share-stop study in the wheel replay (simulated, not an app
rule); `scripts/scheduled_jobs.ps1` for read-only Windows Task Scheduler refresh
and weekly replay runs.

## Unreleased — Truthful growth measures, one capture per run, decisions first

The 5x indicator no longer mistakes a deposit for performance. `GET
/api/portfolio/history` now returns two separate measures: `pace` (account size
against the starting capital, which a deposit can move) and `investment`
(flow-adjusted multiple from persisted NAV plus ingested broker cash flows,
where a $40k deposit into a $10k book reports 1.00x and a real loss stays below
1.00x). When cash-flow coverage does not span the window, or a capital movement
is undated or non-USD, the multiple is `null` with a named gap. The unadjusted
annualized pace, ETA and "required premium per day" are retired: a short NAV move
can no longer be annualized into a fabricated trading target, and the premium
quota is gone from signal cards.

A refresh now captures the broker book once. `WheelRunner` passes that
observation into `RecommendationEngine.get_top_recommendations`, so sizing,
held-position guidance and the published snapshot describe the same book instead
of two reads that may differ. The decision, its account observation and inferred
trade events commit in one SQLite transaction, and each snapshot carries an
`evidence` block naming the observation, `preset@version`, ranking, coverage and
clock. Republishing is idempotent.

Next actions gained stable identities and revisions: `action_id` is the subject
(held contract, share lot, odd lot, or `CASH`), `revision` hashes the material
fields, `deadline` says when to reconsider, and `rank` is display order only.
`GET /api/run` therefore returns `changes` against the previous publication, and
the dashboard leads with one line: what is new, what changed, what resolved, or
that an unchanged book needs nothing. `GET /api/run/strategy-evidence` reports the
walk-forward evidence behind the ranking currently in use (or that none exists),
display-only. Polling now reads a small `GET /api/run/revision` token and fetches
the full snapshot only when it changes.

The encoding check no longer scans the private `_tmp/` scratch directory, where
baseline copies and replay reports are not user-facing source.

Review findings on that change are applied. A capital movement dated on the
window's first observation day is now charged to the first interval (weight 1),
so a deposit cannot reappear as performance; an interior boundary-day movement
is charged to exactly one interval; an unreadable amount or an empty currency
makes the window unknown with a named gap instead of passing silently. A free
share lot keeps its identity (`TICKER:SHARES_FREE`) when the recommended call
appears, disappears, or changes strike, so that reads as one changed decision
rather than a resolved plus a new one, and ticket legs are hashed as paired rows
so a leg swap cannot collide. The polling token now also moves every read-time
minute while a run exists (quote freshness can flip a view to stale without a
publication) and when an owner taken-link is recorded, so an open tab cannot
keep showing a stale actionable view.

One transition effect: the first publication after this upgrade may show one
free share lot as resolved plus new (older snapshots keyed that lot on its
quoted call). It settles on the next publication; nothing is lost.


A refresh whose broker portfolio read fails now fails the attempt and keeps the
last published run. Before, it published a $0-cash run and stored a zero NAV
with an empty book, which logged phantom exits and re-entries (seen 2026-08-30;
the bad rows were removed after a backup). Portfolio snapshots now keep the
broker market value; the old key mismatch stored 0.

Outcome summaries report unmeasured totals as unknown instead of $0.00, and the
net-per-capital-day rate uses the same measured records in its numerator and
its denominator. The Outcomes headline is now "Option-leg net (realized)" with a
note that share results are in Account P&L. A reveal threshold that kept the
tall Outcomes section invisible is fixed.

Signal cards no longer colour gross yield green. They say the rank is gross
premium, not expected profit. CSP cards show the per-contract result at a 20%
lower stock price, net of the bid credit. These changes follow a walk-forward
replay of the app's own past picks (see `docs/returns-investigation.md`): the
sample is small, and it shows no edge.

New query-only tools: `tools/replay_signals.py` and `tools/verify_returns.py`.

Boot no longer dies when the moomoo SDK cannot write its client log. The SDK
creates `%APPDATA%\com.moomoo.OpenD\Log\py_<date>.log` while it is imported and
the app aborted with `[Errno 13] Permission denied` when that write was denied
(sandboxed launcher, locked file, read-only profile). The app now probes the
directory first and, only when the SDK cannot use it, points the SDK at
`logs/moomoo_sdk/`, so it starts normally and the SDK keeps its client log.

## Unreleased — Broker-truth P&L, full history, and a CSP tail-risk gate

The dashboard gains an Account P&L panel (`GET /api/options/analytics/pnl`):
per underlying, option cash plus share cash plus current broker marks minus
known fees, with interest and dividends shown as income and NAV change measured
only after the last deposit. Rows reconcile to broker positions by strict
quantity equality; a row with missing history is unknown, never zero. The
Outcomes panel still covers option legs only.

Fill ingestion now backfills from `broker_history_start` (default 2025-01-01)
in 90-day query windows; the old code assumed history older than 90 days was
unreachable. Fee retries cover every fee-less order. Each refresh also pulls a
budgeted slice of cash flows, paced below the broker quota of 20 cash-flow
queries per 30 seconds; the manual ingest now reports failure when any date
fails.

New CSP tail-risk gate (owner decision): a new cash-secured put is research-only
when its underlying is a configured leveraged ETF, or a single stock whose
earnings fall before expiry or are unknown. Ranking order is unchanged, covered
calls are not gated, and held puts can still roll into a gated contract. This is
a risk policy, not a demonstrated edge.

## Durable financial evidence and honest return labels

Startup no longer age-deletes published runs, portfolio snapshots, trade links,
or cash flows; fills were already durable. Caches and operational diagnostics
still expire. A synthetic ledger regression verifies attribution, fees, NAV and
cash flows across database reopen, plus history/outcomes through a fresh app
process. Previously deleted records are not restored.

Outcome efficiency now displays basis points/day instead of rounding a ratio to
$0.00/day. Signal labels distinguish gross premium from expected profit; Growth
warns about unadjusted NAV, no longer calls a rise COMPOUNDING, and clears stale
pace/ETA/journal counts when reads fail. No ranking, sizing, broker or copy gates
changed. Real broker reconciliation and walk-forward profitability evaluation
remain blocked by missing private ledger and point-in-time market data; see
`docs/returns-investigation.md`.

## 2026-10-18 — Scan observability and the measured chain quota

Refresh stage timings, contract-discovery warnings, fill-pull failures, and run
publish results now reach `logs/api/`. Service and core modules logged through
plain named loggers, so their records hit an unconfigured root logger and were
dropped. `api.create_app` now calls
`core.logging_config.configure_root_logging("api")`; one root file handler writes
those records to the same file as the request log, and modules that own handlers
stop propagating, so no line is duplicated. Per-contract blocker and scoring
lines moved from INFO to DEBUG because the published snapshot already carries
every rejected row and reason code; a warm refresh now writes about 100 log
lines instead of about 2,700.

Measured the same day, closed market, 67 supported underlyings, no config change:
cold refresh 227.10 s, of which contract discovery 208.07 s (67/67 calls, zero
cached), option quotes 3.65 s, covered-call scan 8.21 s, scoring 0.01 s; coverage
complete. A query-only probe at roughly 19 requests / 30 s was refused with
`Get Option Chain is too frequent, request failed, no more than 10 times every 30
seconds`, so the free-tier quota sets the floor. A perfect sliding-window
schedule for 67 calls would take about 190 s, so roughly 20 s of the 208 s is
local scheduling overhead (the limiter's redundant burst cooldown); the rest is
broker-bound. Recovering that 8-10 % was not attempted here. Quota, ranking,
presets, and copy gates are unchanged.

Tests: pytest's numbered `tmp_path` directory cannot be scanned back under the
Windows workspace sandbox, which broke 18 tests at fixture setup. `tests/conftest.py`
now allocates per-test directories under the existing workspace temp root.

## 2026-10-17 — Broker-truth audit

Each refresh now pulls broker fills once. The pull is query-only and idempotent.
A failed pull logs a warning and does not fail the refresh. Fee lookups resolve
up to 40 orders per refresh; orders left over make that pull incomplete.
Automatic expiry inference and premium-adjusted basis stay disabled until the G1
history measurement passes. Outcomes label a contract as expired only with
measured G1 evidence and a successful fill pull that covers its expiry. Other
open contracts past expiry show as unresolved after expiry, with an unknown
outcome.

Campaigns read the account's recorded fills. Open-short checks compare only
shorts on the holding's own underlying. Inferred journal entries record the
Moomoo average cost as entry credit, not the current mark.

Earnings context covers the whole scan universe. One bulk calendar request
refreshes stale holdings and watchlist names. Holdings keep ex-dividend data
from the per-ticker path. Repair calls now need fresh earnings dated after
expiry; unknown, stale, or pre-expiry earnings block them. ETFs and indexes stay
exempt. A rejected contract no longer marks its ticker as skipped. The per-ticker
top 3 shows real picks only, followed by up to three diagnostics. The covered-call
holdings count includes only stock holdings of at least 100 shares.

IV history is keyed by underlying. Each watchlist cash-secured put scan records
one closest-to-the-money IV sample. Next actions name the cost basis source. The
account tile reads "Available Cash", net of short-put collateral. The growth
win-rate note states that exit P&L is not inferred and points to Outcomes.

## 2026-10-11 — Wheel desk

Next actions now precede the shortlist: holding verdicts, manual close/roll/open
tickets, one capped cash plan, and campaign break-even records. Preset v9 raises
liquidity floors, adds cash reserve/group/ticker limits, and sets exit roll windows.
Repair calls use delta/earnings safeguards with explicit assignment loss; profitable
exit calls may LET_ASSIGN. Every cash-plan leg and close/roll ticket is revalidated
before copying. No broker execution capability was added.

Profit alerts use captured premium. Unknown win-rate evidence stays unavailable,
invalid NAV is excluded, and the account growth baseline is durable. Outcomes
omit duplicate/future-run suggestions and empty comparisons; unmatched puts
retain strike-based capital-days. Historical fills are retained.

The read-only broker-history probe reached OpenD, but G1 expiry behavior remains
unmeasured. Automatic ingestion and inferred expired-worthless basis are disabled;
production campaigns use broker basis with named reasons pending that gate.


## 2026-10-11 — Functional sweep and Aggressive startup

The scanner now loads the saved preset when services start. Previously the
settings could show Aggressive while a new scan used the configured Balanced
default. Preset buttons remain available after switching, and delayed run
polling cannot overwrite the newly selected preset label.

CSP maximum quantities now respect the preset cash budget and remaining
per-underlying exposure. Weekly-income responses with `error: null` are treated
as successful. Refresh responses identify the newly accepted attempt before its
background worker starts.

Watchlist tags and section links wrap within mobile screens. Roll-pressure
meters have accessible names. Open-position roll copying is review-only until
there is copy-time revalidation against the current run; placeholder drafts
are no longer copied. See `docs/functional-sweep.md` for verification.

## 2026-10-11 — CSP cash and published-strategy clarity

New run snapshots preserve broker-derived CSP cash so signal cards can show cash
remaining and cash allocation. Older snapshots without this value continue to
report it unavailable. Capital recovery comparisons exclude option positions.
The dashboard distinguishes the currently selected preset from the strategy
that produced the displayed published snapshot during a refresh.

Actionability documentation now matches the server gates: complete closed-market
broker runs may stage tickets despite a planning label; incomplete coverage and
persisted fallback remain review-only. Ranking and broker safety gates
are unchanged.

## 2026-10-11 — Clearer dashboard sections

The dashboard uses numbered areas for scan status, signals, account and income,
and open positions. Grouped Review and Explore links and a keyboard skip link
improve navigation. Growth, outcomes, watchlist, and option data each have their
own disclosure, with controls that reflect their state.
Spacing, mobile layout, and dark/light readability follow the existing local
design system, informed by SBB's UX principles.

Refresh feedback now shows the broker step and elapsed time rather than a
stage-weight percentage that can appear stuck during contract discovery.
Explicit app startup marks abandoned active attempts failed with retry
guidance, preserving the last successful snapshot and healthy active workers.
Additional UI references and local design decisions are recorded in
`docs/ui-reference-review.md`.

## 2026-10-10 — Staged tickets can be copied while the market is closed

The copy check decided "market open" from the time the app read the quote,
which is always a few seconds old after a live fetch. Every staged copy was
therefore rejected with "market appears open now", also on weekends. The check
now uses the broker quote time (`update_time`, US Eastern). A fresh broker
quote time still blocks staging. No other copy gate changed.

## 2026-10-10 — Retry failed symbols and name the missing ones

A contract discovery failure or a missing option quote now gets one retry in
the same refresh, through the same chain limiter and gate. The discovery retry
is skipped when every symbol failed and stops at the discovery budget. A symbol
that still has no broker evidence appears in the blocked list with reason code
`broker_data_unavailable` and the broker reason, and the partial-coverage
message names the missing symbols. Complete coverage still gates copy; ranking,
quote gates, and quotas are unchanged.

The dashboard shows a red banner below the run strip when a run has partial
coverage. The banner names the symbols with no broker data, gives the broker
reason, and gives the recovery step. The coverage count shows INCOMPLETE in
red. A covered-call holding whose option data cannot be read is now listed
with the same reason code and shown in an amber banner; it does not block
other picks. Each card now shows the reason a ticket cannot be copied as
visible text below the copy button; before, the reason was only a tooltip.

## 2026-10-08 — Keep optional data off the signal-loading path

Saved recommendation cards, run status, and refresh controls initialize before
account, cash, and position diagnostics finish. Optional earnings/ex-dividend
enrichment has a three-second wait budget before the broker scan proceeds;
unfinished requests use a bounded worker pool and are not duplicated by later
refreshes. Available event data and existing unknown/stale warnings remain in
use, with no change to ranking, quote gates, or watchlist coverage.

## 2026-10-03 ? Whole-watchlist discovery and batched quotes

Refresh discovers all contracts across the preset expiry window and then quotes
selected puts in batches of 400. A same-US-date directory persists across
restarts (additive schema v13); closed-market quote refreshes reuse static
metadata. Discovery has a separate 900-second budget with visible progress.
Zero cash no longer skips CSP assessment: unaffordable picks remain visible
review-only with zero contracts and copy blocked. Net broker cash is no longer
reduced twice for put collateral. Option codes leave the underlying universe;
successful empty windows count as assessed. Cash-fitting CSPs precede review-only
CSPs with the same ranking key in each partition. Quote gates, complete coverage,
immutable runs, configured quotas, and the query-only broker boundary remain.

## 2026-10-01 — Visible run failure and quota warnings

The dashboard now shows the failure reason and recovery step directly below
the run strip for failed refreshes (including the first run), rejected refresh
requests, API outages, and quota-blocked CSP scans. Previous completed results
remain visible. Shared polling warns on communication failures and clears the
warning on recovery; complete closed-market planning is not treated as an error.
Quota warnings preserve review-only covered calls and existing copy gates.

## 2026-10-01 — Budget CSP chains after broker cash-fit assessment

Large watchlists no longer fail quota preflight solely because unaffordable
symbols are charged three chain calls each. Batched Moomoo prices resolve
cash-fit rejections before estimating remaining uncached chain work, preserving
complete coverage and per-symbol diagnostics. Unknown/stale live prices remain
conservatively budgeted. Genuinely infeasible CSP work retains covered-call
analysis in a planning run with incomplete coverage and copy blocked; zero CSP
cash bypasses CSP preflight. Quota capacity now also bounds the suggested maximum
watchlist size. Broker quotas, ranking, and read-only gates are unchanged.

## 2026-09-27 — Remove unused recommendation metrics

Removed the misleading IV-adjusted-return and target-gap values from scored
recommendation payloads and rationale. Covered-call expected value is now
unavailable rather than equated to premium; assignment-aware EV is not modeled.
Confidence/data-quality, risk diagnostics, and covered-call intent remain because
they drive gates, warnings, or required dashboard context. CSP expected value is
unchanged.

## 2026-09-27 — Owner-confirmed fill-to-run link suggestions and DTE comparison

After broker fills are explicitly imported, the outcomes panel now suggests
same-ticker/same-option-side short fills within seven days of a published run.
Each suggestion requires a one-click owner confirmation; no attribution is
inferred or persisted automatically. The panel also compares owner SELL fills
at 21–45 DTE with same-run candidates retained in the saved shortlist. Missing
candidates are shown as unavailable; this limited comparison makes no extra
OpenD requests and does not claim full-chain ranking. Broker fill import
remains an explicit operator action.

## 2026-09-27 — Per-ticker candidate cuts use capital return

The per-ticker top-3 CSP and top-5 option candidate cuts now use the same
capital-return-first ranking key as the global shortlist, preventing a larger
premium on more deployed capital from displacing a better return rate.

## 2026-09-27 — DTE uses the US market date

Signal scoring, watchlist expiry selection, option expiry endpoints, IV-history
records, and fallback expiration helpers now calculate dates in
`America/New_York`, so a host timezone ahead of the US cannot shorten DTE or
shift expiry-window selection by a day.

## 2026-09-27 — Earnings-before-expiry warning on signal cards

Candidates with verified earnings before expiry now show an explicit high-risk
warning on the dashboard as well as in copied ticket text. The warning applies
to all presets and remains display-only: CSP eligibility and ranking are
unchanged.

## 2026-09-27 — Preset delta bands now hard-gate candidates

Absolute put/call delta outside the selected preset's target ± tolerance is now
rejected with `outside_delta_band`; endpoints are inclusive. Delta limits affect
eligibility only, not ranking among qualifying candidates. All three immutable
presets were versioned from v5 to v6. `SCORING.md` records the exact rule.

## 2026-09-27 — 25% per-underlying CSP exposure cap

Cash-secured puts now hard-block when current stock market value plus existing
short-put collateral and one proposed contract would exceed 25% of account
value. Multi-contract recommendations are capped to the remaining room; missing
account value or broker exposure evidence fails closed. The exposure map is
built from the existing broker portfolio snapshot in both refreshed and cached
context paths. Covered calls do not add CSP collateral. All three immutable
presets were versioned from v6 to v7.

## 2026-09-27 — Watchlist CSP cash-fit warning

Recommendation scans now include a summary of watchlist names with no affordable
OTM CSP strike at current available CSP cash and the maximum affordable strike.
The dashboard surfaces it above the signal lanes so the owner can adjust the
Moomoo watchlist or account funding; it is advisory only and does not change
candidate ranking or eligibility.

## 2026-09-27 — Capital recovery context for held shares

The `/api/run` snapshot and dashboard now include per-holding call scenarios above
and below Moomoo average cost, the below-basis loss at current bid, available
covered-call capacity, and the best eligible watchlist CSP's return/day as an
opportunity-cost comparison. Historical option credits are excluded because
fill-history completeness is not verified; cards disclose this conservative
basis. Call candidates remain comparison-only and are drawn from the existing
broker strike slice, not an exhaustive option-chain scan. No actionability or
shortlist-ranking rule changed.

## 2026-09-27 — Named roll targets and fee-gated ROTATE verdict

The position monitor now emits `ROTATE` only when a fresh eligible same-side
candidate's net return/day is at least 2× the held mark-based rate after
closing at ask, opening at bid, and subtracting known per-contract fees. Unknown
fees are never treated as zero; because no prospective fee schedule is
configured, current scans report the comparison unavailable rather than emit
ROTATE. A DTE-window `ROLL` is emitted only when a fresh eligible replacement
contract exists, and both `ROLL` and `ROTATE` name the target in the dashboard
and manual copy ticket. Targets come only from the latest published scan; no
additional chain fetch or order execution was added.

## 2026-09-27 — Preserve broker Greeks for held options

Held-option bid/ask/last, IV, delta, and theta now survive the existing batched
Moomoo market snapshot → portfolio service path and are used by roll diagnostics;
no additional chain request or computed Greek substitute was introduced. The
API includes quote timestamps. If Moomoo omits delta, it is returned as `null`,
marked `greeks_source: missing`, and delta-based close protection is explicitly
warned/skipped rather than treating missing data as a measured zero.

## 2026-09-20 — Exit rules completed, IV history sample fixed

Three verified gaps closed. No new dependencies, no new data source, and no
change to the shortlist ranking key.

- **Loss stop added to the exit playbook.** `ExitThresholds.stop_loss_pct`
  (default -100%, i.e. the mark reached 2x the entry credit) closes a losing
  short *before* the roll window, so a position already underwater cannot be
  quietly rolled instead of closed. This required a contract change:
  `captured_profit_pct_for_short` previously floored losses at 0.0 (with a test
  pinning that), which made any loss-side rule arithmetically unreachable. It is
  now signed — negative means the buy-back costs more than the credit taken in —
  and its pinned test asserts -50.0 instead of 0.0. It had exactly one
  production consumer (`core/position_scorer.py`).
- **Ex-dividend early-assignment risk is now modelled for ITM short calls.**
  `core/exit_playbook.py` had documented this as intentionally unmodelled because
  "no free-tier dividend feed exists" — but the app has been fetching, caching,
  persisting (schema v11) and displaying `ex_dividend_date` for some time, and
  `earnings_info` already reached `_evaluate_position_exit`, which silently read
  only `days_to_earnings`. New rule 1b closes an ITM short CALL whose ex-div falls
  before expiry (rolling past ex-div is the stated remedy) and adds a context
  note for a call within 5% OTM; dividends drive early exercise of calls only, so
  a short PUT never triggers it. `get_earnings_info` now returns
  `days_to_ex_dividend` in all three branches, computed on the US market clock
  per C13. Scope, stated plainly rather than implied: the dividend *date* is
  modelled, the *amount* is not, so the rule keys on "ITM with ex-div before
  expiry" instead of the exact extrinsic-vs-dividend test; inventing a payout
  figure would violate the broker-truth contract.
- **IV rank no longer measures scan cadence.** `record_iv_data` is called per
  scored contract, so `iv_history` accumulated dozens of same-day rows carrying
  each strike's own IV, and `_calculate_iv_rank` min-maxed that pile over 30 days
  — a number driven by the strike skew and how often the user refreshed. Rank and
  a new IV percentile now read a one-sample-per-day closest-to-ATM series over a
  1-year window (`_daily_atm_series`; schema v12 adds the nullable
  `iv_history.strike` that makes the ATM-most pick possible, with a daily-median
  fallback for pre-v12 rows). Below 10 daily samples the status is
  `insufficient_history` and the adjustment is 0, instead of a fabricated
  neutral 0.5 that rendered as a "moderate" badge. Also fixed: `record_iv_data`
  seeded `_iv_cache` with a rank computed from one contract's IV, which then
  served scoring reads for *other* contracts of the same ticker for a full cache
  TTL.

Two consequences worth stating rather than discovering later. IV history
retention moves 45 -> 400 days: the 45-day cap was already in
`DEFAULT_RETENTION_DAYS` and pruned on every database init, so a 1-year window
was unreachable and history was being silently truncated. And because `iv_rank`
is display-only (it feeds neither `capital_velocity_per_day`, `quality_tier`,
`event_tier` nor `confidence_score`), the wider window cannot reorder the
shortlist even though it does shift ranks toward the middle.

`SCORING.md` records the new rule order, the signed-capture and
dividend-amount scope notes, and the IV-input definition. `core/`, `api/services/`
and `db/` DOX files updated.

Verified: 922 backend tests, 93 frontend tests, `ruff check` and
`ruff format --check` clean.

## 2026-09-20 — Complexity pass: one profile source, no display-only composite

Deletions, each behaviour-preserving except where stated:

- **The compact composite score is gone.** `contract_score`, `score_details`,
  `COMPOSITE_W_*`, the sub-score computations (`_compute_shared_subscores`, the
  scoring primitives), the risk-budget score penalty, the dashboard score chip,
  the "top score drivers" list and the score-derived "Goal impact" row are all
  removed from the scorer, every payload and the UI, plus their dead CSS.
  It could never gate or reorder a candidate (SCORING.md), so a risk-flavoured
  number that cannot affect the outcome only implied influence it did not have.
  `SCORING.md`/`README.md` record the change; hard gates, `quality_tier`,
  `event_tier`, the rationale and the capital-velocity rank key are unchanged.
- **One screening-profile source.** The weekly/monthly/quarterly ladder in
  `WatchlistManager.get_screening_profile` is deleted; the versioned preset is
  the only source of thresholds, and `to_screener_profile()` now carries the
  neutral reader keys (`target_delta`, `delta_tolerance`, `default_otm_pct`,
  `ideal_*`, `min_volume`, `max_expirations`) so no reader can hit a
  missing-key path. Presets were versioned up (v4 → v5) rather than mutated.
- **Dead code/config removed:** VIX-regime plumbing (its only producer was a
  neutral constant), long-option/`earnings_calendar` research branches (the live
  cash-short `research_only` path stays), the `core/connection.py` re-export
  shim, four duplicate float/str coercion helpers (one `core.utils.safe_float`,
  now NaN-safe), `core/position_utils.py`, and the frontend `api.js` /
  `dashboard.js` barrels (the dashboard boot hook moved into `dashboard-init.js`).
- **`tools/probe_broker_history.py` trimmed 661 → ~105 lines**, reusing the
  app's structurally read-only connection instead of a bespoke SDK facade; its
  durable findings now live in `docs/broker-history-capability.md`.

Decisions recorded rather than executed:

- **`db/schema.py` keeps its migration ladder.** It is the only thing preserving
  the outcome journal and IV history that the measurement loop reads.
- **Alpha Vantage provider untouched** — the owner has not confirmed removing it.

Verified: 887 backend tests, 91 frontend tests, `ruff check`/`format --check`
clean, live browser render (cards draw, composite surfaces absent, no console
errors) and a live read-only broker probe.

## 2026-09-20 — Outcome ingestion works from a cold connection

- **Cold-start account resolution fixed**: `MoomooConnection.resolve_portfolio_identity()`
  resolved the configured account *before* connecting. With no trade context the account
  list is empty, so it raised `ValueError: Configured REAL account_id … is not available in
  OpenD.` whenever no other broker read had connected the shared instance yet — the exact
  path `FillsService._identity()` takes, so
  `POST /api/options/analytics/outcomes/ingest` answered **502** on a freshly started app.
  It now connects on demand, like every other broker read in the class.
- **Honest failure text**: an unreachable OpenD raises `ConnectionError` naming OpenD and
  `last_error` instead of blaming the account; `_resolve_portfolio_account()` only reports
  an account as absent when a trade context actually queried the broker.
- **Regression tests**: `tests/test_connection.py` covers a cold connect-then-resolve path,
  the connection-failure message, and the never-connected branch (three new tests; suite
  907 passing).
- **Verified live (REAL, read-only)**: `ingest?days=90` returned `seen 45, ingested 45,
  fees_updated 45`; a repeat call ingested 0 (idempotent); `GET /api/options/analytics/outcomes`
  reports 15 realized trades with broker-verified net P&L. No schema change, no ranking
  change, no new endpoint, no execution surface.

## 2026-09-10 — Earnings / event calendar repair (schema v11)

- **Alpha Vantage provider status surfacing**: the bulk earnings calendar (6h
  cache, free-key documented 25 req/day) now classifies failures distinctly —
  `missing_key`, `quota` (daily-allowance `Information`, per-minute `Note`, or
  HTTP 429), and `error` (invalid key / 5xx / timeout / network) — each with a
  human-readable message and cooldown back-off (15min for transient errors,
  6h for quota) so a broken/exhausted provider is never hammered and old stale
  cache is served instead of repeated failures.
- **yfinance earnings fallback repaired**: earnings dates now parse the
  yfinance **DataFrame index** (the 1.5.x shape where dates live in the index,
  not a column), choosing the nearest upcoming date; the broken `stock.info`
  path was removed.
- **Ex-dividend dates added**: upcoming ex-dividend dates are read from
  `Ticker.calendar` (dict and transposed-DataFrame shapes) for every ticker,
  cached per-ticker for 24h like earnings, and stored in a new additive
  `earnings_calendar.ex_dividend_date` column (schema v11; unknown stays NULL).
- **Stale event context refreshed ahead of broker scans**: explicit refresh
  workflows now refresh missing/errored/stale (>24h) earnings + ex-dividend
  context between the portfolio fetch and the quote scan, bounded to 20
  tickers at low concurrency and gated by the AV rate limiter / per-ticker
  cache — provider or DB failures never abort the broker scan.
- **UI-facing event payload**: `get_earnings_info` now includes
  `ex_dividend_date`, `ex_dividend_source`, normalized `earnings_source`
  (`alpha_vantage` | `yfinance`), `provider_status`, `provider_error`, and
  `data_age_hours`; `GET /api/earnings/status` adds a `provider` block
  (status / quota / requests-today / cache age), surfaced in the dashboard
  earnings indicator and the earnings-status tile.
- OpenD stays the sole source of truth for picks; earnings/ex-dividend data
  remains informational only and ranking/risk gates are untouched.

## 2026-09-09 — Read-time copy revalidation (live/staged/review_only)

- Copy is no longer trusted from a stale page state: immediately before any
  clipboard write, the app revalidates against the current run through
  `GET /api/run/copy-check` — session classification (`open` / `closed` /
  `holiday_shortened` / `unknown`, derived on every read), coverage truth
  (`complete` / `partial` / `planning_quota`), quote freshness, and candidate
  eligibility — and returns `live`, `staged`, or `review_only` with a visible
  reason. A run that changed between page load and click requires a second
  click; incomplete-coverage, persisted-broker-fallback, unknown-session, and
  holiday-stale runs can never copy live.
- Dashboard now polls one shared `/api/run` state view every 5s that drives
  every panel and watches run identity, so the screen stays current across the
  whole workflow and adopts long (>60s) scans that previously fell silent.
- Outcomes panel refinements: broker fill prices are converted per-share →
  per-contract exactly once (a $2/share fill is $200 of contract credit, never
  reported as -$198 slippage); fills without a matching stored signal are
  surfaced as `unattributed` instead of fabricated links; each supporting fill
  has a per-contract drill-down; unknown fees remain unknown outcomes, never
  zero.
- `start_local.ps1` treats any reachable `/health` (healthy *or* degraded) as
  an already-running app, so the launcher no longer starts a duplicate instance
  when OpenD is disconnected — the dashboard surfaces the dependency warning.

## 2026-09-08 — Broker-verified outcomes panel (schema v10)

- New **Outcomes** panel in the dashboard journal area (read-only): joins published
  recommendation signals to ingested broker option fills and shows quoted vs. filled
  credit, slippage, net-of-fee outcomes, capital-days, and owner $/day, grouped by
  preset, DTE bucket, ticker, and event tier (display-only — ordering untouched).
- **Pull broker fills** button performs a query-only OpenD pull (`POST
  /api/options/analytics/outcomes/ingest`, OpenD-gated, 6/min) of fills, order fees,
  and cash movements; `GET /api/options/analytics/outcomes` serves the journal from
  local SQLite with no OpenD gate.
- Evidence integrity rules: unknown fees ⇒ unknown outcome (never zero); signals
  without fills stay pending; fills without a stored signal are surfaced as unmatched,
  never given a fabricated quote; deposits/withdrawals are persisted separately and
  never enter trading-profit math.
- New schema v10 tables `option_fills` and `account_cash_flows` (additive, idempotent
  migration; 365-day retention).

## 2026-09-07 — Capital-return-first ranking (owner decision)

- Ranking policy changed to capital-return-first across the combined shortlist,
  the CSP lane, the covered-call lane, and the remaining-cash deployment order:
  after hard gates, order is descending executable return on deployed capital
  per day (`capital_velocity_per_day`: bid premium / (strike × 100 × DTE) for
  CSPs; bid premium / (stock price × 100 × DTE) for covered calls), then
  executable-bid premium per day as the sole tie-break, then canonical ticker,
  expiration, strike, option type.
- Quality/event tiers are now display-only risk information and never gate or
  influence ordering; midpoint and composite score never influence ordering.
  This resolves the ranking half of review item S03 (owner decision); the
  actionability/state-table half remains open.
- `SCORING_VERSION` bumped to `3.0-capital-return`. Applied to new run/scan
  records only; historical snapshots keep their recorded version.
- Dashboard shows “Earnings unknown — verify before placing” only for
  `event_unknown` signals, with no ranking-penalty claim attached.

## 2026-08-30 — Australia out-of-hours scan alignment

- Closed-market scans now include watchlist CSPs instead of skipping the primary
  signal lane. Both CSP and covered-call lanes request the freshest available
  last-session Moomoo chain first and fall back to persisted broker snapshots only
  when OpenD cannot provide one.
- Closed-market results remain planning-only and staged for manual review; freshness,
  provenance, cash, and read-only gates are unchanged.
- Removed the unused open-time auto-refresh trigger; the Australian workflow is manual
  evening review → resting limit order in Moomoo → optional live-open review → morning
  fill/position check.
- Restored the `OptionsService.portfolio_service` provider contract after a live probe
  exposed a zero-cash fallback during REAL-account refresh.

## 2026-08-29 — 5x signal surfacing and capital-aware ranking

- Ranked signals by executable annualized return on secured/covered capital, with
  per-contract premium velocity retained as a tie-break and display evidence.
- Widened version 4 preset windows toward short cycles and aligned all preset growth
  targets to 5x; active preset sizing now caps CSPs against true available CSP cash.
- CSP scans sample shortest, preferred, and longest valid expirations; covered calls
  inherit the active preset DTE window.
- Added a server-side remaining-cash deployment plan and dashboard surfacing for next
  ranked affordable CSPs. The dashboard now leads with return on deployed capital.
- Simplified the secondary composite to capital efficiency, liquidity, delta fit, and
  event safety without changing signals-only or Moomoo provenance gates.

## 2026-08-22 — Growth cockpit: portfolio monitoring, account-aware picks, exit playbook

- Portfolio monitoring: one `portfolio_snapshots` row per completed run (schema v7);
  `GET /api/portfolio/history` serves the equity series plus server-side growth pace.
- Growth panel: path-to-target (10x by default) — equity curve, progress, annualized
  pace, ETA, required premium/day, on-track verdict. No fixed deadline; verdicts derive
  from realized pace. Presets now carry `target_account_multiple` (v3: Conservative 5x,
  Balanced/Aggressive 10x) and drive the target everywhere (previously a hardcoded 2.0).
- Trade journal wired: `core/position_diff.py` infers entry/exit/roll/assignment events
  from consecutive position snapshots and persists them via the existing trade_events
  repository; win-rate/leakage analytics now receive real data (were dead code before).
- Account-aware picks: concentration guard caps new picks per already-exposed underlying;
  every CSP card shows income at recommended size, cash remaining after the trade, and its
  coverage of the daily 10x pace.
- Exit playbook (`core/exit_playbook.py`): deterministic HOLD/TAKE_PROFIT/ROLL/CLOSE
  verdicts with reasons for open short options, computed in `score_existing_position`,
  exposed via `/api/portfolio/roll-pressure`, rendered on the new position monitor table
  (live P&L from entry credit vs mark, delta, DTE, earnings, roll pressure).
- Entry timing: server-computed intraday window advice (`entry_window_advice`) shown above
  the signal list; earnings-before-expiry risk remains enforced by event tiers.

## 2026-08-22 — Freshness window sized for full-union scans

- Raised the quote freshness window (`max_tradeable_age_sec` / preflight budget) from
  120s to 300s. A 27-symbol canonical union (est ~162s of chain calls) previously always
  exceeded the 120s window, so every refresh published `planning` with zero signals —
  including held-position covered calls. Scans are now feasible at full-union size;
  complete-union-or-planning semantics are unchanged.

## 2026-08-21 — Night-staged copy tickets

- Broadened copy eligibility to any qualified or marginal Moomoo-sourced signal with
  positive capacity (dropped the event_safe/ETF-only restriction). Event risk is now a
  ticket warning, not a copy blocker.
- The dashboard copies a manual ticket for any `copy_eligible` candidate regardless of
  market state: live runs get an explicit limit draft; US-closed/stale runs get a ticket
  *staged for US open* with the premium labelled as the last broker quote and a
  "verify live quote at open" note. Hard trust gates (crossed market, stale quote while
  open, yfinance fallback, zero capacity, research-only) still block copy.

## 2026-08-21 — Watchlist shortlist contract

- Canonicalized shortlist ranking to quality tier, event tier, and executable-bid
  premium velocity with stable tie-breakers; midpoint is a non-guaranteed limit target.
- Preserved Moomoo quote update time and UTC fetch evidence; crossed/stale quotes
  fail closed while open; CSP capacity uses true cash after reserved collateral.
- Consolidated dashboard cards onto immutable `/api/run` snapshots with read-time
  stale/tradeable evaluation and candidate/run copy gates.
- Removed the parallel `/api/options/top-recommendations` cache workflow.

## 2026-08-02 — Consolidation (wheel app)

- One-screen dashboard with operational strip, watchlist union, presets,
  CSP/CC/roll actions, diagnostics, copy-to-ticket.
- Atomic wheel run model (immutable snapshots + refresh attempts), explicit
  REAL account identity, Moomoo-only actionability, complete-union coverage.
- Removed: growth mode, LLM, macro/FRED, catalyst/social, dynamic screening,
  long-option lanes, scheduler, Docker, multi-worker serving, yfinance
  quote/chain fallbacks, granular screener overrides.
- Structural read-only enforcement (broker protocol + scans); loopback-only
  single process; locked env + Windows CI.
- See docs/migration-ledger.md.

# Changelog

All notable changes to this project will be documented in this file.

---

## [3.0.0] - 2026-06-17

### Changed — Application Purpose (Intent Refinement)

The application's core purpose was re-derived via structured intent extraction (`interview-me` skill). What was originally a broad Wheel Strategy signals dashboard with multi-factor scoring, macro regime detection, catalyst flow, and broad-market screening is now a **focused premium velocity scanner** scoped to the user's watchlist.

Key changes:
- **Premium velocity (premium / DTE)** is now the primary ranking axis. Multi-factor scoring qualifies but does not rank.
- **Scan scope is the user's watchlist only.** Broad-market screening, social sentiment, and ticker discovery are out of scope for the core scan path.
- **Top 3 shortlist** replaces a flat list of maybes. The app surfaces the highest-conviction plays, not everything that qualifies.
- **Runtime defaults** now favor the static watchlist (`watchlist_mode=static`) unless an operator explicitly opts into dynamic/hybrid screening.
- **All secondary features** (FRED macro regime, Ape Wisdom catalyst expansion, LLM advisor, dynamic TradingView screening) are de-prioritized relative to the core scan path. They remain in the codebase but are not the focus.
- The binding constraint is **free-tier OpenD API rate limits**. Everything is scoped to work within that bottleneck.

### Added
- `docs/intent/application-purpose.md` — confirmed intent statement for downstream consumers (dev team, future agents)

### Documentation
- `AGENTS.md` — Purpose, project-wide rules (premium velocity primacy, watchlist scope)
- `OVERARCHING GOAL.txt` — Refined to match the narrowed, watchlist-centric framing
- `README.md` — Updated header, description, and feature list to reflect premium velocity focus

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [2.3.0] - 2026-05-31

### Added
- **Ape Wisdom Catalyst Expansion** ? Catalyst Watch can now widen its scan universe with Ape Wisdom social momentum from `all-stocks`, then confirm candidates with broker-side options flow before surfacing signals.
- **Social Context on Confirmed Signals** ? Matching catalyst signals now include compact Ape Wisdom metadata (`rank`, `mentions`, `upvotes`, and momentum score) when social momentum was part of the scan.
- **Catalyst Watch Docs** ? README, API reference, scoring notes, test README, and local env examples now describe the social expansion path and its research-only guardrails.

### Fixed
- **Ape Wisdom Cache Lifetime** ? The social client now stays attached to `CatalystFlowService`, so the 5-minute cache actually survives repeated route calls instead of resetting every request.
- **Failure Semantics** ? Ape Wisdom fetch failures no longer poison the cache with an empty result; future requests keep retrying normally.

### Changed
- **Social Boost Ordering** ? Ape Wisdom context is attached and the light score bump is applied before the final sort, so boosted signals are ranked correctly.
- **Config Cleanup** ? Reverted an unrelated flag flip while documenting the new `catalyst_flow.apewisdom` config block.

## [2.1.0] - 2026-05-24

### Added
- **Rate Limiter Virtual Scheduling** — `core/rate_limiter.py` now computes the next-allowed timestamp under the lock then sleeps outside it, eliminating the deadlock window that blocked the entire API. Enforces `0.1s` minimum spacing between consecutive requests to prevent API collisions.
- **Earnings Updater via APScheduler** — Moved from `BackgroundTaskManager` (60-second restart loop) to the central APScheduler with a 6-hour `IntervalTrigger`. A one-shot background initializer runs on first startup when the `earnings_calendar` table is empty, without blocking Flask.
- **Connection Cache Key Normalization** — `MoomooConnection.__new__` now normalizes `account_id`, `portfolio_env`, and `security_firm` before computing the singleton key, so `OptionsService` and `PortfolioService` reuse the same connection instance.
- **FRED CPI Series Fix** — Changed CPI series code from `CPIALLMINMEI` (non-existent, triggered "Bad Request" warnings) to `CPIAUCSL` (All Urban Consumers).
- **CSP Gate Removed** — Removed the top-level `cash_available_for_csp < min_csp_buying_power` blocker so watchlist scanning can find cheap puts even when total available cash is below $5k. Individual per-contract capital checks remain.
- **Portfolio Context Query Reduction** — `_calculate_cash_reserved` now accepts an `option_positions` parameter, avoiding a second `get_positions('OPT')` call in `get_portfolio_context`.
- **Earnings Status Endpoint** — `/api/earnings/status` now reports the APScheduler state instead of the removed `BackgroundTaskManager` task.

### Changed
- `API.md`: earnings status response now includes `scheduler` object. System Tasks section updated — earnings no longer runs under `BackgroundTaskManager`.
- `README.md`: scheduler section mentions earnings updater every 6h; project structure updated.
- `TECH_DEBT_AUDIT.md`: open question #5 resolved; architectural mental model updated.
- `tests/README.md`: smoke test checklist updated to reflect APScheduler ownership.
- `tests/test_rate_limiter.py`: switched to `FakeClock` so all tests run without real wall-clock delays.

## [2.2.0] - 2026-05-24

### Added
- **Shared TTL Cache Utility** — `core/ttl_cache.py` provides `make_ttl_cache(maxsize, ttl)`, wrapping `cachetools.TTLCache` with a built-in `OrderedDict` fallback so the rest of the codebase can use one-liner caches without duplicating expiry/eviction logic.
- **Pydantic Request Validation** — `api/routes/risk.py` and `api/routes/pop.py` now define `BaseModel` schemas with `field_validator` normalizers (case-stripped tickers, type coercion, invalid-option-type rejection), replacing hand-parsed `request.args` and `request.get_json` calls.
- **Test Coverage for Cache & Validation** — `test_routes_validation.py`, `test_risk_sizing.py`, `test_technical_regime.py`, `test_pop_service.py`.

### Changed
- optional enrichment, `risk_sizing_service`, `tvscreener_service`, `technical_regime_service` — Replaced hand-rolled timestamp-dict caches with `make_ttl_cache()` from `core/ttl_cache.py`. Each service now declares `maxsize` and `ttl` in its constructor, removing ~15 lines of repeated expiry plumbing per file.
- `requirements.txt`, `pyproject.toml` — Added `cachetools>=5.3.0` and `pydantic>=2.0.0`.
- `README.md` — Project structure updated.
- `tests/README.md` — Test file table updated.

### Fixed
- **Risk Sizing Cache Staleness** — The per-entry timestamp-dict in `risk_sizing_service` used a lazy-expiry scheme that never actually evicted old entries. The new TTL cache enforces global expiration on every access, so stale ATR values no longer persist indefinitely.

## [2.0.0] - 2026-04-19

### Added - Phase 1: Risk-Adjusted Scoring
- **IV-Adjusted Return** — Annualized return normalized by implied volatility to filter dangerous low-IV scenarios
- **Theta/Delta Risk Ratio** — Daily income per unit of directional risk
- **Expected Value Calculation** — Probability-weighted outcomes using delta as PoP approximation
- **Capital Efficiency Score** — CSP optimization based on capital usage vs account size
- Enhanced scoring weights for CALLs and PUTs (see SCORING.md for details)

### Added - Phase 2: IV Environment & Earnings Integration
- **30-day Rolling IV Rank** — Tracks implied volatility history per ticker with color-coded badges (🔴 🟡 ⚫ 🟢)
- **Dynamic Screening Profiles** — Auto-detects weekly/monthly/quarterly by DTE with optimized parameters
- **Yahoo Finance Earnings Integration** — Free earnings data via yfinance (no API key), background refresh every 6 hours
- **Earnings Warnings** — Visual badges with score penalties (-30% today, -15% 1-3 days, -5% 4-7 days)
- **New API Endpoints:** `/api/earnings/status`, `/api/earnings/refresh`, `/api/earnings/update/<ticker>`, `/api/earnings/pending`
- **New Database Tables:** `iv_history` (45-day rolling IV), `earnings_calendar` (earnings dates)
- **New Service Module:** `api/services/iv_earnings_service.py`

### Added - Phase 3: Macro Regime & VIX Detection
- **VIX Market Regime** — Uses yfinance by default, with optional enrichment when explicitly enabled; adjusts delta targets by regime
- **Macro Regime Detection** — FRED-powered economic context (rates, credit stress, growth, inflation) with score multiplier (0.80x–1.05x)
- **New API Endpoints:** `/api/options/vix-regime`, `/api/macro/regime`, `/api/macro/cache/status`, `/api/macro/cache/clear`

### Added - Phase 4: Earnings Pipeline Restoration & UX Enhancement
- **Multi-Source Earnings Fetching** — Four-layer fallback (get_earnings_dates → stock.info → Calendars → earnings_dates)
- **Underlyer Extraction** — Resolves option contract names to stock symbols (e.g., `AAPL260508C195` → `AAPL`)
- **Shared DB Instance** — All services use `app.config` database, eliminating connection leaks
- **Global Refresh Button** — Dashboard header button triggers background update for all active symbols
- **Ticker-Level Refresh** — Per-ticker refresh icons next to earnings badges in positions table
- **Earnings Status Indicator** — Real-time badge showing background worker state (RUNNING/STOPPED/REFRESHING)
- **Premium Summary Renaming** — Renamed `displayEarningsSummary` to `displayPremiumSummary` to avoid confusion

### Added
- **FRED API Key Configuration** — Added `FRED_API_KEY` to `.env.example` with setup instructions
- **yfinance VIX Fallback** — VIX data fetched from yfinance (`^VIX`) when optional enrichment is unavailable
- **Thread Optimization** — Replaced CPU sleep loops with `threading.Event.wait()`
- **Graceful Shutdown** — `atexit` handlers stop background threads cleanly
- **Path Resolution** — Database path always resolves relative to project root

### Fixed - TVScreener Integration
- Removed invalid `StockField.SYMBOL` (symbols auto-returned by TradingView API)
- Changed `IV_PERCENTILE` to `VOLATILITY` (field doesn't exist in tvscreener)
- Updated filtering to use `StockField.VOLATILITY >= min_iv_rank / 100`

### Fixed - Earnings Data Fetch (yfinance)
- Added `_strip_moomoo_prefix()` helper — Converts moomoo format (`US.UBER`) to plain format (`UBER`)
- Fixed UBER and similar tickers failing yfinance lookups

### Fixed - Stability & Reliability
- **Return Type Standardization** — Fixed list vs dict return types crashing `/roll-pressure` and `/alerts` routes
- **Credential Cleanup** — Removed hardcoded FRED API key from `.env`
- **Repo Hygiene** — Cleaned up stray files (`0.2.28`, `README.md.bak`, etc.)

### Added (Minor)
- **Connection Status Endpoint** — `/api/options/connection-status` for debugging connection cycling issues
- **Top Recommendations Endpoint** — `/api/options/top-recommendations` for multi-threaded ranked option analysis
- **Cash Status Endpoint** — `/api/options/cash-status` for CSP buying power calculation
- **Analytics Endpoints** — `/api/options/analytics/lifecycle` and `/api/options/analytics/leakage` for position performance analysis
- **Prefilled Close Endpoint** — `/api/options/prefilled-close` for rollover data prefill
- **Portfolio Roll Pressure & Alerts** — `/api/portfolio/roll-pressure` and `/api/portfolio/alerts` for position management
- **System Tasks Endpoints** — `/api/system/tasks`, `/api/system/tasks/<name>/restart`, `/api/system/tasks/<name>/status` for background task management
- **LLM Suggestions Endpoint** — `/api/llm/suggestions` for AI-driven strategy recommendations

### Changed
- **Dependencies:** Added `yfinance>=0.2.28` to requirements.txt
- **Error Logging:** Optional enrichment VIX failures now logged as DEBUG (not WARNING) for graceful degradation

---

## [1.0.0] - Initial Release

### Features
- Portfolio Dashboard with positions, cash balance, and margin metrics
- Wheel Strategy focus with OTM analysis for CSPs and CCs
- Options Rollover manager for rolling positions approaching strike
- Order Management (create, execute, cancel from browser)
- Real-time OpenD connection status
- Auto-launch capability for Windows
- SQLite database for order tracking
- Docker Compose setup for containerized deployment

### API Endpoints
- System health and OpenD status
- Portfolio summary and positions
- Options analysis (OTM, stock prices, expirations)
- Order management (CRUD operations, execution, rollover)

### Technical Stack
- Python 3.10+ with Flask
- Moomoo OpenAPI for market data
- SQLite database
- Bootstrap 5 frontend
- Docker support

---

## Migration Guide

### From 1.0.0 to 2.0.0

1. **Install yfinance:**
   ```bash
   pip install yfinance>=0.2.28
   ```

2. **Database Migration** — Automatic on first run:
   - `iv_history` table created automatically
   - `earnings_calendar` table created automatically
   - Indexes created for performance

3. **Restart Application** — Background earnings updater starts automatically

4. **Verify Earnings Status:**
   ```
   GET http://localhost:8000/api/earnings/status
   ```

### No Breaking Changes
All existing functionality remains unchanged. New features are additive and backward compatible.

---

## Version Numbering

This project follows [Semantic Versioning](https://semver.org/):
- **MAJOR** — Breaking changes to API or database schema
- **MINOR** — New features, backward compatible
- **PATCH** — Bug fixes, documentation updates

Current version: **3.0.0** — Intent refinement: watchlist-focused premium velocity scanner
