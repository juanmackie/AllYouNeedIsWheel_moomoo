<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. Updated 2026-12-21: Signal Desk masthead + section header pattern. -->

# Frontend Templates DOX

## Purpose

`frontend/templates/` owns Jinja-rendered pages and partials for the one-screen dashboard (base layout, dashboard partials, common tables).

## Ownership

- `base.html` owns the masthead, theme-toggle hook (`data-theme`), wordmark link back to the dashboard, and global markup.
- `dashboard.html` owns the dashboard page structure: numbered, bordered slabs keep scan state first, followed by next actions (which carry the open-position facts), the visible shortlist, and account and income; growth, outcomes, and watchlist controls are separate native disclosures collapsed by default and fetched on first open; scan provenance remains visible at the page end. The compact section navigation groups primary review links separately from exploration links. Preserve all partial IDs and class names.
- `partials/common/` owns shared tables and footer-level common UI.
- `partials/components/` owns reusable modal/component fragments.
- `partials/dashboard/` owns dashboard-specific panels and tables.

## Theme & Archetype Contract (binding)

- `base.html` sets `<html data-theme="auto">`. Manual override button (`onclick="cycleTheme()"`) is in the right masthead meta.
- Masthead order: wordmark (left, macro-typography anchor) → meta cluster (date/session, cash account, theme) → tagline strip → 3px bottom rule. The wordmark is a link and carries a solid accent square; the live-connection marker (`--ft-green`) appears exactly once there.
- Framing copy stays plain-language (`MOOMOO OPEND · LIVE SESSION`, `CASH ACCOUNT`, subtitle `Signals only — review before copying to broker`). No decorative unit/revision codes.
- Section headers follow one pattern: small mono index (`.ft-section__num`, accent square), large display title (`.dashboard-area__title` / `h2`), optional description, optional action. `01` and `02` carry their names on the `h1`/`h2`; later slabs prefix the index label with the area name (`03 · SHORTLIST`).
- No structural changes to `#global-error-boundary`, `#opend-status-banner`, `.content-container`, `.app-flash-shell`, or partial class names.

## Local Contracts

- Keep templates presentation-focused; route/service layers should provide data contracts.
- Preserve accessibility basics: labels, button text, modal semantics, and readable empty/error states.
- `base.html` provides the skip link and focusable main landmark. Dashboard anchor navigation targets stable section IDs; native disclosures use visible labels that match their open/closed state.
- Horizontal table scrollers have a visible focus target and an accessible region name; keep their labels aligned with the table content.
- `partials/dashboard/run_strip.html` keeps `#run-warning-banner` directly below the operational strip, outside collapsible details. Its title, reason, and recovery action use stable `run-warning-*` IDs and an atomic alert role. Visible alerts require the existing `.show` shim; `.d-none` hides recovered warnings.
- `#run-preset` identifies the current selection; `#run-snapshot-preset` identifies the retained published strategy. Both remain visible during refresh.
- Signal cards use `<details>` to collapse `.recommendation-details` (metrics detail rows); hero/reward/warnings/source remain visible. Preserve `.recommendation-card`, `.copy-ticket-btn`, `.signal-data-source`, `.missing-risk-badge`, `.d-none` visibility contracts.
- Financial labels distinguish gross bid premium yield (not expected profit), realized option-leg outcomes (not full portfolio return), account-size growth (unadjusted NAV; deposits and withdrawals are not removed), and flow-adjusted investment growth (unknown when cash-flow coverage is short). Data confidence is not a win probability. Outcome efficiency is a rate in basis points/day, never $/day.
- Positive gross yield is neutral, never green. CSP cards show `.csp-downside`: the per-contract result at a 20% lower stock price, net of the bid credit, plus breakeven; it is hidden when unknown, never $0. The Outcomes headline is "Option-leg net (realized)", with `.outcome-scope-note` pointing to Account P&L.
- Keep script/style dependencies consistent with `base.html`.
- Do not alter class names that frontend tests (`tests/frontend/`) depend on (e.g. `.recommendation-card`, `.ticker-badge`, `.table-responsive`).

## Work Guidance

- Favor partials for repeated markup.
- Update matching JavaScript (`main.js`) when new interactive elements (e.g. theme toggle) are added.
- Keep all Bootstrap shim class names intact (`.badge`, `.alert-*`, `.btn`, `.table`, `.d-none`).

- `next_actions.html` directly follows scan status; `#run-warning-banner` stays under the strip. Campaign/break-even records replace the capital-recovery panel. Next action cards never add `.recommendation-card` nodes to the shortlist.
