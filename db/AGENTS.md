<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. -->

# Database DOX

## Purpose

`db/` owns SQLite schema creation, migrations, connection pooling, and repositories for persisted earnings, IV history, trade events, option chains, portfolio snapshots, and recommendation data.

## Ownership

- `schema.py` owns `SCHEMA_VERSION`, table creation, and migrations. Schema v10 added `option_fills` and `account_cash_flows` (additive, idempotent). Schema v12 added `iv_history.strike` (additive, nullable) so IV rank/percentile can read a one-sample-per-day closest-to-ATM series instead of every scored contract; a NULL strike means moneyness unknown and the reader falls back to that day's median. Schema v14 rebuilt `option_fills` and `account_cash_flows` with composite per-identity uniqueness (`UNIQUE(env, account_id, fill_id)` / `UNIQUE(env, account_id, cashflow_id)`): broker deal and cash-flow ids repeat across accounts, so a global key would silently drop the second account's row.
- `database.py` owns the higher-level database facade.
- Repository modules own focused persistence behavior for their table/domain.
- Schema v13 adds `option_contracts`; `OptionChainRepository.save_contracts/get_contracts` persist successfully discovered ranges (including empty ones), keyed by symbol, exact US market date, and inclusive window. Reads require complete range coverage and never reuse a previous date. Retention is seven days; retained historical rows are not current discovery evidence.
- `portfolio_snapshots_repository.py` owns one-snapshot-per-run equity history (`portfolio_snapshots`, schema v7); rows join to `run_metadata` via `run_id` and feed `/api/portfolio/history` plus position-diff trade-event inference.
- `fills_repository.py` owns broker-verified outcome evidence (`option_fills`, `account_cash_flows`, schema v14): fills are unique per (broker deal id, env, account_id) for idempotent re-ingest, cash flows per (`cashflow_id`, env, account_id); all rows are scoped by `env`/`account_id` via the shared `_identity_where` convention, and fee updates take the same identity scope. `fees` is NULL until the order-level fee query resolves it — unknown fees are distinct from zero fees. `database.py::get_cash_flow_coverage` / `set_cash_flow_coverage` keep the contiguous cash-flow backfill span (`earliest`/`latest` clearing dates) per opaque identity in the settings table, next to the fill coverage. `database.py::get_portfolio_identity` / `set_portfolio_identity` remember the last broker-resolved opaque account per environment (`portfolio_identity:<ENV>`), so reads that run without a configured `account_id` use the same book the writes used; malformed values are unknown.
- `database.py::get_run_snapshots` is the read-only outcome-history view over `run_metadata` (newest first, identity-scoped); run snapshots are publish-once immutable, so historical recommendations are never relabeled. `get_run_snapshot(run_id, env, account_id)` resolves one run directly by id (identity-scoped), so a valid older run stays linkable after the bounded history window. `get_previous_run_snapshot(before_run_id, before_published_at, env, account_id)` is the atomic previous-publication lookup: it excludes the current run and anything not strictly older, so a refresh publishing between reads cannot invert a change diff.
- `sqlite_pool.py` owns pooled connection behavior (WAL mode, `busy_timeout`, `foreign_keys`, and `temp_store=MEMORY` so an unwritable OS temp directory cannot block WAL statement journals).
- The `scan_ledger` table is retired: nothing writes it (its API and writers were removed 2026-11-23); schema creation and retention are unchanged so existing databases open as before.

## Local Contracts

- Every schema change must be backward-compatible through `migrate_database` and increment `SCHEMA_VERSION`.
- Migrations must be idempotent for existing local databases.
- Do not store secrets, broker credentials, or raw sensitive account snapshots unnecessarily.
- Repository methods should avoid hiding broad business decisions that belong in services or `core`.
- SQLite write paths must commit intentionally and keep connections scoped.

## Work Guidance

- Prefer repository methods over ad hoc SQL in services when the behavior is durable.
- Keep JSON-in-text columns documented by their repository/service usage.
- Avoid destructive migrations unless there is an explicit product decision and tests cover the transition.

## Verification

- Run `pytest tests/test_database.py` for schema, migration, or repository changes.
- For the fills/cash-flow repositories, run `pytest tests/test_fills_repository.py`.
- Run feature tests that depend on the changed repository.

## Child DOX Index

No child DOX files yet.


- Financial evidence is not age-deleted: `option_fills`, `account_cash_flows`, `portfolio_snapshots`, `run_metadata`, and `trade_events` (including owner-taken links) survive startup and cleanup. Only caches and operational diagnostics expire. This preserves attribution and the equity baseline, not just early credits. Database size can grow; keep private backups, never commit the database. Already-pruned records cannot be recovered by this policy change.
- Account-scoped fill coverage and the durable growth baseline use existing settings; snapshot schema 3 requires no database migration.
