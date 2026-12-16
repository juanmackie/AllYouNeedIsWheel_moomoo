"""
Wheel run API — immutable snapshot + refresh attempt state.

GET  /api/run               -> latest attempt + latest completed snapshot
GET  /api/run/revision      -> cheap change token for the polling client
POST /api/run/refresh       -> start one background refresh (serialized)
GET  /api/run/copy-check    -> read-only copy revalidation before a clipboard write
GET  /api/run/strategy-evidence -> read-only replay/promotion evidence for the
                                   ranking currently in use
"""

import logging
import time
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from api.routes.utils import get_db as _get_db
from core.run_model import (
    MODE_LIVE,
    MODE_REVIEW_ONLY,
    MODE_STAGED,
    SESSION_OPEN,
    SESSION_UNKNOWN,
    build_eligibility_view,
    fresh_quote_map,
    max_tradeable_age_sec,
    recompute_effective_snapshot,
    resolve_coverage_truth,
    resolve_session_context,
)
from core.scoring_factors import parse_broker_timestamp
from core.utils import market_now
from core.utils import normalize_expiration as _normalize_expiration
from core.wheel_runner import start_background_refresh

logger = logging.getLogger("api.routes.run")

bp = Blueprint("run", __name__, url_prefix="/api/run")


def _get_runner():
    import api

    return api.get_service("wheel_runner")


def _get_options_service():
    import api

    return api.get_service("options")


@bp.route("", methods=["GET"])
def get_run_state():
    """Return the latest refresh attempt and the latest completed snapshot."""
    db = _get_db()
    attempt = db.get_latest_attempt() if db is not None else None
    from api.services.config import get_current_identity

    identity_env, identity_account = get_current_identity(db)
    snapshot = db.get_latest_snapshot(env=identity_env, account_id=identity_account) if db is not None else None
    view = recompute_effective_snapshot(snapshot)
    # C14: read-time derived field, like eligibility — only what changed since
    # the previous publication, so an unchanged book costs one line of attention.
    changes = _changes_for_run(db, view, identity_env, identity_account)
    if isinstance(view, dict):
        view["changes"] = changes
    return jsonify(
        {
            "attempt": attempt,
            "snapshot": view,
            # Owner-recorded taken links for the run on screen, so a card can show
            # that it was acted on without a second request or a browser-side guess.
            "taken_links": _taken_links_for_run(db, view, identity_env, identity_account),
        }
    )


def _changes_for_run(db, view, env, account_id) -> dict | None:
    """Material changes between the run on screen and the previous publication.

    Read-only over stored snapshots. Stable action identity means rank movement
    alone produces no change; a verdict, quantity, price, deadline or blocking
    reason change is reported as a revision of the same action.
    """
    from core.run_changes import diff_actions

    run = (view or {}).get("run") or {}
    current_run_id = str(run.get("run_id") or "")
    if db is None or not current_run_id:
        return None
    current_published_at = str(run.get("published_at") or "") or None
    try:
        previous = _previous_run_snapshot(db, current_run_id, current_published_at, env, account_id)
    except Exception as exc:  # a diff must never break the run view
        logger.warning("Run change diff unavailable: %s", exc)
        return None
    if previous is None:
        return {
            "first_publication": True,
            "new": [],
            "changed": [],
            "resolved": [],
            "unchanged_count": 0,
            "material_change_count": 0,
            "current_action_count": len((view or {}).get("next_actions") or []),
            "current_run_id": current_run_id,
        }
    diff = diff_actions(previous.get("next_actions"), (view or {}).get("next_actions"))
    previous_run = previous.get("run") or {}
    diff.update(
        first_publication=False,
        previous_run_id=str(previous_run.get("run_id") or ""),
        previous_published_at=previous_run.get("published_at"),
        current_run_id=current_run_id,
    )
    return diff


