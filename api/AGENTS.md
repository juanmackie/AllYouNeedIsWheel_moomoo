<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. -->

# API DOX

## Purpose

`api/` owns Flask application setup, blueprint registration, HTTP routes, and service orchestration between UI/API callers and the core/db layers.

## Ownership

- `api/__init__.py` owns app factory setup, service registration, request logging (including the single root logging sink for service/core modules via `core.logging_config.configure_root_logging`), same-origin-only policy (no CORS; loopback single-user app), secret-key resolution (`_resolve_secret_key`), health checks, and blueprint registration.
- `api/routes/` owns request parsing, response shaping, HTTP status handling, and delegation to services.
- `api/services/` owns broker-facing, market-data, portfolio, recommendation, earnings/IV enrichment, and roll-diagnostics orchestration.
- `api/routes/portfolio.py::get_portfolio_history` serves persisted per-run portfolio snapshots plus two separate growth measures: the account-size milestone from `core.growth_mode.growth_pace` (target multiple from the active preset; unadjusted annualized pace/ETA/required-premium are retired to `null`) and flow-adjusted performance from `core.growth_accounting.flow_adjusted_growth` fed by the same unbounded NAV history plus ingested broker cash flows and their coverage span. It reads local SQLite only and does not gate on live OpenD. History is read **unbounded** (an extra `unbounded=True` repository read), so the headline goal never shifts just because the chart window narrows; a short cash-flow coverage window yields `status=unknown` with a named gap, never an unadjusted ratio.
- Held-option marks, P&L inputs and exit verdicts are computed at refresh by `api/services/roll_diagnostics.py` and published on the run's next actions (`position` facts); there is no live re-scoring route.
- `api/services/strategy_lab_service.py` + `api/routes/strategies.py` own the research strategy scan. It is explicit (`POST /api/strategies/scan`, 4/min), bounded to five symbols per lane, and reads only Moomoo prices, security types, contract directories, and option quotes. It never writes a snapshot, a ticket, or the ledger. The service is constructed by the app factory with the options connection provider and watchlist manager.
- `api/services/recommendations.py` attaches `entry_context` (intraday entry-window advice), applies the portfolio-aware concentration guard (`existing_exposure_contracts`), ranks capital-normalized returns with per-contract velocity as tie-break, and exposes the remaining-cash deployment plan.
- `api/services/outcome_service.py` + `api/routes/options.py::/analytics/outcomes` close the signal→outcome loop: quoted vs. filled credit, net-of-fee results, capital-days, and owner efficiency over ingested broker fills, always reported with sample size / coverage % / unknown counts (see `api/services/AGENTS.md`).

## Local Contracts

- Routes must remain thin. Put reusable portfolio, options, risk, scoring, and market-data behavior in services or `core`.
- Identity-scoped reads use `get_current_identity(db)`: a configured `account_id` wins, else the opaque account a refresh resolved and stored per env (`portfolio_identity:<ENV>` in settings) is used. Pass the request's database handle so reads and writes scope to the same book; a missing or malformed stored value stays unknown (`""`), never a guessed account.
- Preserve the lazy service registry in `api/__init__.py`; avoid import-time service initialization that can reintroduce circular imports or external calls. Service *instances* are scoped to the Flask app (`current_app.extensions`) and lazy construction is serialized by a module lock, so two apps never share a service built under another app's context.
- That serialization lock must stay **reentrant** (`threading.RLock`): a factory may resolve a sibling through `get_service()` (e.g. `wheel_runner` → `options`) while the lock is already held by the same thread. With a plain `Lock` the first `POST /api/run/refresh` self-deadlocks and every later request that resolves a service hangs with it (2026-09-09 lockup).
- API responses should use consistent `success`/`error` shapes where existing routes already do.
- Validate request input at the route boundary before calling services.
- Do not let optional external providers override Moomoo portfolio/account truth.

## Work Guidance

- Add new blueprints by following the existing `bp = Blueprint(...)` route module pattern and registering them in `create_app`.
- Route modules should import from `api.services`, `core`, or `db` only as needed for their endpoint.
- Service classes should be testable with injected config/data dependencies when practical. Services must not import the `api` package root or `api.routes`; receive collaborators through the factory (see `build_roll_decisions(..., iv_earnings=...)` in `_create_wheel_runner`).
- Before adding or moving a module, assign it to a capability in `docs/architecture/capabilities.json`; run `uv run python scripts/architecture.py docs` and `check`.
- Keep external API clients rate-limited, cached, and failure-tolerant.

## Verification

- Route changes: run targeted `tests/test_routes_*.py`, relevant feature tests, and `tests/test_api_health.py` when app setup changes.
- Service changes: run the matching `tests/test_*service*.py` or feature-specific tests.
- If blueprint registration or service registry changes, run `pytest tests/test_import_side_effects.py tests/test_api_health.py`.
- If secret-key or CORS configuration changes, run `pytest tests/test_api_config.py`.
- Security: enforce controls by implementation, not guidance alone; readonly contract is structural. Verify packages and APIs; report changes, verification, assumptions, and risks.

## Child DOX Index

- `routes/AGENTS.md` - HTTP route blueprints and request/response contracts.
- `services/AGENTS.md` - Application services, external providers, recommendations, and signal orchestration.
