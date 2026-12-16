# Shortlist scoring contract

The dashboard is a watchlist-only, signals-only shortlist. Moomoo/OpenD is the
only source that can create an actionable candidate. External earnings data can
classify risk or demote a Moomoo candidate; it cannot create one. Signals rank
by executable return on deployed capital so the shortlist reflects the 5x goal.

## Qualification before ranking

`core/wheel_decision.py` applies the selected immutable preset and hard-blocks:

- invalid strike, expiry, DTE, option type, or source;
- non-positive/one-sided quotes and crossed markets (`ask < bid`);
- missing, invalid, or stale Moomoo `update_time` while the US market is open;
- spread, bid premium, liquidity, IV/Greeks, DTE/OTM, cash, or share failures;
- absolute option delta outside the selected preset's inclusive target ± tolerance band;
- CSPs that do not fit true available cash after reserved short-put collateral;
- CSPs that exceed the preset's per-underlying account exposure cap (stock market value plus existing and proposed short-put collateral; the current cap is 25% for every preset);
- covered calls without unencumbered 100-share lots.

A locked market (`ask == bid`) is valid. Margin buying power is displayed only;
it never establishes CSP capacity. When account value or current underlying
exposure cannot be verified, the CSP cap fails closed. Multi-contract
recommendations are reduced to the remaining per-underlying room.

A hard-gate-passing candidate receives:

- `quality_tier=qualified` when spread, open interest, and volume meet the
  preset's existing ideal values; otherwise `marginal`;
- an event tier: `event_safe`, `event_not_applicable` for broker-verified ETFs
  and indexes, `earnings_before_expiry`, or `event_unknown`;
- a safe backend `recommended_contracts` quantity. Zero cash/share capacity
  produces zero, never an invented one-contract ticket;
- `max_contracts` is the hard per-candidate ceiling after the preset cash
  budget and per-underlying exposure cap. `recommended_contracts` is sized
  separately and may be lower;
- machine-readable blockers, rationale, source, broker timestamp, and UTC
  fetch timestamp.

## Canonical math

The executable bid is the only ranking premium. DTE is whole calendar days from
the current `America/New_York` market date to the contract expiry, independent
of the host machine's timezone:

```text
bid_premium_per_contract = bid * 100
premium_velocity_per_day = bid_premium_per_contract / DTE
```

The midpoint is carried separately:

```text
limit_target_per_contract = ((bid + ask) / 2) * 100
```

It is labelled **limit target — not guaranteed** and is never used to outrank a
candidate. Capital-normalized executable return is:

```text
capital_velocity_per_day = bid_premium_per_contract / (capital_base * DTE)
annualized_return = capital_velocity_per_day * 365 * 100
```

For CSPs, `capital_base = strike * 100` (secured cash). For covered calls,
`capital_base = stock_price * 100` (covered underlying value). The legacy
per-contract `premium_velocity_per_day = bid_premium_per_contract / DTE`
remains visible and breaks capital-velocity ties.

Delta-based POP, expected-value proxy, IV adjustment, and Greeks diagnostics
are heuristics, not calibrated probabilities, expectancy, or profitability
evidence, and none of them can outrank a capital-velocity result.

The compact composite score (and the sub-scores that fed it) was **removed on
2026-09-20**: it could never gate or reorder a candidate, and a risk-flavoured
number that cannot affect the outcome only implies influence it does not have.
Delta is a qualification gate, but does not affect ranking among candidates that
pass it. Quality/event tiers, IV rank, and the midpoint remain display-only; the
ordering contract above is unchanged.

Preset delta qualification uses `abs(delta)` for puts and calls and accepts the
inclusive interval `[max(0, target_delta - delta_tolerance),
min(1, target_delta + delta_tolerance)]`. Candidates outside it receive the
`outside_delta_band` blocker. The active immutable presets are v10; the delta
band and per-underlying exposure-cap changes were versioned rather than silently
changing v5/v6 behavior.

## Deterministic ordering

After hard gates, the backend sorts candidates by:

```text
descending executable return on deployed capital per day
→ descending executable-bid premium velocity per day (tie-break)
→ canonical ticker
→ expiration
→ strike
→ option type
```