def _published_at(value) -> datetime | None:
    """Parse a stored ISO publication time; None when absent or malformed."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _published_after(candidate_at, current_at) -> bool:
    """True only when both times are comparable and the candidate is newer."""
    candidate = _published_at(candidate_at)
    current = _published_at(current_at)
    if candidate is None or current is None:
        return False
    return candidate > current


def _previous_run_snapshot(db, current_run_id, current_published_at, env, account_id):
    """The newest stored run older than the one on screen, or None.

    Prefers the atomic repository lookup. A handle without a usable result
    (test double, older facade) falls back to the bounded history scan, which
    skips any candidate published after the current run so an intervening
    publication can never invert the diff.
    """
    reader = getattr(db, "get_previous_run_snapshot", None)
    if callable(reader):
        try:
            stored = reader(
                current_run_id,
                before_published_at=current_published_at,
                env=env,
                account_id=account_id,
            )
        except Exception as exc:
            logger.warning("Previous run lookup unavailable: %s", exc)
            stored = None
        if isinstance(stored, dict):
            candidate = recompute_effective_snapshot(stored)
            candidate_run = (candidate or {}).get("run") or {}
            candidate_run_id = str(candidate_run.get("run_id") or "")
            if candidate_run_id and candidate_run_id != current_run_id:
                return candidate

    if not hasattr(db, "get_run_snapshots"):
        return None
    for stored in db.get_run_snapshots(env=env, account_id=account_id, limit=2) or []:
        candidate = recompute_effective_snapshot(stored)
        candidate_run = (candidate or {}).get("run") or {}
        candidate_run_id = str(candidate_run.get("run_id") or "")
        if not candidate_run_id or candidate_run_id == current_run_id:
            continue
        if _published_after(candidate_run.get("published_at"), current_published_at):
            continue
        return candidate
    return None


@bp.route("/revision", methods=["GET"])
def get_run_revision():
    """Cheap change token for the shared poll (no snapshot JSON parse).

    P6: the dashboard polls this small response and fetches the full run state
    only when the token changes. The token covers the published run identity and
    the refresh attempt's state/stage plus a coarse progress bucket, so a scan is
    still watchable without re-sending the whole snapshot every few seconds.
    """
    db = _get_db()
    from api.services.config import get_current_identity

    identity_env, identity_account = get_current_identity(db)
    attempt = db.get_latest_attempt() if db is not None else None
    identity = None
    if db is not None and hasattr(db, "get_latest_publication_identity"):
        try:
            identity = db.get_latest_publication_identity(env=identity_env, account_id=identity_account)
        except Exception as exc:
            logger.warning("Publication identity unavailable: %s", exc)
    attempt_state = str((attempt or {}).get("state") or "idle")
    attempt_stage = str((attempt or {}).get("stage") or "")
    try:
        progress_bucket = int(round(float((attempt or {}).get("progress") or 0.0) * 10))
    except (TypeError, ValueError):
        progress_bucket = 0
    if attempt_state not in ("queued", "refreshing"):
        progress_bucket = 0
    current_run_id = str((identity or {}).get("run_id") or "")
    # Read-time freshness flips a published run from tradeable to stale with no
    # new publication and no attempt, so an open tab must re-read periodically.
    # A one-minute bucket bounds how long a stale actionable view can survive.
    freshness_bucket = str(int(time.time() // 60)) if current_run_id else ""
    taken_signature = ""
    if db is not None and current_run_id:
        try:
            from api.services.taken_links import read_taken_links

            links = [
                link
                for link in read_taken_links(db, identity_env, identity_account)
                if str(link.get("run_id") or "") == current_run_id
            ]
            latest = max((str(link.get("recorded_at") or "") for link in links), default="")
            taken_signature = f"{len(links)}@{latest}"
        except Exception as exc:  # a token read must never fail the poll
            logger.warning("Taken-link token unavailable: %s", exc)
    revision = "|".join(
        [
            current_run_id,
            str((identity or {}).get("published_at") or ""),
            str((attempt or {}).get("attempt_id") or ""),
            attempt_state,
            attempt_stage,
            str(progress_bucket),
            freshness_bucket,
            taken_signature,
        ]
    )
    return jsonify(
        {
            "revision": revision,
            "run_id": (identity or {}).get("run_id"),
            "published_at": (identity or {}).get("published_at"),
            "status": (identity or {}).get("status"),
            "attempt": attempt,
        }
    )


@bp.route("/strategy-evidence", methods=["GET"])
def get_strategy_evidence():
    """Read-only strategy evidence behind the ranking currently in use.

    Answers "has this ranking been shown to make money?" from the offline replay
    report (``tools/replay_signals.py`` + ``tools/promotion_check.py``). When no
    report exists the answer is an explicit empty result with the reason — never
    a fabricated track record. Offline analysis only; it cannot change a rank,
    a gate or a published decision.
    """
    from core.strategy_evidence import load_strategy_evidence

    return jsonify(load_strategy_evidence()), 200


def _taken_links_for_run(db, view, env, account_id) -> list:
    """Owner-recorded taken links that belong to the run currently on screen.

    Read-only and locally scoped (no broker call). Links for other runs are not
    returned: a card may only claim the recommendation from its own run.
    """
    if db is None or not isinstance(view, dict):
        return []
    run_id = str((view.get("run") or {}).get("run_id") or "")
    if not run_id:
        return []
    from api.services.taken_links import read_taken_links

    return [link for link in read_taken_links(db, env, account_id) if link.get("run_id") == run_id]


@bp.route("/link-suggestions", methods=["GET"])
def get_link_suggestions():
    """Recent unlinked short fills that match a published pick (read-only suggestions).

    Local SQLite only. Nothing is recorded here: each suggestion is confirmed by
    the owner through ``POST /api/run/taken``.
    """
    from api.routes.utils import error_response
    from api.services.config import get_current_identity
    from api.services.link_suggestions import suggest_links

    db = _get_db()
    if db is None:
        return error_response("Database not available", status_code=503)
    try:
        env, account_id = get_current_identity(db)
        suggestions = suggest_links(db, env, account_id)
    except Exception as exc:
        logger.warning("Link suggestions unavailable: %s", exc)
        return error_response("Link suggestions unavailable", status_code=500)
    return jsonify({"ok": True, "suggestions": suggestions, "count": len(suggestions)})


@bp.route("/refresh", methods=["POST"])
def refresh():
    """Start one bounded background refresh; returns 202 with attempt state."""
    runner = _get_runner()
    accepted_attempt = start_background_refresh(runner)
    db = _get_db()
    started = accepted_attempt is not None
    if started:
        attempt = accepted_attempt.to_dict()
    else:
        attempt = db.get_latest_attempt() if db is not None else None
    return jsonify({"started": started, "attempt": attempt}), (202 if started else 409)


def _find_published_run_view(db, run_id, env, account_id) -> dict | None:
    """Return the effective view of one stored run by id, or None.

    A taken link may be recorded after the dashboard has moved on (the owner
    trades the evening run at the next US open and marks it later), so the link
    is validated against published history, not only the run currently on
    screen. Still evidence-backed: the run must exist for this account, and the
    contract must have been in that run's shortlist.
    """
    requested = str(run_id or "").strip()
    if db is None or not requested:
        return None
    reader = getattr(db, "get_run_snapshot", None)
    if callable(reader):
        try:
            stored = reader(requested, env=env, account_id=account_id)
        except Exception:
            stored = None
        # A real lookup answers for the whole history, not just the newest
        # page. Test doubles return a non-dict, so they keep the bounded scan.
        if isinstance(stored, dict):
            view = recompute_effective_snapshot(stored)
            if isinstance(view, dict) and str((view.get("run") or {}).get("run_id") or "") == requested:
                return view
            return None
    if not hasattr(db, "get_run_snapshots"):
        return None
    try:
        snapshots = db.get_run_snapshots(env=env, account_id=account_id, limit=500) or []
    except Exception:
        return None
    for snapshot in snapshots:
        view = recompute_effective_snapshot(snapshot)
        if isinstance(view, dict) and str((view.get("run") or {}).get("run_id") or "") == requested:
            return view
    return None


@bp.route("/taken", methods=["POST"])
def mark_recommendation_taken():
    """Record that the owner acted on a recommendation from a published run.

    Owner-recorded journal evidence, not broker evidence: fills alone cannot say
    which recommendation they came from, and this account's fills show trades
    whose strike differs from the suggested one. Validates the run id against
    stored published history and the contract against that run's shortlist, then
    stores an owner-recorded link (no broker call, no order or unlock surface —
    see ``api/services/taken_links.py``). Idempotent per (run, recommended
    contract).
    """
    from api.routes.utils import enforce_route_rate_limit, error_response
    from api.services.taken_links import TakenLinkError, record_taken_link

    allowed, retry_after = enforce_route_rate_limit(
        "run_taken", request.remote_addr or "local", max_requests=30, window_seconds=60
    )
    if not allowed:
        return error_response("Rate limit exceeded", status_code=429, retry_after=retry_after)

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return error_response("Request body must be a JSON object", status_code=400)

    run_id = str(body.get("run_id") or "").strip()
    ticker = str(body.get("ticker") or "").strip()
    option_type = str(body.get("option_type") or "").upper()
    expiration = _normalize_expiration(body.get("expiration") or "")
    try:
        strike = float(body.get("strike", 0) or 0)
    except (TypeError, ValueError):
        strike = 0.0
    if not run_id or not ticker or option_type not in ("CALL", "PUT") or not expiration or strike <= 0:
        return error_response(
            "Invalid taken-link parameters: run_id, ticker, option_type, expiration and strike are required",
            status_code=400,
        )

    db = _get_db()
    if db is None:
        return error_response("Database not available", status_code=503)

    from api.services.config import get_current_identity

    identity_env, identity_account = get_current_identity(db)
    view = _find_published_run_view(db, run_id, identity_env, identity_account)
    if view is None:
        return error_response(
            "run_id is not a published run for this account",
            status_code=404,
        )

    contract, lane = _find_contract(view, ticker, option_type, expiration, strike)
    if contract is None:
        return error_response("Contract is not in that run's shortlist", status_code=404)

    try:
        result = record_taken_link(
            db,
            run_id=run_id,
            lane=lane,
            recommendation={
                "ticker": ticker,
                "option_type": option_type,
                "expiration": expiration,
                "strike": strike,
            },
            traded=body.get("traded"),
            env=identity_env,
            account_id=identity_account,
        )
    except TakenLinkError as exc:
        return error_response(str(exc), status_code=400)

    return jsonify({"ok": True, "idempotent": result["idempotent"], "link": result["link"]})


def _contract_fingerprint(ticker: str, option_type: str, expiration: str, strike) -> str:
    try:
        return f"{str(ticker).strip().upper()}|{str(option_type).strip().upper()}|{_normalize_expiration(expiration)}|{float(strike):.2f}"
    except (TypeError, ValueError):
        return ""


def _find_contract(view: dict, ticker, option_type, expiration, strike):
    """Locate a contract in any copy-addressable lane.

    Returns ``(candidate, lane)`` or ``(None, None)``. Lanes mirror
    ``core.run_model.CANDIDATE_LANES`` so candidates outside the combined
    top-3 shortlist (csp_picks / cc_decisions) get the same copy revalidation.
    """
    target = _contract_fingerprint(ticker, option_type, expiration, strike)
    if not target:
        return None, None
    from core.run_model import CANDIDATE_LANES

    for lane in CANDIDATE_LANES:
        for candidate in view.get(lane) or []:
            if not isinstance(candidate, dict):
                continue
            if (
                _contract_fingerprint(
                    candidate.get("ticker", ""),
                    candidate.get("option_type", ""),
                    candidate.get("expiration", ""),
                    candidate.get("strike", 0),
                )
                == target
            ):
                return candidate, lane
    return None, None


def _broker_quote_age_sec(option: dict, now_utc: datetime) -> float | None:
    """Age (seconds) of the BROKER quote time; None when missing or not parseable.

    ``quote_fetched_at_utc`` is the instant this app read the quote. After a
    live copy-time fetch it is always seconds old, so it cannot show whether
    the market is open. Only the broker ``update_time`` (US Eastern) can.
    """
    parsed = parse_broker_timestamp(option.get("update_time") or option.get("quote_update_time"))
    if parsed is None:
        return None
    return (now_utc - parsed.astimezone(timezone.utc)).total_seconds()


def evaluate_copy_check(
    view: dict | None,
    requested: dict,
    now_utc: datetime | None = None,
    now_et: datetime | None = None,
    fetch_live_chain=None,
    fetch_live_positions=None,
) -> dict:
    """Read-only copy revalidation against the CURRENT snapshot view.

    ``fetch_live_chain(ticker, expiration, right, strike)`` returns a dict:
    ``{"source": "broker"|"persisted-broker"|None, "option": {...}|None,
    "quote_fetched_at_utc": str}`` — resolution authority for staged mode.
    Pure when ``fetch_live_chain`` is None (live/review_only still correct).
    """
    now_et = now_et or market_now()
    now_utc = now_utc or now_et.astimezone(timezone.utc)
    view = view or {}
    kind = str(requested.get("kind") or "open").lower()
    if kind in {"close", "roll"}:
        from api.services.ticket_validation import validate_exit_ticket

        return validate_exit_ticket(
            view,
            requested,
            now_et=now_et,
            now_utc=now_utc,
            fetch_quote=fetch_live_chain,
            fetch_positions=fetch_live_positions,
            find_contract=_find_contract,
        )
    if kind != "open":
        return {
            "ok": False,
            "matched_run": False,
            "matched_contract": False,
            "mode": MODE_REVIEW_ONLY,
            "reasons": ["invalid ticket kind"],
        }
    run = view.get("run") or {}
    payload = {
        "ok": True,
        "matched_run": False,
        "matched_contract": False,
        "mode": MODE_REVIEW_ONLY,
        "reasons": [],
        "run_id": run.get("run_id", ""),
        "contract": None,
        "signal_lane": None,
        "verified_at": now_utc.isoformat(),
    }
    if not run:
        payload["reasons"] = ["no completed run available"]
        return payload

    payload["run_id"] = run.get("run_id", "")
    requested_run_id = str(requested.get("run_id") or "").strip()
    payload["matched_run"] = bool(requested_run_id) and requested_run_id == run.get("run_id", "")

    session_state, session_reasons = resolve_session_context(run, now_et)
    coverage_truth, coverage_reasons = resolve_coverage_truth(run, session_state)
    quotes_fresh, _ = fresh_quote_map(
        run.get("quote_fetched_at") or {},
        max_tradeable_age_sec(run),
        now_utc,
    )
    build_eligibility_view(view, now_utc, now_et)

    ticker = str(requested.get("ticker") or "").strip()
    option_type = str(requested.get("option_type") or "").upper()
    expiration = _normalize_expiration(requested.get("expiration") or "")
    try:
        strike = float(requested.get("strike", 0) or 0)
    except (TypeError, ValueError):
        strike = 0.0

    contract, signal_lane = _find_contract(view, ticker, option_type, expiration, strike)
    payload["matched_contract"] = contract is not None
    if contract is None:
        payload["reasons"] = ["contract no longer in the current signal shortlist"]
        return payload
    payload["signal_lane"] = signal_lane
    if signal_lane == "roll_candidates":
        payload["reasons"] = ["replacement contract requires a roll ticket and current short-position confirmation"]
        payload["contract"] = contract
        return payload
    quantity = requested.get("quantity")
    if quantity is not None:
        try:
            quantity = float(quantity)
            if (
                quantity <= 0
                or quantity != int(quantity)
                or quantity > int(contract.get("recommended_contracts", 0) or 0)
            ):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            payload["reasons"] = ["requested quantity exceeds the current recommendation"]
            return payload

    def _stage_decision():
        # staged requires complete coverage + a copy-eligible candidate
        if coverage_truth != "complete":
            return MODE_REVIEW_ONLY, list(coverage_reasons or ["coverage incomplete — cannot stage"]), None
        if not bool(contract.get("copy_eligible")) or int(contract.get("recommended_contracts", 0) or 0) <= 0:
            return MODE_REVIEW_ONLY, ["candidate is not copy eligible"], None
        # Authoritative last-session evidence from OpenD right now.
        if fetch_live_chain is None:
            return MODE_REVIEW_ONLY, ["staged evidence must be re-checked against OpenD at copy time"], None
        evidence = None
        try:
            evidence = fetch_live_chain(
                ticker=ticker,
                expiration=expiration,
                right="C" if option_type == "CALL" else "P",
                strike=strike,
            )
        except Exception as exc:  # pragma: no cover - defensive only
            logger.warning(
                "Copy-check OpenD evidence fetch failed for %s %s %s: %s", ticker, option_type, expiration, exc
            )
            evidence = None
        if not evidence or evidence.get("option") is None:
            return (
                MODE_REVIEW_ONLY,
                ["no fresh broker evidence at copy time (OpenD unavailable or persisted fallback)"],
                evidence,
            )
        if evidence.get("source") != "broker":
            return (
                MODE_REVIEW_ONLY,
                ["no fresh broker evidence at copy time (persisted snapshots are never staged)"],
                evidence,
            )
        # The broker IS serving current-session quotes => market is open; never stage.
        option = evidence.get("option") or {}
        age = _broker_quote_age_sec(option, now_utc)
        if age is not None and age < max_tradeable_age_sec(run):
            return (
                MODE_REVIEW_ONLY,
                ["market appears open now (fresh broker quotes) — refresh for live copy; staging blocked"],
                evidence,
            )
        from api.services.ticket_validation import repair_open_blocker

        blocker = repair_open_blocker(
            contract,
            option,
            quantity or int(contract.get("recommended_contracts", 0) or 0),
            view.get("preset") or {},
            fetch_live_positions,
        )
        if blocker:
            return MODE_REVIEW_ONLY, [blocker], evidence
        return MODE_STAGED, list(session_reasons or []), evidence

    if session_state == SESSION_UNKNOWN:
        payload["mode"] = MODE_REVIEW_ONLY
        payload["reasons"] = list(session_reasons or ["no broker session evidence"])
        payload["contract"] = contract
        return payload

    if session_state == SESSION_OPEN:
        if coverage_truth != "complete":
            payload["mode"] = MODE_REVIEW_ONLY
            payload["reasons"] = list(coverage_reasons or ["coverage incomplete"])
            payload["contract"] = contract
            return payload
        if not quotes_fresh:
            payload["mode"] = MODE_REVIEW_ONLY
            payload["reasons"] = ["broker quote evidence is stale"]
            payload["contract"] = contract
            return payload
        if not bool(contract.get("copy_eligible")) or int(contract.get("recommended_contracts", 0) or 0) <= 0:
            payload["mode"] = MODE_REVIEW_ONLY
            payload["reasons"] = ["candidate is not copy eligible"]
            payload["contract"] = contract
            return payload
        intent = contract.get("covered_call_intent") or (contract.get("wheel_decision") or {}).get(
            "covered_call_intent"
        )
        if intent == "repair":
            from api.services.ticket_validation import repair_open_blocker

            try:
                evidence = fetch_live_chain(ticker=ticker, expiration=expiration, right="C", strike=strike)
                quote = evidence.get("option") or {}
                age = _broker_quote_age_sec(quote, now_utc)
                blocker = (
                    "fresh broker repair quote unavailable"
                    if evidence.get("source") != "broker" or age is None or age < 0 or age > max_tradeable_age_sec(run)
                    else repair_open_blocker(
                        contract,
                        quote,
                        quantity or int(contract.get("recommended_contracts", 0) or 0),
                        view.get("preset") or {},
                        fetch_live_positions,
                    )
                )
            except Exception:
                blocker = "fresh broker repair quote unavailable"
            if blocker:
                payload["reasons"] = [blocker]
                payload["contract"] = contract
                return payload
            contract = {**contract, **quote}
        payload["mode"] = MODE_LIVE
        payload["contract"] = contract
        payload["reasons"] = []
        return payload

    # closed / holiday-shortened -> staged revalidation (authoritative OpenD check)
    mode, reasons, evidence = _stage_decision()
    payload["mode"] = mode
    payload["reasons"] = reasons
    if mode == MODE_STAGED:
        merged = dict(contract)
        for field in (
            "bid",
            "ask",
            "bid_premium_per_contract",
            "limit_target_per_contract",
            "premium_per_contract",
            "mid_price",
            "quote_fetched_at_utc",
            "quote_timestamp",
        ):
            if evidence and evidence.get("option", {}).get(field) is not None:
                merged[field] = evidence["option"].get(field)
        if evidence and evidence.get("quote_fetched_at_utc"):
            merged["quote_fetched_at_utc"] = evidence["quote_fetched_at_utc"]
        payload["contract"] = merged
    else:
        payload["contract"] = contract
    return payload


@bp.route("/copy-check", methods=["GET"])
def run_copy_check():
    """Read-only revalidation for a copy-to-ticket click.

    Validates against the CURRENT snapshot (run id + contract fingerprint),
    classifies mode, and for staged re-fetches the last-session option chain
    directly from OpenD through the existing cache/rate-limit path. Never
    writes, modifies, or cancels anything.
    """
    from api.routes.utils import enforce_route_rate_limit, error_response

    allowed, retry_after = enforce_route_rate_limit(
        "run_copy_check", request.remote_addr or "local", max_requests=30, window_seconds=60
    )
    if not allowed:
        return error_response("Rate limit exceeded", status_code=429, retry_after=retry_after)

    ticker = request.args.get("ticker", "").strip()
    option_type = str(request.args.get("option_type", "")).upper()
    expiration = _normalize_expiration(request.args.get("expiration", ""))
    try:
        strike = float(request.args.get("strike", 0) or 0)
    except (TypeError, ValueError):
        strike = 0.0
    run_id = request.args.get("run_id", "").strip()
    kind = str(request.args.get("kind") or "open").lower()
    if kind not in {"open", "close", "roll"}:
        return error_response("Invalid ticket kind", status_code=400)

    if not ticker or option_type not in ("CALL", "PUT") or not expiration or strike <= 0:
        return error_response("Invalid copy-check parameters", status_code=400)

    db = _get_db()
    from api.services.config import get_current_identity

    identity_env, identity_account = get_current_identity(db)
    snapshot = db.get_latest_snapshot(env=identity_env, account_id=identity_account) if db is not None else None
    view = recompute_effective_snapshot(snapshot)
    if not isinstance(view, dict) or not view.get("run"):
        return jsonify(
            {
                "ok": False,
                "matched_run": False,
                "matched_contract": False,
                "mode": MODE_REVIEW_ONLY,
                "reasons": ["no completed run available"],
                "run_id": run_id,
                "contract": None,
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    payload = evaluate_copy_check(
        view,
        {
            "run_id": run_id,
            "ticker": ticker,
            "option_type": option_type,
            "expiration": expiration,
            "strike": strike,
            "kind": kind,
            "quantity": request.args.get("quantity"),
            "close_expiration": _normalize_expiration(request.args.get("close_expiration", "")),
            "close_strike": request.args.get("close_strike"),
        },
        fetch_live_chain=_options_service_fetch_live_chain,
        fetch_live_positions=_options_service_fetch_live_positions,
    )
    return jsonify(payload)


def _options_service_fetch_live_positions():
    service = _get_options_service()
    return service.get_portfolio_context(refresh=True)


def _options_service_fetch_live_chain(*, ticker, expiration, right, strike):
    """Direct-from-OpenD chain fetch for staged revalidation (read-only)."""
    try:
        from api.services.options_data import fetch_option_chain_live_first

        service = _get_options_service()
        conn = service.ensure_connection() if hasattr(service, "ensure_connection") else None
        if conn is None:
            return {"source": None, "option": None, "error": "OpenD unavailable"}
        config = service.config if hasattr(service, "config") else {}
        db = service.db if hasattr(service, "db") else None
        chain = fetch_option_chain_live_first(conn, db, config, ticker, expiration, right, target_strike=float(strike))
    except Exception as exc:  # pragma: no cover - defensive only
        logger.warning("copy-check live chain unavailable for %s %s %s: %s", ticker, expiration, right, exc)
        return {"source": None, "option": None, "error": str(exc)}
    if not chain or not chain.get("options"):
        return {"source": None, "option": None, "error": "no chain returned"}
    source = str(chain.get("chain_source") or "").strip().lower()
    match = None
    for opt in chain.get("options") or []:
        try:
            if abs(float(opt.get("strike", -1)) - float(strike)) < 0.005:
                match = opt
                break
        except (TypeError, ValueError):
            continue
    if match is None:
        return {
            "source": "broker" if source == "broker" else source or None,
            "option": None,
            "error": "contract not in chain",
        }
    quote_ts = (
        chain.get("quote_timestamp", "")
        or match.get("quote_fetched_at_utc", "")
        or match.get("quote_timestamp", "")
        or chain.get("quote_fetched_at_utc", "")
    )
    return {
        "source": "broker" if source == "broker" else "persisted-broker",
        "option": match,
        "quote_fetched_at_utc": quote_ts,
    }
