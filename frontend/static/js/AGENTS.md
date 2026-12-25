<!-- As-built 2026-08-02 consolidation. Updated 2026-08-02: theme preference contract. -->

# Frontend JavaScript DOX

## Purpose

`frontend/static/js/` owns browser-side behavior for the one-screen dashboard: API clients, state models, rendering, calculations, alerts, and small visual helpers.

## Theme Preference Contract (binding)

- `main.js` defines `window.cycleTheme()` (cycles `auto` → `dark` → `light` → `auto`) and writes `localStorage.setItem('ui-theme', ...)`.
- `main.js` initializes theme from `localStorage('ui-theme')` at `DOMContentLoaded` and sets `document.documentElement.setAttribute('data-theme', ...)`.
- Only `main.js` owns the theme preference logic. No other JS module should read/write `localStorage('ui-theme')` or manipulate `data-theme` directly.
- `base.html` includes `<button onclick="cycleTheme()">` in the right masthead meta; it must remain functional with zero additional dependencies.

## Ownership

- `dashboard/` owns all dashboard widgets: run strip (`run-strip.js`, `api-run.js`), active-watchlist foot (`active-watchlist.js`), top recommendations (`top-recommendations.js`), account panels (`account.js`, `weekly-income.js`), the fill-to-pick confirm prompt (`link-prompt.js`), shared panel loading banners (`panel-loading.js`), growth, outcome, and account P&L panels (`growth-panel.js`, `outcome-panel.js`, `pnl-panel.js`), strategy lab (`strategy-lab.js`), and watchlist panel (`watchlist-panel.js`).
- `utils/` owns shared formatting (`formatters.js` exports `escapeHtml`), alerts, sparklines, and state helpers.

## Local Contracts

- Treat API responses as the source for portfolio/options data; `localStorage` is only a UI preference/input cache.
- Keep calculations that affect displayed signal decisions aligned with backend services and tests.
- Prefer service-vetted executable-bid fields (`annualized_return`, `capital_velocity_per_day`, `bid_premium_per_contract`, `premium_velocity_per_day`) for signal display. Midpoint is a separately labelled, non-guaranteed limit target; do not recompute backend ranking in the browser.
- Preserve loading, empty, error, and stale states for networked widgets.
- Active refresh feedback uses the server's stage and started_at for a named broker step and elapsed time. Stage-weight progress is not a completion percentage. Do not invent heartbeat timestamps or completed counts; the shared poll updates elapsed time without extra API reads.
- `dashboard/section-navigation.js` preserves native anchors, marks the selected hash with `aria-current="location"`, opens the selected supporting disclosure, and moves keyboard focus to its summary or the visible area's heading. Initial deep links open the target without stealing load focus.
- `dashboard/run-strip.js` owns the visible run warning: failed attempts (including no snapshot), rejected refresh requests, API communication failures, persisted `scan_infeasible` quota diagnostics, and broker-data failures (`broker_data_unavailable` rows: red and blocking for partial coverage, amber for a covered-call holding). Coverage truth comes from the server `eligibility.coverage` view. Render API reasons with `textContent`; retain previous results and clear warnings when their failure recovers. Complete closed-market planning alone is not an error.
- `dashboard/top-recommendations.js` shows every copy block as visible text in `.copy-status` below the copy button: the read-time review-only reason on cards, and every copy-time block on cards and lane rows. A `title` tooltip alone is not sufficient. Text is set with `textContent`.
- Preset labels distinguish current settings from the published snapshot's strategy during pending or failed refreshes. `preset-selector.js` updates the current label after settings changes. The CSP cash header renders missing cash, collateral, and buying power as unavailable and preserves measured zero.
- `run-strip.js` must not refetch active preset settings; `preset-selector.js` is the sole owner of the current-preset label so a delayed run poll cannot overwrite a newer selection.
- Position-monitor tickets use the matching current-run action and shared `ticket.js`. Enable only with server live/staged eligibility, then validate every leg before clipboard writing. Unmatched actions remain review-only with visible reasons. Label progress bars for assistive technology.
- `dashboard/run-notifier.js` feeds both status and communication warnings from its single shared poll; warning rendering must not trigger another scan or an extra status request.
- `dashboard/dashboard-init.js` starts recommendations, the operational strip, and the shared run-state poll before awaiting account, cash, or position diagnostics; a run published during startup refreshes the shortlist immediately while secondary panel reloads are coalesced until those initial reads finish.
- Outcome panel reads `/api/options/analytics/outcomes` (local SQLite, no OpenD gate) and renders it through `escapeHtml`; manual broker ingestion uses the explicit `Pull broker fills` button (query-only `POST /api/options/analytics/outcomes/ingest`).
- Outcome efficiency is net P&L / capital-dollar-days, displayed as basis points/day (API ratio × 10,000), never dollar income/day. Unknown values stay unavailable. Growth keeps its two measures apart: account-size progress uses unadjusted NAV, while the flow-adjusted investment multiple removes dated deposits/withdrawals and is shown as unknown with a named gap when coverage is short. Missing history/journal responses clear stale metrics and distinguish unavailable from empty history.
- Supporting outcome fills expand through a named native button with `aria-expanded`; table rows retain table semantics. Rows without fills have no disclosure control.
- Empty states for signal panels should surface the dominant blockers or scan diagnostics when the payload provides them.
- CSP cash-fit warnings are display-only: every underlying is assessed, unaffordable picks are review-only, and quota warnings refer to the contract-discovery budget rather than quote freshness.
- Do not add hidden trading execution calls from UI controls.

## Work Guidance

- Prefer small named functions and module exports that Vitest can import.
- Reuse existing formatting helpers for currency, percentages, dates, and alert display.
- Route alert/banner tone and visibility through `utils/status-alert.js` (`setAlertState`, `setTextIfChanged`); never assign banner `className` directly and never use `data-bs-dismiss` for dismiss.
- Keep DOM selectors stable when tests depend on them.
- Avoid large cross-feature files; place behavior near the feature folder that owns it.

- `next-actions.js` renders from the single run-strip poll sink with textContent. The summary groups live/staged/blocked tickets, optional cash, and HOLD/WAIT decisions; it keeps outstanding decisions visible across unchanged runs, uses server ticket eligibility, names the next US open only for a confirmed closed session, and never implies an all-clear. Unchanged badges appear only on copyable outstanding tickets. Shared `ticket.js` owns eligibility, fingerprints, taken state, ticket formatting, and copying for all panels. Cash plans revalidate every line; close/roll copies use fresh ask/bid and explicit manual-only wording.