Quality tiers remain display-only labels and never reorder the shortlist. The event tier
never changes `rank_key`, but the CSP tail-risk gate (above) can make a new put
research-only, which sorts it after actionable picks. The explicit repair-call policy independently gates earnings risk. Delta controls eligibility only and does not rank qualifying signals.
The midpoint and composite score are never part of the sort key.

The existing underlying-diversity safeguard is applied after this ordering,
extended with a portfolio-aware concentration guard: an underlying you already
have open short options on receives at most ONE new pick (not the standard
cap), and each candidate carries `existing_exposure_contracts` for display.
The browser displays the backend fields and performs no ranking or premium math.

### Authoritative order of precedence (as-implemented)

The single authoritative sort is `api/services/recommendation_ranking.py::rank_key`.
After hard gates it orders purely by capital return:

```text
1. capital velocity — executable return on deployed capital / day
   (capital_velocity_per_day: bid premium / (strike × 100 × DTE) for CSPs;
    bid premium / (stock_price × 100 × DTE) for covered calls)
2. premium velocity — executable-bid premium / day (tie-break only)
3. canonical ticker, then expiration, then strike, then option type
```

Quality tier labels do not gate or influence ordering. Repair calls
independently require `event_safe` earnings (fresh and successful, dated after
expiry) or broker ETF/index classification.

CSP tail-risk gate (owner decision 2026-10-23). A new watchlist cash-secured put
is research-only (visible, not copyable, zero contracts) when the quoted premium
does not show its main tail risk:

| Order | Condition | `risk_gate` code |
|---|---|---|
| 1 | Underlying is in `leveraged_etf_tickers` (daily-reset leveraged or inverse ETF) | `leveraged_etf` |
| 2 | Single stock whose earnings date is on or before expiry | `earnings_before_expiry` |
| 3 | Single stock whose earnings date is unknown, stale, or failed | `earnings_unknown` |

`event_safe` stocks and non-leveraged ETFs/indexes pass. The gate is a hard gate
before ranking: research-only picks sort after actionable picks by the existing
`(research_only, rank_key)` sort, and `rank_key` is unchanged. Covered calls are
not gated. A held short put may still roll into a gated contract: roll-target
selection and copy-time ticket validation accept `copy_eligible: false` when
`risk_gate` is set. The scan sets `risk_gate` only on picks that were copyable
before the gate, so a cash-short pick never becomes a roll target. Rationale: in
the owner's reconciled broker history the largest losses came from share losses
after assignment and from short puts on a 3x ETF, not from the premium side. The midpoint and composite score are
intentionally absent from the key: they may qualify or explain a candidate,
never break a velocity
tie. Review item S03 is RESOLVED on both halves: the ranking decision (owner
decision: capital return primary, as implemented in `rank_key`) and the
actionability/state-table half (implemented as the read-time session/coverage
resolution in `core/run_model.py` plus the copy revalidation endpoint
`/api/run/copy-check` described below).

### State / action table

The run-state and copy (manual ticket) contract in one table. “Copy” always
means a read-only clipboard draft — no order is ever placed by the app.

| Run state | market_state | Copy? | Ticket meaning |
|-----------|--------------|-------|----------------|
| `ready` + tradeable (fresh, complete) | open | Yes | live explicit limit draft on the current broker quote |
| complete coverage + copy-eligible broker candidate (normally `planning`) | closed | Yes, after OpenD confirmation | staged for US market open; premium labelled last broker quote, “verify live quote at open” note |
| `ready` but not tradeable (coverage incomplete or quotes stale while open) | open | No | review-only; blocked by missing/stale quote gate |
| session unknown (no broker quote evidence in the run) | any | No | review-only; cannot even confirm the market session |
| holiday-shortened (scheduled-open by wall clock but quotes not fresh) | open-expected | No live | live blocked; staged only after a successful copy-time OpenD confirmation |
| `planning` (preflight infeasible / persisted broker snapshot fallback) | any | No | review-only; verify then re-refresh — do not stage |
| incomplete or unknown coverage | any | No | review-only; coverage blocks both live and staged drafts |
| any state with yfinance fallback | any | No | review-only (non-Moomoo provenance) |
| any state, insufficient capacity | any | No | review-only (zero capacity → zero recommended contracts) |
| any state, research-only mode | any | No | signals only |

