# ORACLE offline research

Run from the repository root with the locked Python environment. The CLI never contacts OpenD.
It opens the source SQLite database in read-only mode and reads persisted evidence. It does
not initialize application or SDK logging, and importing `tools.oracle` has the same offline
contract. It does not change the scanner, copy checks, dashboard, strategy verdict or execution
service.

```sh
uv run --locked python -m tools.oracle --db options.db --prices _tmp/replay/prices.json --capture-chains
uv run --locked python -m tools.oracle --register
```

The second command registers the policy definitions, fee assumptions, leveraged list digest,
source hashes and lockfile hash without reading the account or prices. The effective
`leveraged_etf_tickers` must be a list of non-empty strings loaded once from a readable JSON
configuration; missing/empty explicit paths and malformed or wrongly typed configuration
exit 2 instead of using defaults.
Pass the printed file path to a later run with `--registration PATH`. Only publications
strictly after that UTC timestamp enter those simulations. Each book starts afresh. For each
account with post-registration publications, the accounting audit still covers its entire
fill, cash-flow and NAV history. A changed protocol requires a new registration.
This local checksum detects drift. A user with write access could backdate a registration.
There is no sealed holdout, independent timestamp authority or live forward verification.

Each invocation publishes a new UTC directory with a Markdown summary and JSON results
under `_tmp/oracle` or `--out DIR`. Keep the output private. Even without explicit account IDs,
financial figures, securities and dates can identify an account. Use a private directory
on a local filesystem that supports hard links. Keep sufficient space for growing history.
Stop invoking the tool to roll back. No scheduled task, service or schema change is required.

- Exit 0 indicates an exploratory run with at least one mapped session, or successful registration.
  Check settled counts, unknowns and abstentions before interpreting any result.
- Exit 1 writes an audit but lacks scoped publications after the cutoff or matching
  sessions. The database must contain publications with both environment and account
  identity. Daily Moomoo candles come from the existing [replay workflow](../tests/README.md).
  Missing prices never trigger a network request.
- Exit 2 indicates invalid inputs, mismatched registration or an I/O failure, including a
  corrupt archive object. No partial report is published. Valid content-addressed cache
  objects can remain after an error.

## What is measured

The CLI reads all scoped publications in one read transaction. It counts missing NAV links
and unknown fees, applies the existing account reconciliation and cash-flow coverage rules,
and reports portfolio growth separately from simulations. These checks do not certify
statements, complete fills or expiry encoding. The existing wheel replay supplies separate
assignment and covered-call path counts. Those paths overlap. Never sum them as one portfolio.

The durable run snapshots retain a subset of contracts. The existing scanner caps candidates
before publication. Only retained puts can be compared. The optional chain pass reads the
replaceable broker cache separately. Capture after refresh to preserve available versions.
It cannot recover overwritten chains or prove a chain was visible at a particular publication.
Compressed chains and the exact daily candle input use SHA-256 filenames in `archive/`.
Unchanged inputs are stored once. The report fingerprints the original run payloads.
Keep the source database for reproduction. Never substitute later chain data for a missing quote.

## Simulation assumptions

- One book per account and policy. The latest publication for a modeled entry session wins,
  including an incomplete or empty run. SPY dates approximate sessions. Pre-open decisions
  use that open, others use the next available open within four calendar days.
  A missing SPY day can shift entry. No next-open option fill is observed.
- Require complete coverage, a contract-specific fetch timestamp, broker time and sources,
  a confirmed `market_state` of `open` or `closed`, known eligible earnings, positive capacity,
  no blockers and positive stressed credit. During an open session the broker quote must be
  within `max_tradeable_age_sec`; a confirmed closed session relaxes only that broker-age
  check, while the contract fetch timestamp must still be fresh. The published control takes
  the first affordable published put matching the same gated pool. Current reranks by
  production velocity. Reverse takes the last. Pool samples one affordable contract
  deterministically. The JSON protocol defines all policies.
- The terminal bar of each daily candle series is withheld when its cache record lacks a
  UTC `fetched_at` capture time proving that session closed, or when capture was intraday.
  An expiry on a withheld bar therefore stays unknown until a later finalized cache confirms
  it. The optional replay workflow records `fetched_at` on new fetches and refetches legacy
  records without it; bars dated after capture are rejected. The wheel replay endpoint uses
  the same completed-session cutoff.
- One concurrent 100-share contract, held to expiry. Use the lesser of observed free CSP
  cash and the first positive cash from a complete publication plus simulated realised net.
  Incomplete publications never seed the starting budget. Simulate immediate liquidation
  of assigned shares at expiry. Capital stays locked through the expiry date. Missing exact
  closes or unresolved trades freeze that book and suppress totals. No early exercise,
  dividends, taxes, interest on idle balances or intratrade drawdown. Missing adjusted
  closes limit detection of corporate actions.
- Base credit subtracts a quarter of the spread from bid. Stress uses half the spread and
  double fees on the same trades. Fallback costs are USD 0.65 per option and USD 1 per
  stock sale. Stock and SPY use fractional matched collateral. The 4% simple annual carry
  is a hypothetical comparison. Cash itself earns zero. These are simulated dollar amounts,
  not whole-account returns. No policy is eligible for promotion.
- Features use closes strictly before the publication date in New York. Historical downside
  applies overlapping price ratios to the captured spot. The horizon approximates DTE in
  sessions. At least 60 windows are needed. Tail loss averages the worst 5%. Defensive
  adds a 30% gap with 5% hypothetical weight and requires positive trend and calmer
  volatility. These estimates are uncalibrated. Windows are not independent observations.
- Adaptive starts in cash. On each publication it considers policies with eight or more
  earlier settled trades. It maximises stressed excess over carry per capital-day after
  removing the best excess contribution. It keeps its own budget. This is exploratory
  walk-forward selection. Eight is a warm-up, and 100 trades is only a sample warning
  threshold. Neither establishes statistical significance.

Run `uv run --locked python scripts/ci_pytest.py tests/test_oracle.py -q` with synthetic data.

## Intraday coverage without candle history

The quote study is independent of expiry settlement. On each New York regular-session
day it takes the first ready, open publication before 14:30 with an affordable gated put.
It compares the highest and lowest ranked eligible contracts. For each one, it subtracts the
first observed matching ask and two option fees from the entry bid, using the 100-share
multiplier on prices. Both exit quote time and publication must fall 60–90 minutes after
entry publication. Exit quotes can come from a partial scan if the individual quote is
fresh and broker-sourced. A missing exit stays unknown. The study counts distinct pairs
with both quotes. Comparing unpaired medians can give a misleading ranking.
This measures short-horizon simulated liquidation cost, with no evidence of fills or
expiry profitability. Exit 1 can still include this study when no daily sessions map.
