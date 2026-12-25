# Tests

## Environment and gates

Use the canonical `.venv` and a local SQLite test database. Unit tests must not
require live OpenD, credentials, or paid data; the final manual smoke is the
only broker-dependent check.

```bash
uv run ruff check .
uv run ruff format --check .
uv run python scripts/architecture.py check
uv run python scripts/ci_pytest.py tests/ -q
npm test --silent
```

Stack HTTP smoke (no SDK, OpenD, or Docker needed):

```bash
uv run python verification/stack_smoke.py
```

Repository verification control (drives the real app through the e2e fixture
server; see `verification/features/README.md`):

```bash
bash verification/run.sh
```

Override the verification port with `VERIFY_PORT=NNNN`.

Browser-level smoke (requires the app running on 127.0.0.1:8000 and Playwright
chromium: `npx playwright install chromium`):

```bash
npm run test:e2e
```

The e2e suite (`tests/e2e/smoke.spec.js`) asserts the one-screen dashboard
scaffolds render (run strip, next actions, top
recommendations), the read-only signal is visible, and no execution-capable
controls exist. It does not require broker data — panels may show empty/error
states when OpenD is unavailable. Set `E2E_BASE_URL` to target another port.

Fixture-backed journeys start their own temporary database and test broker:

```bash
npm run test:e2e -- tests/e2e/preset-and-refresh.spec.js
```

These cover visible failure/quota reasons and recovery actions, retained
last-good results, a failed first refresh, API outages, rejected refresh requests,
and quota warnings on a narrow screen. `tests/e2e/strategy-lab.spec.js` clicks the
explicit Strategy lab scan and asserts all three research lanes render with no
copy/ticket/order control. No live OpenD or production database is used by these
fixtures.

Focused shortlist checks:

```bash
uv run python scripts/ci_pytest.py tests/test_connection.py tests/test_wheel_decision.py tests/test_score_regression.py tests/test_presets.py tests/test_portfolio_context.py tests/test_recommendations.py tests/test_run_model.py tests/test_wheel_parity.py tests/test_routes_options.py tests/test_routes_run.py -q
npm test -- tests/frontend/top-recommendations.test.js
```

Strategy lab checks:

```bash
uv run python scripts/ci_pytest.py tests/test_strategy_lab.py tests/test_routes_strategies.py -q
npm test -- tests/frontend/strategy-lab.test.js
npx playwright test tests/e2e/strategy-lab.spec.js
```

## Manual Windows/OpenD smoke

Before implementing the contract-directory scan redesign, run the query-only
capability gate with OpenD logged in during a closed US market:

```powershell
.venv/Scripts/python tools/probe_option_chain_cost.py --group All
```

It measures one 7–35 DTE ranged chain query per sampled underlying (2–3 group
members), then exactly one snapshot request for 400 distinct option codes.
Record row counts, expiries, elapsed times, populated quote fields, and the
decision in `docs/acceptance-runbook.md`. Exit 0 means the measured gate passed;
exit 1 means no-go; exit 2 means blocked/unmeasured. An open-market pass cannot
establish closed-market capability. No account balances or orders are queried.

### Signal replay and return reconciliation (query-only)

Both tools read `options.db` read-only and write private output to the git-ignored
`_tmp/` folder. No SDK log path must be set first: the app redirects the moomoo SDK
client log to `logs/moomoo_sdk/` by itself when the default AppData location is not
writable. Set it anyway to keep every SDK log inside the repository:

```powershell
$env:APPDATA = "$PWD\_tmp\appdata"
.venv/Scripts/python tools/replay_signals.py --yf-check   # first run fetches daily candles
.venv/Scripts/python tools/replay_signals.py --no-fetch   # later runs use the candle cache
.venv/Scripts/python tools/verify_returns.py
```

Re-run the replay after each Friday expiry: each run adds the cohorts whose
contracts have expired. The replay verdict stays `inconclusive` or `negative`
until at least 8 out-of-sample cohorts resolve. The candle fetch checks the
30-day historical-candle quota first. `verify_returns.py` compares the app's
P&L with an independent recomputation from raw deals. Differences on the same
day usually come from after-hours mark changes since the last snapshot.

The replay also writes a **SIMULATED wheel lifecycle** section to `report.json`
(`wheel_lifecycles`) and `report.md`. It uses the same commands and price cache.
It adds no provider, subscription, or package. Keep data access within existing
free entitlements; this tool does not purchase or upgrade market data.