This table is the implemented read-time copy gate. `core/run_model.py`
classifies the session (`open` / `closed` / `holiday_shortened` / `unknown`)
and coverage truth (`complete` / `partial` / `planning_quota` / `unknown`) on
every read, `compute_signal_eligibility` labels each signal `live` / `staged` /
`review_only`, and `api/routes/run.py::evaluate_copy_check` revalidates against
the current snapshot plus live OpenD evidence immediately before any clipboard
write — a run that changed between load and click requires a second click, and
persisted fallback evidence cannot authorize staging. The stored run status alone
does not determine copy permission: complete closed-market runs normally have
`planning` status and may stage; quota-limited planning runs may not. Staging
happens only in `SESSION_STAGED_STATES`, with copy-time OpenD confirmation.
The copy-time market-open test uses the broker quote time (`update_time`,
US Eastern). The time at which the app read the quote is not evidence of an
open market.

Each allowed ticket surfaces event risk (`earnings_before_expiry`, unknown
event) as a warning in both the dashboard card and clipboard text — never
silently dropped. Earnings overlap does not hard-block CSPs or income calls
or affect shortlist ordering. Repair calls must pass their separate earnings gate.

## Capital-aware sizing on every pick

CSP capacity is computed from true available cash after reserved short-put
collateral (`cash_available_for_csp`). Each pick displays: cash required,
income at the recommended size (recommended contracts × executable bid),
cash remaining after the trade, and — when portfolio history exists — what
percentage of the daily pace to the preset's growth target this trade covers.

## IV rank and percentile (display-only)

Both read the same history series, and that series is the point: `iv_history`
receives one row per scored contract, so a single scan writes dozens of
same-day observations carrying each strike's own IV. A rank taken over that pile
measures the strike skew and how often the user refreshed, not the underlying's
IV regime. `IVEarningsService._daily_atm_series` therefore collapses raw rows to
one sample per calendar day — the observation whose strike is closest to the
underlying price, falling back to that day's median IV when no row carries
usable strike/price (legacy pre-v12 rows). Rows without a timestamp each count
as their own sample so older history still contributes.

```text
iv_rank       = (current - min) / (max - min)   over the daily series + current
iv_percentile = share of daily samples strictly below current
window        = IV_RANK_WINDOW_DAYS (365)      minimum = IV_RANK_MIN_DAYS (10)
```

`iv_status` carries `insufficient_history` when fewer than 10 daily samples
exist (or there is no database): the score adjustment is then 0 and the UI shows
"IV n/a — insufficient history" rather than a fabricated neutral 50% rank. That
is deliberately distinct from `normal` with a 0.5 rank, which means history *was*
observed and its range was flat — real information, namely "no information".
The rank and percentile are display-only: neither feeds
`capital_velocity_per_day`, `quality_tier`, `event_tier`, or `confidence_score`,
so they cannot reorder the shortlist. IV history retention is 400 days
(`DEFAULT_RETENTION_DAYS`) — enough headroom for the 1-year window, which the
previous 45-day cap silently truncated.

## Exit playbook (open positions)

`core/exit_playbook.py::evaluate_exit` assigns each open short option one
deterministic verdict — HOLD, TAKE_PROFIT, ROLL, or CLOSE — with ranked
reasons. First matching rule wins:

1. CLOSE — earnings land before expiry while ITM or within 5% OTM.
1b. CLOSE — ex-dividend lands before expiry on an ITM short CALL: assignment
   before ex-div is likely, so the shares are called away before the dividend
   is captured (roll past ex-div or close). Dividends drive early exercise of
   calls only, so a short PUT never triggers this rule; a call within 5% OTM
   gets a context note and no verdict.
2. CLOSE — deeply ITM beyond the preset threshold (default 15%).
3. CLOSE — |delta| breaches the exit level (default 0.65).
4. TAKE_PROFIT — ≥ 50% of entry credit captured (entry credit from Moomoo
   `avg_cost`; unknown credit disables this rule and the loss stop, never
   fakes either).
