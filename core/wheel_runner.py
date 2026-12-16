"""Wheel run coordinator.

Executes one atomic wheel refresh:

1. Persist a ``RefreshAttempt`` (queued -> refreshing with stage/progress).
2. Resolve the account identity (explicit configuration; never "first account").
3. Fetch portfolio/positions once, then run the wheel engine (CSP + CC + roll).
4. Build an immutable ``WheelRunSnapshot``, persist it in one SQLite
   transaction, then atomically publish it (in-memory + DB latest).
5. A failed attempt appends diagnostics but never relabels or erases the last
   successful snapshot.

Only one bounded background refresh worker exists; refreshes are serialized
through a lock.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from copy import deepcopy

import core.moomoo_sdk_log  # noqa: F401 - prepares the SDK log dir before moomoo imports
from core.run_model import (
    ATTEMPT_ACTIVE_STATES,
    ATTEMPT_FAILED,
    ATTEMPT_QUEUED,
    ATTEMPT_REFRESHING,
    ATTEMPT_STAGE_ACCOUNT,
    ATTEMPT_STAGE_IDLE,
    ATTEMPT_STAGE_PORTFOLIO,
    ATTEMPT_STAGE_PUBLISH,
    ATTEMPT_STAGE_ROLL,
    ATTEMPT_STAGE_SCAN,
    ATTEMPT_SUCCEEDED,
    RefreshAttempt,
    RunMetadata,
    WheelRunSnapshot,
    build_snapshot_evidence,
    utc_now_iso,
)
from core.utils import is_market_open

logger = logging.getLogger("core.wheel_runner")

_refresh_lock = threading.Lock()

_INTERRUPTED_REFRESH_ERROR = (
    "Previous refresh was interrupted when app stopped. Any saved results are unchanged. Refresh run to retry."
)


def recover_interrupted_refresh(db) -> bool:
    """Fail a persisted in-flight attempt when startup has no worker for it.

    Refresh attempts survive process restarts in SQLite, while the background
    worker and its lock do not. Recover only from that process-lifecycle fact;
    elapsed time is not evidence that a broker call has stalled.
    """
    if db is None or _background_refresh_active():
        return False

    try:
        latest = db.get_latest_attempt()
        if not latest or latest.get("state") not in ATTEMPT_ACTIVE_STATES:
            return False

        finished_at = utc_now_iso()
        attempt = RefreshAttempt(
            attempt_id=str(latest.get("attempt_id") or ""),
            run_id=None,
            state=ATTEMPT_FAILED,
            stage=str(latest.get("stage") or ATTEMPT_STAGE_SCAN),
            progress=float(latest.get("progress") or 0.0),
            started_at=latest.get("started_at"),
            finished_at=finished_at,
            latest_error=_INTERRUPTED_REFRESH_ERROR,
            latest_failure_at=finished_at,
        )
        if not attempt.attempt_id:
            return False
        db.save_refresh_attempt(attempt)
        logger.info("Marked interrupted refresh attempt %s as failed", attempt.attempt_id)
        return True
    except Exception as exc:
        # Recovery must not prevent the dashboard from starting. The next
        # explicit startup can retry if the database was temporarily busy.
        logger.warning("Failed to recover interrupted refresh attempt: %s", exc)
        return False


def _background_refresh_active() -> bool:
    """Whether this process currently owns the serialized refresh worker."""
    return _refresh_lock.locked()


def opaque_account_id(account_id: str) -> str:
    """Non-sensitive identity: short hash of the broker account id."""
    if not account_id:
        return ""
    return hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:12]


def resolve_account(conn, config: dict) -> str:
    """Resolve the account identity for this run.

    Rules:
    - REAL env REQUIRES an explicitly configured ``account_id`` that matches
      an available REAL account. Missing -> hard fail.
    - SIMULATE env requires exactly one unambiguous SIMULATE account when no
      explicit account_id is configured.
    - Never select "the first account returned".
    """
    env = str(config.get("portfolio_env", "SIMULATE")).strip().upper()
    configured = str(config.get("account_id", "") or "").strip()
    accounts = conn.get_available_accounts(refresh=True) or []

    from moomoo import TrdEnv

    if env == "REAL":
        if not configured:
            raise ValueError("REAL mode requires an explicitly configured MOOMOO_ACCOUNT_ID (account_id).")
        real_accounts = [a for a in accounts if a.get("trd_env") == TrdEnv.REAL]
        matched = [a for a in real_accounts if a.get("acc_id") == configured]
        if not matched:
            # S02: never enumerate raw available account ids in peristed/public errors.
            raise ValueError(
                f"REAL account resolution failed: configured account not found among "
                f"{len(real_accounts)} available REAL account(s). Configure MOOMOO_ACCOUNT_ID "
                f"to an available account."
            )
        return configured

    if configured:
        sim_accounts = [a for a in accounts if a.get("trd_env") == TrdEnv.SIMULATE]
        if any(a.get("acc_id") == configured for a in sim_accounts):
            return configured
        # S02: do not echo the configured id or enumerate available ones.
        raise ValueError(
            f"SIMULATE account resolution failed: configured account not found among "
            f"{len(sim_accounts)} available SIMULATE account(s). Configure account_id to an "
            f"available SIMULATE account."
        )

    sim_accounts = [a for a in accounts if a.get("trd_env") == TrdEnv.SIMULATE]
    if len(sim_accounts) != 1:
        raise ValueError(
            f"SIMULATE requires exactly one unambiguous paper account (found {len(sim_accounts)}); "
            "configure account_id explicitly."
        )
    return sim_accounts[0]["acc_id"]


def _snapshot_funnel(result: dict) -> dict:
    """Signal funnel already computed by the recommendation engine (Phoenix P3).

    Keys the engine did not produce stay absent (unknown), never fabricated
    as zero; lane counts are emitted only when the engine produced the lane.
    Containers are copied so later mutation of the scan result cannot alter a
    published snapshot.
    """
    funnel = {
        key: (dict(result[key]) if isinstance(result[key], dict) else result[key])
        for key in ("total_scored", "blocked_reason_counts", "scan_coverage")
        if key in result
    }
    if "blocked_signals" in result:
        funnel["blocked_signals"] = len(result.get("blocked_signals") or [])
    if "watchlist_csps" in result:
        funnel["csp_picks"] = len((result.get("watchlist_csps") or {}).get("signals", []) or [])
    if "covered_calls" in result:
        funnel["covered_calls"] = len((result.get("covered_calls") or {}).get("signals", []) or [])
    if "signals" in result:
        funnel["signals"] = len(result.get("signals") or [])
    return funnel


class WheelRunner:
    """Runs the wheel engine and publishes immutable snapshots."""

    def __init__(
        self,
        db,
        options_service,
        config: dict,
        max_tradeable_age_sec: int = 300,
        roll_diagnostics_provider=None,
        event_context_refresher=None,
        fills_ingest_provider=None,
        maintenance_hook=None,
    ):
        self._db = db
        self._options_service = options_service
        self._config = config
        self._max_tradeable_age_sec = int(max_tradeable_age_sec or 300)
        # Injected api-layer callable (portfolio_context, conn) -> list[dict];
        # core must never depend on the api layer, so roll diagnostics are
        # composed there and injected here.
        self._roll_diagnostics_provider = roll_diagnostics_provider
        # Injected api-layer callable (portfolio_context) -> dict. Called once
        # per explicit refresh, after the broker portfolio is fetched and
        # before the quote scan, to refresh stale earnings/ex-dividend context.
        # Failures must never abort the scan (best-effort, bounded on the api
        # side); core only swallows exceptions as a last line of defence.
        self._event_context_refresher = event_context_refresher
        self._fills_ingest_provider = fills_ingest_provider
        # Injected api-layer callable () -> None. Runs after a run is published, so
        # time-gated retention sweeps happen inside a long-lived process without
        # core depending on the database package.
        self._maintenance_hook = maintenance_hook
        self._latest_snapshot: WheelRunSnapshot | None = None

    # -- attempt helpers -------------------------------------------------

    def _persist_attempt(self, attempt: RefreshAttempt):
        try:
            self._db.save_refresh_attempt(attempt)
        except Exception as exc:  # never let attempt bookkeeping kill a refresh
            logger.warning(f"Failed to persist refresh attempt: {exc}")

    def _remember_portfolio_identity(self, env, account_id):
        """Remember the resolved identity for reads that lack a configured account.

        Returns the opaque id used by this run. A database that cannot store it
        is a read-scope gap, not a reason to fail the refresh.
        """
        opaque = opaque_account_id(account_id)
        setter = getattr(self._db, "set_portfolio_identity", None)
        if callable(setter):
            try:
                setter(env, opaque)
            except Exception as exc:
                logger.warning("Could not persist portfolio identity: %s", exc)
        return opaque

    def queue_refresh_attempt(self) -> RefreshAttempt:
        """Persist and return the identity for a refresh before its worker starts."""
        attempt = RefreshAttempt(attempt_id=uuid.uuid4().hex[:16], run_id=None, state=ATTEMPT_QUEUED)
        self._persist_attempt(attempt)
        return attempt

    # -- run -----------------------------------------------------------------

    def refresh(self, attempt_id: str | None = None, *, already_queued: bool = False) -> WheelRunSnapshot:
        attempt_id = attempt_id or uuid.uuid4().hex[:16]
        started = utc_now_iso()
        if not already_queued:
            self._persist_attempt(RefreshAttempt(attempt_id=attempt_id, run_id=None, state=ATTEMPT_QUEUED))

        try:
            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=None,
                    state=ATTEMPT_REFRESHING,
                    stage=ATTEMPT_STAGE_ACCOUNT,
                    progress=0.05,
                    started_at=started,
                )
            )
            env = str(self._config.get("portfolio_env", "SIMULATE")).strip().upper()
            conn = self._options_service.ensure_connection()
            if conn is None:
                raise RuntimeError("Moomoo OpenD connection unavailable")

            account_id = resolve_account(conn, self._config)
            opaque = self._remember_portfolio_identity(env, account_id)
            if self._fills_ingest_provider is not None:
                try:
                    self._fills_ingest_provider()
                except Exception as exc:
                    logger.warning("Fill refresh unavailable; using broker basis: %s", exc)

            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=None,
                    state=ATTEMPT_REFRESHING,
                    stage=ATTEMPT_STAGE_PORTFOLIO,
                    progress=0.15,
                    started_at=started,
                )
            )
            portfolio_context = self._read_broker_portfolio_context()

            # Best-effort: refresh stale earnings/ex-dividend event context
            # before broker quote collection. Provider failures are swallowed
            # here and on the api side; the broker scan always proceeds.
            if self._event_context_refresher is not None:
                try:
                    self._event_context_refresher(portfolio_context)
                except Exception as exc:  # never let event-cache work kill a run
                    logger.warning(f"Event context refresh failed (ignored): {exc}")

            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=None,
                    state=ATTEMPT_REFRESHING,
                    stage=ATTEMPT_STAGE_SCAN,
                    progress=0.35,
                    started_at=started,
                )
            )

            def progress(stage, completed, total):
                self._persist_attempt(
                    RefreshAttempt(
                        attempt_id=attempt_id,
                        run_id=None,
                        state=ATTEMPT_REFRESHING,
                        stage=stage,
                        progress=0.35 + 0.35 * completed / max(1, total),
                        started_at=started,
                    )
                )

            result = self._options_service.recommendation_engine.get_top_recommendations(
                limit=3, progress_callback=progress, portfolio_context=portfolio_context
            )

            if "error" in result:
                raise RuntimeError(result["error"])

            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=None,
                    state=ATTEMPT_REFRESHING,
                    stage=ATTEMPT_STAGE_ROLL,
                    progress=0.9,
                    started_at=started,
                )
            )
            fresh_candidates = list(result.get("signals") or [])
            fresh_candidates.extend((result.get("watchlist_csps") or {}).get("signals", []) or [])
            fresh_candidates.extend((result.get("covered_calls") or {}).get("signals", []) or [])
            fresh_candidates.extend(result.get("roll_candidates") or [])
            from core.presets import get_preset

            portfolio_context["exit_profile"] = get_preset(
                (result.get("preset") or {}).get("key")
            ).to_screener_profile()
            roll_decisions = self._build_roll_decisions(portfolio_context, conn, fresh_candidates)

            snapshot = self._build_snapshot(
                env=env,
                opaque_account=opaque,
                attempt_started=started,
                result=result,
                portfolio=portfolio_context,
                roll_decisions=roll_decisions,
            )

            # C11: publish the decision together with the account observation it
            # used, in one transaction. Analytics derived from that observation
            # can no longer lag behind the decision it belongs to.
            observation, events = self._build_portfolio_observation(
                run_id=snapshot.run.run_id,
                env=env,
                opaque_account=opaque,
                captured_at=snapshot.run.published_at,
                portfolio_context=portfolio_context,
            )
            self._publish(snapshot, observation, events)

            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=snapshot.run.run_id,
                    state=ATTEMPT_SUCCEEDED,
                    stage=ATTEMPT_STAGE_PUBLISH,
                    progress=1.0,
                    started_at=started,
                    finished_at=utc_now_iso(),
                )
            )
            logger.info("Wheel run %s published (status=%s)", snapshot.run.run_id, snapshot.run.status)
            return snapshot
        except Exception as exc:
            logger.exception("Wheel refresh failed")
            self._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt_id,
                    run_id=None,
                    state=ATTEMPT_FAILED,
                    stage=ATTEMPT_STAGE_SCAN,
                    progress=0.0,
                    started_at=started,
                    finished_at=utc_now_iso(),
                    latest_error=str(exc),
                    latest_failure_at=utc_now_iso(),
                )
            )
            raise

    def _read_broker_portfolio_context(self):
        """Read the broker portfolio for a refresh; a failed read aborts it so nothing is published."""
        portfolio_context = self._options_service.get_portfolio_context(refresh=True)
        portfolio_error = portfolio_context.get("portfolio_error")
        if portfolio_error:
            raise RuntimeError(f"Broker portfolio unavailable: {portfolio_error}")
        return portfolio_context

    def _build_roll_decisions(self, portfolio_context, conn, fresh_candidates=None):
        """Roll/hold/close diagnostics using only current scan candidates."""
        if self._roll_diagnostics_provider is None:
            return []
        return self._roll_diagnostics_provider(portfolio_context, conn, fresh_candidates or [])

    def _build_snapshot(self, env, opaque_account, attempt_started, result, portfolio, roll_decisions):
        generated_at = result.get("generated_at") or utc_now_iso()
        coverage = result.get("scan_coverage", {}) or {}
        scanned = int(coverage.get("scanned", 0) or 0)
        total = int(coverage.get("total", 0) or 0)
        complete = bool(coverage.get("complete", total > 0 and scanned >= total))
        errors = result.get("errors") or []
        planning = result.get("state") == "planning"
        market_state = "open" if is_market_open() else "closed"

        if planning:
            status = "planning"
        elif errors:
            status = "partial"
        elif not complete:
            status = "partial"
        elif market_state != "open":
            status = "planning"
        else:
            status = "ready"

        symbols = list((result.get("watchlist_origins") or {}).keys())
        quote_fetched_at_by_symbol = {
            str(symbol): str(timestamp or "") for symbol, timestamp in (result.get("quote_fetched_at") or {}).items()
        }
        candidate_groups = [
            result.get("signals") or [],
            (result.get("watchlist_csps") or {}).get("signals", []) or [],
            (result.get("covered_calls") or {}).get("signals", []) or [],
        ]
        for candidate_group in candidate_groups:
            for candidate in candidate_group:
                if not isinstance(candidate, dict):
                    continue
                symbol = str(candidate.get("ticker", "") or "")
                fetched_at = str(
                    candidate.get("quote_fetched_at_utc")
                    or (candidate.get("wheel_decision") or {}).get("quote_fetched_at_utc", "")
                    or ""
                )
                if symbol and fetched_at:
                    quote_fetched_at_by_symbol[symbol] = fetched_at
        # Missing evidence remains explicitly missing; never substitute run
        # generation time for a broker fetch timestamp.
        quote_fetched_at = {sym: quote_fetched_at_by_symbol.get(sym, "") for sym in symbols}

        # ACTIVE WATCHLIST foot payload: the scan universe actually used. The
        # wheel runner stamps last_successful_sync only when the group itself
        # synced (status ok) — a planning/partial publish after a broken group
        # must NOT look like a successful sync.
        active_watchlist = dict(result.get("active_watchlist") or {})
        wl_tickers = active_watchlist.get("tickers") or []
        wl_by_symbol = {str(t.get("symbol", "")): t for t in wl_tickers if isinstance(t, dict)}
        partial_symbols = tuple(
            sorted(sym for sym, entry in wl_by_symbol.items() if str(entry.get("status") or "") == "error")
        )
        stale_symbols_symbols = [sym for sym in symbols if not quote_fetched_at.get(sym)]
        for sym in wl_by_symbol:
            if sym not in stale_symbols_symbols and not quote_fetched_at.get(sym):
                stale_symbols_symbols.append(sym)
        stale_symbols = tuple(sorted(str(s) for s in stale_symbols_symbols))
        published_at = utc_now_iso()
        # last_successful_sync only when the group itself synced (status ok); a
        # planning/partial publish after a broken group must NOT look like one.
        if str(active_watchlist.get("group_status") or "") == "ok":
            active_watchlist["last_successful_sync"] = published_at
        elif "last_successful_sync" not in active_watchlist:
            active_watchlist["last_successful_sync"] = ""

        preset = result.get("preset") or {}
        from core.action_plan import build_next_actions

        campaigns = deepcopy(list(result.get("campaigns") or (portfolio or {}).get("campaigns") or []))
        best_csp = next(iter((result.get("watchlist_csps") or {}).get("signals") or []), None)
        if best_csp:
            for campaign in campaigns:
                campaign["best_csp_opportunity"] = best_csp
                block = campaign.get("break_even") or {}
                if block.get("capital_tied_up") is not None:
                    block["opportunity_cost_per_day"] = round(
                        float(block["capital_tied_up"]) * float(best_csp.get("capital_velocity_per_day") or 0), 2
                    )
        deployment = dict(result.get("deployment_plan") or {})
        actions = build_next_actions(
            roll_decisions=roll_decisions,
            cc_decisions=(result.get("covered_calls") or {}).get("signals") or [],
            roll_candidates=result.get("roll_candidates") or [],
            campaigns=campaigns,
            deployment_plan=deployment,
            rejected=result.get("blocked_signals") or [],
        )
        run = RunMetadata(
            run_id=uuid.uuid4().hex[:16],
            generated_at=generated_at,
            published_at=published_at,
            env=env,
            account_id=opaque_account,
            preset_key=preset.get("key", "balanced"),
            preset_version=int(preset.get("version", 1) or 1),
            market_state=market_state,
            status=status,
            errors=tuple(errors),
            partial_symbols=partial_symbols,
            stale_symbols=stale_symbols,
            quote_fetched_at=quote_fetched_at,
            max_tradeable_age_sec=self._max_tradeable_age_sec,
            coverage_scanned=scanned,
            coverage_total=total,
        )
        evidence = build_snapshot_evidence(
            run=run,
            account_id=opaque_account,
            published_at=published_at,
            generated_at=generated_at,
            portfolio=portfolio,
            coverage={"scanned": scanned, "total": total, "complete": complete},
            max_tradeable_age_sec=self._max_tradeable_age_sec,
        )
        for action in actions:
            action["evidence"] = {"run_id": run.run_id, "policy": evidence["policy"]["preset"]}
        funnel = _snapshot_funnel(result)
        return WheelRunSnapshot(
            run=run,
            portfolio=portfolio,
            csp_picks=tuple(result.get("watchlist_csps", {}).get("signals", []) or []),
            cc_decisions=tuple(result.get("covered_calls", {}).get("signals", []) or []),
            roll_decisions=tuple(roll_decisions),
            rejected=tuple(result.get("blocked_signals", []) or []),
            preset=preset,
            watchlist_origins=result.get("watchlist_origins", {}) or {},
            signals=tuple(result.get("signals", []) or []),
            active_watchlist=dict(active_watchlist),
            watchlist_cash_fit=dict(result.get("watchlist_cash_fit") or {}),
            cash_available_for_csp=result.get("cash_available_for_csp"),
            broker_buying_power=result.get("broker_buying_power"),
            cash_reserved_for_csp=result.get("cash_reserved_for_csp"),
            preflight=dict(result.get("preflight") or {}),
            campaigns=tuple(campaigns),
            roll_candidates=tuple(result.get("roll_candidates") or []),
            deployment_plan=deployment,
            next_actions=tuple(actions),
            evidence=evidence,
            funnel=funnel,
        )

    def latest(self) -> WheelRunSnapshot | None:
        return self._latest_snapshot

    def _publish(self, snapshot: WheelRunSnapshot, observation, events) -> None:
        """Persist one snapshot with its account observation, then sweep retention.

        Order matters: the decision and the observation commit in one
        transaction and ``latest()`` serves the new run before any maintenance
        work runs, so cleanup can never delay or block publishing. Retention is
        time-gated inside ``db.maintenance`` (at most once per day), which is
        what keeps a container that stays up for months from growing the
        snapshot tables without bound.
        """
        self._db.save_run_publication(snapshot, portfolio_snapshot=observation, events=events)
        self._latest_snapshot = snapshot
        self._run_retention_maintenance()

    def _run_retention_maintenance(self) -> None:
        """Run the injected maintenance hook; never let it fail a published run."""
        if self._maintenance_hook is None:
            return
        try:
            self._maintenance_hook()
        except Exception as exc:
            logger.warning("Retention prune failed (ignored; run stays published): %s", exc)

    def _build_portfolio_observation(self, run_id, env, opaque_account, captured_at, portfolio_context):
        """Build the account observation row and inferred events for one run.

        Also diffs positions against the previous snapshot to infer trade events
        (entry/exit/roll/assignment). Returns ``(None, [])`` when the observation
        cannot be built, so a decision is still published without inventing
        growth history. The caller commits the observation in the SAME
        transaction as the run (C11).
        """
        try:
            from core.portfolio_snapshot import build_portfolio_snapshot
            from core.position_diff import infer_trade_events

            # C04: the previous (baseline) book is scoped to this run's
            # environment and opaque account — never another account's book.
            previous = self._db.get_latest_portfolio_snapshot(env=env, account_id=opaque_account)
            snapshot = build_portfolio_snapshot(
                portfolio_context=portfolio_context,
                run_id=run_id,
                env=env,
                opaque_account=opaque_account,
                captured_at=captured_at or utc_now_iso(),
            )
            events = infer_trade_events(previous, snapshot)
            for event in events:
                event.setdefault("details", {})["run_id"] = run_id
                # C05: inference never knows fill prices — provenance is
                # "inferred" and pnl stays NULL (unknown), never fabricated.
                event["provenance"] = "inferred"
            return snapshot, events
        except Exception as exc:
            logger.warning("Portfolio observation unavailable for run %s: %s", run_id, exc)
            return None, []


def start_background_refresh(runner: WheelRunner) -> RefreshAttempt | None:
    """Start one refresh and return its already-persisted queued attempt, or None if busy."""
    if not _refresh_lock.acquire(blocking=False):
        logger.info("Refresh already running; skipping")
        return None

    attempt = None
    try:
        attempt = runner.queue_refresh_attempt()

        def _run():
            try:
                runner.refresh(attempt_id=attempt.attempt_id, already_queued=True)
            except Exception as exc:
                logger.error(f"Background refresh failed: {exc}")
            finally:
                _refresh_lock.release()

        threading.Thread(target=_run, name="wheel-refresh", daemon=True).start()
    except Exception as exc:
        if attempt is not None:
            failed_at = utc_now_iso()
            runner._persist_attempt(
                RefreshAttempt(
                    attempt_id=attempt.attempt_id,
                    run_id=None,
                    state=ATTEMPT_FAILED,
                    stage=ATTEMPT_STAGE_IDLE,
                    finished_at=failed_at,
                    latest_error="Could not start refresh worker.",
                    latest_failure_at=failed_at,
                )
            )
        _refresh_lock.release()
        logger.error("Could not start background refresh worker: %s", exc)
        raise
    return attempt
