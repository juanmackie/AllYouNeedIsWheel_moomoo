<!-- As-built 2026-08-02 consolidation: run model, presets, Moomoo-only actionability, structural read-only. See root AGENTS.md + docs/migration-ledger.md. -->

# GitHub Workflow DOX

## Purpose

`.github/` owns repository automation, currently GitHub Actions CI.

## Ownership

- `workflows/ci.yml` owns the single Windows job: dependency sync (uv), Ruff check + format check, the executable architecture contract, a test-impact report, pytest run via `scripts/ci_pytest.py`, the stack HTTP smoke (`verification/stack_smoke.py`), frontend Vitest (`npm ci` + `npm test`), browser E2E smoke (Playwright against a locally started app), AST-backed read-only and generated-artifact hygiene scans, and a fresh-clone import smoke.

## Local Contracts

- CI must remain deterministic without live Moomoo/OpenD connectivity, broker credentials, paid market-data accounts, or local databases.
- Keep hygiene scans active and redact output.
- Do not commit or reference real credentials, account identifiers, or private local paths in workflows.
- Keep workflow checks aligned with `pyproject.toml` and `package.json` when those contracts change. `uv.lock` is the Python dependency source of truth; there is no second requirements file to drift against.

## Work Guidance

- Prefer narrow CI additions that catch real regressions without making local iteration painful. Keep the architecture step before the test suite: it fails fast and does not need broker access.
- When `scripts/architecture.py`, its manifest, or the baseline changes, run `uv run python scripts/architecture.py check` and `uv run pytest tests/test_architecture_contract.py -q` locally.
- Keep the Playwright chromium install and local E2E app startup aligned with `tests/README.md`; CI starts the app with `CONNECTION_CONFIG=connection.json.example`.
- Preserve branch triggers unless the repository release flow intentionally changes.

## Verification

- For workflow edits, inspect YAML and run the closest local equivalent: `pytest tests/`, `ruff check . --select=F`, or `npm test` as relevant.
- If available, use GitHub Actions status after pushing to confirm the workflow path.

## Child DOX Index

No child DOX files yet.