4b. CLOSE — loss stop: captured ≤ −100% of the entry credit, i.e. the mark
   reached 2× the credit taken in. Fires *before* the roll window so a losing
   position cannot be quietly rolled instead of closed.
5. ROLL — DTE entered the roll window (default ≤ 21) while safely OTM, and only
   when a fresh eligible same-side target exists. The target contract is named;
   without one, ROLL is suppressed and the position remains HOLD.
6. HOLD — otherwise; proximity/decay notes ride along.

Verdicts are computed in `score_existing_position` at refresh, serialized on the
published run's held-leg actions, and rendered on each Next Actions card with the
leg's facts (credit versus mark, delta, DTE, earnings) as of that refresh. A
CLOSE (including the loss stop) is shown most prominently, then ROLL and
TAKE_PROFIT. ROLL targets are visible beside the verdict and included in the
manual copy ticket. A ROTATE verdict was removed: it needed a prospective fee
schedule the app never had, so it could not fire. Fresh candidates come
only from the latest published run; stale, ineligible, or different-side quotes
cannot justify a transition. No automatic orders are sent.

Held-position bid/ask/last and Greeks are copied from the Moomoo option market
snapshot already fetched with the portfolio; no extra option-chain request or
synthetic Greek estimate is used. The API includes fetch/update timestamps.
When Moomoo omits delta, it remains `null`, `greeks_source` is `missing`, and
the position carries an explicit warning; the delta-based close threshold is
skipped rather than treating missing data as a measured zero.

Two deliberate scope notes. "Captured" is **signed**: a negative value is a loss
on the short, which is what makes the loss stop arithmetically possible (a zero
floor would make it unreachable). Ex-dividend modelling covers the *date*
(yfinance, through the earnings enrichment) but not the *amount*, so the rule
keys on "ITM with ex-div before expiry" rather than the exact
extrinsic-value-vs-dividend comparison that decides early exercise; fabricating
a payout figure would violate the broker-truth contract.

Exit thresholds are explicit in every preset (v10): `exit_profit_take_pct`
(50), `exit_stop_loss_pct` (-100, the mark reaching 2x the entry credit),
`exit_delta` (0.65) and `exit_deep_itm_pct` (15), beside the per-preset
`roll_dte`. They reach the scorer through the preset's screener profile
(`core.position_scorer.exit_thresholds_from_context`). A prior replay
statement that the loss stop and early roll flipped the published-pick edge
from negative to positive is **withdrawn**: it relied on an exit-cost unit
error (per-share buyback deducted against per-contract credit) found and
fixed in Phoenix P1. The values are the former defaults, unchanged across
presets until the corrected replay gives evidence to differ.

### Promotion gate (Phoenix P8)

No ranking, sizing, or exit change reaches production on narrative evidence.
The offline replay (`tools/replay_signals.py`) is the single gate: a rule or
exit policy is promotable only when its report carries `confirmed: true` —
for the walk-forward verdict, at least 8 resolved out-of-sample cohorts
with the 90% interval lower bound above 0 and excess beating both POOL and
SPY on the same cohorts; for exit policies, chosen by at least 8 resolved
folds with pooled out-of-sample excess above the matched hold path. Eight
cohorts is a floor, not proof. Promotion additionally needs independent
review and explicit owner sign-off recorded with the change; a failing
candidate stays research-only and its results are kept, not deleted.

A post-assignment share stop is only a replay study (`tools/replay_wheel.py`,
"Post-assignment share stop"): it measures selling assigned shares at the first
close 10/15/20% below the assignment strike while no call is open. The app
applies no such rule.

## Entry timing guidance

Each scan payload carries server-computed intraday advice
(`core/utils.entry_window_advice`): avoid the first 15 minutes (spread
blowout) and final 30 minutes (MOC/pinning), midday is fair, mid-session is
good, outside hours the app directs you to stage limit tickets. Earnings risk
before entry is already enforced by event tiers.

## Growth: account size vs investment performance

One portfolio snapshot is persisted per completed run (NAV, cash, reserved
collateral, full position book) in the same transaction as the decision that
used it. `GET /api/portfolio/history` serves two deliberately separate measures:

