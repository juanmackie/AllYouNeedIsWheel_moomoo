<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. -->

# Tests DOX

## Purpose

`tests/` owns verification for API routes, services, core decisions, database behavior, frontend modules, fixtures, and end-to-end smoke coverage.

## Ownership

- Top-level `test_*.py` files own Python unit and integration coverage.
- `tests/frontend/` owns Vitest coverage for browser JavaScript modules (including `dashboard-safety.test.js` for XSS-safe rendering paths).
- `tests/e2e/` owns browser-level smoke checks.
- `tests/fixtures/` owns reusable deterministic test scenarios.
- `tests/README.md` owns the manual smoke checklist.

## Local Contracts

- Tests must stay deterministic and should not require live Moomoo/OpenD, real broker credentials, or paid market-data access unless explicitly marked/manual.
- Prefer fixtures and injected fakes over production mocks that leak into app behavior.
- Regression tests should pin scoring, signal, and route behavior that affects user trust or money-risk decisions.
- Keep frontend tests aligned with exported module functions and stable DOM contracts.

## Work Guidance

- Add focused tests near the feature or risk changed (e.g. `tests/test_api_config.py` for secret-key/CORS hardening, `tests/test_routes_earnings.py` for earnings routes, `tests/test_outcome_attribution.py` for pure outcome/capital-days attribution, `tests/test_fills_repository.py` for idempotent account-scoped fill/cash-flow persistence and the schema v14 composite-identity migration, `tests/test_outcome_service.py` for outcome summary matching/aggregation, `tests/test_outcome_integration.py` for the no-broker end-to-end path (fake query-only broker connection → fills ingestion → real SQLite → outcome service → `/analytics/outcomes` routes, incl. the 6/min ingest rate limit), and `TestOutcomeAnalytics` in `tests/test_routes_options.py` for the `/analytics/outcomes` routes).
- Use `conftest.py` fixtures where shared app/database setup already exists. `tmp_path` is overridden there to allocate under `_tmp/pytest` because pytest's numbered session basetemp cannot be scanned back under the Windows workspace sandbox (18 fixture-setup errors before the override).
- Keep scenario fixtures realistic but synthetic; do not include private account data.
- Update `tests/README.md` when manual smoke coverage changes.
- `TestReturnPersistence` in `test_outcome_integration.py` verifies an old synthetic ledger, owner link, cash flow, and NAV baseline survive SQLite reopen and a fresh interpreter running the real application factory and local read routes. This is persistence/accounting verification, not a historical profitability test.
- `test_app_startup.py` verifies recovery occurs only during explicit factory startup; `test_run_model.py` covers interrupted attempts, settled states, and preservation of an active refresh worker and immutable snapshots.
- `test_recommendations.py` verifies complete watchlist-union scanning and deterministic capital-return-on-deployed-capital ordering with executable-bid velocity as tie-break (quality tiers are display-only risk info and never order); `TestCspTailRiskGate` pins the research-only CSP gate for leveraged ETFs and unproven earnings, and that it acts before ranking. Scan fixtures that expect actionable stock CSPs must supply successful earnings after expiry. Infeasible unions publish `planning` rather than truncating.
- `test_full_watchlist_discovery.py` exercises the real broker adapter, SQLite directory, and scorer with synthetic query-only SDK responses: 69-symbol cold/warm/restart coverage, zero-cash review-only picks, fitting-first lane order, empty successful discovery, 400-code batches, date/window boundaries, over-budget planning, and the single retry for failed discovery or missing quotes (transient recovery, persistent failure with a named symbol and reason, no retry when every symbol fails). Unknown/stale prices never prune discovery. `test_portfolio_context.py` covers net cash provenance through live and cached contexts.
- Use Arrange-Act-Assert when conventional; cover success/failure/boundary; report skipped/flaky/blockers explicitly, alongside changes, verification, assumptions, and risks.
- Import-side-effect tests restore original module objects after forcing fresh imports, so already-imported scorers retain the same clock bindings patched by later tests.
- `test_raw_scan_replay.py` exercises all three preset profiles through settings, scan, immutable publication, and copy validation, including persisted Aggressive at service startup and cash/exposure limits.
- `test_run_model.py` verifies a blocked optional event provider cannot stall scan publication or duplicate in-flight ticker work across refreshes; service deadline, cancellation, and worker limits are covered in `test_iv_earnings_service.py`.
- `test_probe_option_chain_cost.py` verifies the manual discovery/quote capability gate using synthetic query-only frames: missing quote fields and broker failures cannot produce a go, and fewer than 400 codes leaves capacity unmeasured.
- `test_architecture_contract.py` proves the architecture checker reaches real sources and fails on synthetic forbidden dependencies, private cross-package imports, and budget growth; it also asserts every runtime module has one capability owner and the generated map is current.

## Verification

- Python: `pytest tests/`
- Frontend: `npm test`
- Focus first, then broaden for shared contract changes.

## Child DOX Index

- `frontend/AGENTS.md` - Vitest browser-module tests.
- `e2e/AGENTS.md` - Browser smoke tests.
- `fixtures/AGENTS.md` - Shared deterministic scenarios.

- Wheel-desk verification covers pure action order, allocation reserves/caps, basis confidence and reconciliation, repair earnings/delta gates, LET_ASSIGN, immutable schema-3 defaults, all-leg copy checks, and staged manual tickets without execution controls. `test_run_changes.py` pins stable action identity/revisions and the "reordering alone is not a change" rule; `test_growth_accounting.py` pins flow-adjusted growth (a deposit is not performance, missing coverage is unknown); `test_strategy_evidence.py` pins the display-only evidence summary. G1 live measurements remain separate from synthetic tests.
- `verification/run.sh` drives the real app for the account observation/change-view/polling-token contracts and the fail-closed refresh guarantee; keep it green before claiming completion.