Each published CSP starts an independent one-contract path. Expiry below the
strike buys 100 shares at the strike in the model. After assignment, the model
uses the first later published covered call for the same environment, account,
and ticker, in persisted order, with strike at least the original put strike.
Calls expire or sell the shares at their strike when in the money. It repeats
until call-away or the end of the cached history. Repair calls and rolls are
outside this measurement policy. The production call-selection rules stay as is.

The report shows premium plus share P&L, estimated fees, three slippage cases,
capital-days, and stock/SPY comparisons on the same dates and starting capital.
It charges the calibrated stock-sale fee estimate on both assignment purchase
and call-away sale. Fees use fills from the path's account/environment; missing
samples use the labeled replay fallback. Open shares use the final broker close;
open options without marks have unknown P&L. Missing settlement candles and
detected corporate actions also produce unknown results. Missing account scope,
broker provenance, or quote time excludes evidence with a counted reason.

These are hypothetical paths using captured quotes, not verified fills or a
portfolio backtest. Paths can overlap: do not sum their P&L. Dividends, interest,
taxes, and early exercise are excluded. Sparse captured calls limit coverage;
the tool does not fabricate missing quotes. This section leaves the predeclared
CSP walk-forward verdict and the G1 production capability gate unchanged.

Offline verification uses synthetic SQLite history and cached prices through
the real CLI, including a byte-for-byte check that the input database stays
unchanged:

```bash
uv run python -u scripts/ci_pytest.py tests/test_replay_wheel.py tests/test_replay_signals.py -q
```


1. Start OpenD, log in, launch the app, and confirm the operational strip shows
   the environment, read-only state, market state, run status, coverage, and
   quote age.
2. Toggle dark and light modes and confirm text, signals, warnings, and the
   OpenD connection indicator remain readable.
   Check the dashboard at 320px and 1440px: section links and controls remain
   usable, long tables scroll inside their panels, and the page has no
   horizontal overflow. Tab to the skip link and activate it to reach the
   dashboard. Open and close Growth, Outcomes, and Watchlist using the keyboard;
   confirm the disclosure indication updates and run warnings remain visible.
3. Confirm the effective watchlist is the complete supported canonical union,
   with option codes listed as unsupported. A feasible refresh assesses every
   underlying at any cash balance. Compare cold/warm chain-call counts; a warm
   same-US-date refresh should use zero new discovery calls. Successful empty
   windows count as assessed; broker failures keep coverage incomplete.
   Unaffordable CSP picks show required versus available cash with zero
   contracts and copy blocked. Over-budget discovery publishes planning,
   retains covered-call diagnostics, and explains the discovery budget.
4. Refresh `/api/run` from the dashboard. Confirm one immutable last-good
   snapshot remains visible while a refresh is in flight or fails. If a
   refresh fails, confirm its error and retry guidance are visible above the
   signals, including before the first completed run. Recover OpenD and refresh;
   confirm the failure warning clears. Interrupt the app/API connection and
   confirm a communication warning appears while displayed cards remain.
   While refreshing, confirm the named broker step and elapsed time update
   without suggesting a precise completion percentage. Stop the app during a
   refresh, then restart it: the interrupted attempt should be failed with
   retry guidance, and the last completed snapshot should remain unchanged.
   When the US market is closed, confirm the scan still produces CSP and
   covered-call candidates from fresh OpenD last-session chains (or persisted broker fallback)
   and labels the run `planning`.
5. Compare each card's executable bid, bid premium velocity, midpoint
   **limit target—not guaranteed**, DTE, spread, OI/volume, cycle/annualized
   yield, source, broker timestamp, and UTC fetch time against Moomoo.
6. Confirm cash-fitting CSPs precede research-only CSPs; within each partition,
   ordering is descending executable capital return per deployed dollar
   per day, then bid premium velocity and ticker/expiry/strike/option-type;
   quality/event tiers, midpoint, and composite score cannot reorder cards.
7. Confirm any copy_eligible card (qualified or marginal, Moomoo-sourced, positive
   `recommended_contracts`) can copy. When the run is live-tradeable the ticket is an
   explicit limit draft on the current quote; when US markets are closed or the quote
   is stale the ticket is staged for US open (premium labelled as the last broker quote,
   "verify live quote at open", and event-risk warnings). Hard gates still block copy:
   crossed markets, missing/stale quotes while open, yfinance fallback, insufficient
   capacity, and research-only mode. Copied quantity is the backend
   `recommended_contracts`. A closed-market ticket is staged for manual placement
   before/at the US open; verify the live quote before placing it in Moomoo.