- `pace` — the **account size** milestone (`core.growth_mode.growth_pace`):
  baseline, target (`baseline × target_account_multiple`) and progress. Any
  deposit can move it. Its unadjusted annualized pace, ETA and
  `required_premium_per_day` are retired (returned `null`): a deposit could be
  annualized into a fabricated growth rate, and with no target date there is no
  independently defined daily premium requirement.
- `investment` — **investment performance** (`core.growth_accounting`): chained
  Modified-Dietz returns over persisted NAV intervals after removing dated
  external capital movements (deposit minus withdrawal, time-weighted). A $40k
  deposit into a $10k book reports `1.00×` (including when the deposit is dated
  on the first observation day), a withdrawal alone leaves it unchanged, and a
  real loss stays below `1.00×`. A movement dated on an interior observation day
  is charged to exactly one interval, never two. When the ingested cash-flow
  backfill does not span the window, or a capital movement is undated,
  unreadable in amount, or in another/unknown currency, the multiple is `null`
  with a named `gaps` reason — unknown, never an unadjusted ratio.

The dashboard shows both, labels which is which, and never presents gross
premium as progress toward the goal. Strategy evidence for the ranking itself is
served by `GET /api/run/strategy-evidence` from the offline replay report and is
display-only.

## Actionability

One manual refresh creates one immutable `WheelRunSnapshot`. `/api/run` returns
the last successful snapshot and recomputes effective freshness on every read;
it never rewrites stored history. A run is tradeable (live, executable-now) only
when it is `ready`, complete across the watchlist union, current, and
error-free.

Any candidate that is `qualified` **or `marginal`**, has Moomoo provenance (not a
yfinance fallback), and a positive backend `recommended_contracts` is
`copy_eligible` at the candidate level. The run must also have complete coverage
and pass read-time and copy-time evidence checks. An Australia-based
trader can prepare eligible tickets during US overnight hours:

- **Live run** (tradeable): the copied ticket is an explicit limit draft on the
  current broker quote.
- **Closed run with complete broker evidence** (normally `planning`): the ticket is *staged for US market open* — the premium
  is labelled as the last broker quote (not live) with a "verify live quote at
  open" note. Event risk (`event_unknown`, `earnings_before_expiry`) is surfaced
  as a warning in the ticket, never silently dropped.

Hard trust gates still block copy: incomplete or unknown coverage, crossed markets,
missing/stale live quote evidence, yfinance fallback, insufficient capacity, and research-only mode all keep
a signal review-only. Copy text uses the bid credit and the midpoint only as a
labelled non-guaranteed limit target.

During closed-market review, both CSP and covered-call lanes request the freshest
available last-session chain from OpenD first, then fall back to a persisted broker
snapshot only if OpenD fails. Complete closed-market broker reads publish `planning`
runs that may stage. Persisted fallback evidence remains review-only; it cannot
authorize staging. Staged tickets require copy-time OpenD confirmation and
verification of the live quote at market open before manual placement in Moomoo.

## Evidence and freshness

Every refresh assesses the complete supported watchlist union, even with zero
free CSP cash. Option-contract codes are unsupported underlying symbols and do
not enter the coverage denominator. Successful discovery with no contracts in
the expiry/OTM window counts as assessed (`no_contracts_in_window`); broker
failures keep coverage incomplete.
A failed discovery or a missing option quote gets one retry in the same
refresh. A symbol that still has no broker evidence is listed with reason
code `broker_data_unavailable`.

Contract discovery requests both option types in inclusive ranges of at most
30 days, once per symbol/range per US market date. Memory and SQLite reuse only
that exact date and covered window, including empty successful discoveries.
The preflight charges only missing ranges against `scan_discovery_budget_sec`
(default 900 seconds); quote freshness does not constrain static discovery.
Configured chain quota, spacing, single-flight gate, and adaptive back-off are
unchanged. Estimates do not guarantee latency. Fresh option snapshots follow
all discovery, in batches of at most 400 codes.

