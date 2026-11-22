# Honest unknown outcomes

User-visible behavior: outcome summaries report unmeasured totals as
`unknown`, never as `$0.00`. The Outcomes headline is "Option-leg net
(realized)" with a note that share results are in Account P&L, and the
net-per-capital-day rate uses the same measured records in its numerator and
its denominator. Signal cards do not color gross yield green: they say the
rank is gross premium, not expected profit.

## Sub-features

- Unmeasured totals shown as `unknown`, not `$0.00`
- Outcomes headline names realized option-leg net
- Signal cards label rank as gross premium, not expected profit

## How to get to it (user POV)

1. Open the dashboard Outcomes and Account P&L areas.
2. Where a total cannot be measured (missing history, failed read), the label
   says `unknown` — and no card is colored as profit without realized basis.

## Driving it with the control

Driven in the browser by `tests/e2e/return-labels.spec.js` (run
`npm run test:e2e -- tests/e2e/return-labels.spec.js`), at 320 px and 1440 px:
with no flow-adjusted evidence the growth badge reads `PERFORMANCE UNKNOWN` and
`#growth-investment` reads `unknown`; a failed history read reads
`HISTORY UNAVAILABLE` with an em dash, never zero; the Outcomes totals show
basis points per capital-day with the "not total portfolio return" and "not
lifetime performance totals" notes. The curl-based `run.sh` has no browser, so
this lives in the Playwright suite; run both before claiming completion.

## Gotchas

- Must use fixture scenes that leave a total unmeasured; the fixture's
  `persisted-broker` evidence source exists for this.
- Do not weaken the assertion: `unknown` is the contract, not a fallback label.