8. Confirm net broker available cash controls CSP affordability directly; gross
   cash subtracts reserved short-put collateral once. Margin buying power is display-only.
9. Confirm the Outcomes panel (below the growth panel) renders from local SQLite
   without an OpenD gate: totals (sample size, coverage %, measured/unknown/pending
   counts, realized option-leg net outcome, capital-dollar-days, net bp/day, avg slippage), the four
   per-preset/DTE/ticker/event-tier summary grids, and the contract drill-down where
   each quoted-vs-filled row expands to its supporting fill transactions. `Pull
   broker fills` is a manual write path and is query-only (rate-limited, `502` on
   broker failure). Each refresh also pulls fills, query-only; with no fills the
   panel shows empty states, never fabricated outcomes.
10. Confirm no UI or API path places, unlocks, cancels, or modifies an order.
11. Verify signal yield is labelled gross premium, outcome efficiency is a rate
    (e.g. $73 / ($7,000 × 31 days) = 3.36 bp/day, not $0.00/day), and Growth
    separates account size from flow-adjusted investment performance: a deposit
    raises the size progress but not the investment multiple, and an uncovered
    cash-flow window shows "unknown" with a named reason. Block history and
    journal API reads after a successful load: stale investment/contribution/
    counts must clear and history must say unavailable, not imply deletion. Restore the API and
    confirm the persisted values reappear. Restart against the same private DB
    and configured account; verify saved NAV, fills, fees, cash flows and links
    against a private backup. Never commit that backup or broker exports.

If OpenD is unavailable, record the blocked manual-smoke result rather than
substituting simulated production portfolio or quote data.

Startup and refresh responsiveness checks:

- With a saved run, throttle the account request in browser developer tools.
  Confirm recommendation cards, run status, and the refresh control work while
  the account panel is still loading. Opening the dashboard must not start a scan.
- With stale earnings/ex-dividend context and a slow external provider, refresh
  manually. Confirm the broker scan starts after at most the three-second event
  wait budget. Missing or stale event context stays labelled; quote and coverage
  copy gates still apply. Repeat the refresh and confirm pending provider work
  is not duplicated.

## Wheel desk smoke

1. Run the query-only history probe and record G1 evidence in
   `docs/broker-history-capability.md`; do not enable inferred expiry behavior
   from synthetic fixtures or missing deal rows.
2. Refresh with logged-in OpenD. Scan status/warnings stay first; Next actions
   summarize live/staged/blocked tickets, optional cash, and HOLD/WAIT decisions,
   then show each held short, free share lot, odd lot, and combined cash plan.
3. Check v10 liquidity floors, one strike per ticker, 35% ticker/leveraged caps,
   10% reserve, and named underwater-holding skips against broker cash.
4. With the market closed, copy a staged close/roll and combined cash plan.
   Confirm every leg is checked, close ask/open bid are fresh, changed quantities
   and debit rolls block, and the ticket says to place manually in Moomoo.
5. Compare repair delta/earnings/loss-if-called, no-loss assignment economics,
   and campaign basis confidence/reasons with broker evidence. G1 pending means
   Moomoo average cost; no adjusted-basis claim may appear.
6. Verify HOLD/WAIT reasons, unknown measured win rate, invalid-NAV filtering,
   outcome expiry/assignment labels, and persistent growth baseline. No order,
   cancel, modify, or unlock control may appear.

## Strategy lab smoke

1. With OpenD logged in, open Strategy lab and run one scan. Confirm the
   watchlist group name, scan time, and the three lane headers.
2. Confirm every card shows a Moomoo quote time and a cost/credit metric, and
   that the section has no copy, ticket, or order control.
3. Open the skipped-symbol disclosure. Every watchlist symbol without a signal
   must name a reason (for example `not_index`, `no_move`, `not_stretched`, or
   `stale_price` during a live session). After the US close, same-day expiries
   are excluded and the lane's skip reason says so.
4. Confirm a wheel refresh does not trigger the strategy scan: no strategy
   contract-directory or option-quote reads appear in the refresh log.