CSP scoring considers every expiry and every strike inside the preset DTE/OTM
window, replacing three-expiry sampling and the 20-strike target slice. Cash fit
labels candidates instead of pruning discovery or scoring: unaffordable picks
show required cash versus available cash, zero contracts, and review-only
eligibility. Cash-fitting CSPs form the first lane partition; unaffordable CSPs
follow. Each partition uses the unchanged capital-return-first `rank_key`.
Quality tiers, score, and midpoint never influence ordering. The event tier never changes
`rank_key`; through the CSP tail-risk gate it can make a new put research-only, which sorts
it after actionable picks. Portfolio
recovery comparisons use the best qualifying CSP across the full ranked set.
Net broker cash fields are already reduced for collateral and are not reduced
again; gross cash still subtracts open short-put collateral.

If the remaining CSP work cannot fit, the run retains covered-call analysis and
an explicit `scan_infeasible` rejection. Unassessed CSP symbols stay outside
coverage, the run is `planning`, and every signal remains review-only. There is
no partial CSP scan presented as the global top three.

Moomoo's `update_time` is preserved verbatim and parsed as
`America/New_York`. The adapter records a separate UTC fetch time for the
snapshot. Missing or invalid evidence fails closed while the market is open.
Aged snapshots remain visible for diagnosis but cannot copy.

This methodology does not claim positive expectancy. Persisted run snapshots
record versioned inputs, tiers, bid basis, blockers, and top-signal evidence for
observability and for the offline replay.

## Wheel desk policy (2026-10-11)

Preset v10 combines the v8 liquidity/cash/exit changes, the v9 repair policy, and explicit v10 exit thresholds.

| Value | Conservative | Balanced | Aggressive |
|---|---:|---:|---:|
| Maximum spread (%) | 15 | 20 | 25 |
| Minimum open interest | 100 | 75 | 50 |
| Roll window (DTE) | 21 | 10 | 5 |

Open interest is an independent hard floor. Volume is a quality warning;
`min_volume` is removed. All presets retain one cash-plan strike per ticker,
35% of free CSP cash per ticker, a 35% combined leveraged-ETF cap, and a 10%
reserve. The configured leveraged list starts SOXL, SOXS, MSTU, TSLL, CONL,
ETHU. Existing 25% account-exposure safety caps still constrain every CSP.
The sole allocator consumes published `csp_picks` in rank order, skips shares
below effective basis, and reports quantities, credit, capital-weighted daily
return, cash left, and named skips.

Covered-call economics use `(strike - effective_basis + bid) * 100`. A
nonnegative result is an income call/no-loss exit. Otherwise it is a repair
call: delta <= 0.20 and `event_safe` earnings (fresh and successful, dated
strictly after expiry; broker ETF/index exempt). A qualifying income call
suppresses repairs for that holding; rank_key within the eligible class is
unchanged. Repair loss-if-called is explicit.
A missing or non-positive cost basis cannot classify income vs repair: it is
a hard blocker (`basis_unavailable`) and the call is never copyable.
Threatened repairs (ITM, delta >= 0.40, or <=3 DTE within 2% of strike) get a
screened net-credit up/out ROLL, otherwise CLOSE. Profitable exit calls get
LET_ASSIGN in cases that would otherwise CLOSE. A covered-call TAKE_PROFIT
without a different qualifying follow-up is HOLD with a named reason.

Effective basis preserves broker avg_cost. Reconciled, account-scoped closed
option premium may reduce it only with current-refresh ingestion, known fees,
reconciled open shorts/stock lots, and measured history capability. G1 expiry
behavior remains unmeasured. Fills are pulled on every refresh (owner decision
2026-10-17), but inferred worthless expiries are disabled, so production uses
broker average cost with reasons. See `docs/broker-history-capability.md`.
Profit progress is actual premium captured;
unknown entry/mark is unavailable.

| Ticket kind | Copy-time evidence |
|---|---|
| open | Current run + qualified retained opening candidate; session/coverage gates; staged direct broker recheck; repair calls recheck delta, basis, and free shares |
| close | Current run + exact current broker short quantity + fresh direct broker bid/ask |
| roll | Close checks + qualified later-expiry target + call strike not lower + nonnegative fresh net credit (known fees deducted) |

All tickets remain manual text. Incomplete coverage, unknown session, stale
open-session broker timestamps, changed positions, and missing direct evidence
block copying. Closed-session 300-second age does not invalidate a roll target;
copy-time confirmation remains mandatory. Replacement-only contracts cannot be
copied as standalone opening tickets.
