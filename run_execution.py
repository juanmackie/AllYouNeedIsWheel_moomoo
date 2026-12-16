#!/usr/bin/env python3
"""Operator entry point for the isolated Moomoo wheel execution daemon.

Safe by default: SIMULATE, ``dry_run``, ``exits_only``, and the US session
check on. Every order action goes through ``execution.broker`` and
``execution.engine``; read-only market and position evidence comes from
``core.connection_manager`` with ``readonly=True``. This module never imports
the Moomoo SDK and never names one of its order-entry members.

REAL money needs both ``--realmoney`` and ``--confirm-real``, plus
``--live-submit`` before anything leaves the process. The trade PIN is never a
CLI argument: it is read from ``MOOMOO_TRADE_PIN_FILE`` (one line) or prompted
for with ``getpass`` and never logged or printed.

Examples::

    python run_execution.py --status
    python run_execution.py --kill "manual stop" --all-envs
    python run_execution.py --loop --interval-sec 300
    python run_execution.py --once --live-submit --realmoney --confirm-real --account-id 12345678
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import signal
import sys
import threading
from datetime import datetime
from logging import getLogger
from pathlib import Path

from core.utils import market_now, safe_float
from execution.broker import MoomooExecutionBroker, format_us_option_code
from execution.daemon import DEFAULT_INTERVAL_SEC, MIN_CLI_INTERVAL_SEC, ExecutionDaemon, InstanceLock
from execution.engine import EXECUTION_MODES, ExecutionEngine, RiskLimits
from execution.ledger import ExecutionLedger, redact_intent_key
from execution.probe import run_simulate_probe

logger = getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent
ENV_SIMULATE = "SIMULATE"
ENV_REAL = "REAL"
DEFAULT_LEDGER_PATH = "execution_ledger.db"
STATUS_RECENT_LIMIT = 20
RESOLVABLE_STATES = ("CANCELLED", "FILLED")
FAILURE_REPORT_STATUSES = frozenset({"error", "killed", "halted"})


# --------------------------------------------------------------------------- #
# CLI parsing
# --------------------------------------------------------------------------- #
def _interval_arg(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"invalid interval {text!r}: expected a number of seconds") from None
    if value < MIN_CLI_INTERVAL_SEC:
        raise argparse.ArgumentTypeError(
            f"--interval-sec must be at least {MIN_CLI_INTERVAL_SEC:g}s (got {value:g}); "
            "a shorter loop only burns the OpenD quota"
        )
    return value


def _positive_int_arg(text: str) -> int:
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"invalid integer {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the operator parser; exactly one action flag is required."""
    parser = argparse.ArgumentParser(
        description="Wheel execution daemon (signals drive the engine; no order is placed without --live-submit).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--once", action="store_true", help="Run one bounded execution cycle")
    action.add_argument("--loop", action="store_true", help="Run cycles inside the US regular session")
    action.add_argument("--status", action="store_true", help="Print ledger state as JSON (no broker calls)")
    action.add_argument("--probe-sim", action="store_true", help="Probe the SIMULATE execution surface")
    action.add_argument("--kill", metavar="REASON", help="Trip the persistent kill switch")
    action.add_argument("--unkill", action="store_true", help="Clear the persistent kill switch")
    action.add_argument("--cancel-all", action="store_true", help="Cancel every open order for the account")
    action.add_argument("--approve", metavar="ACTION_ID", help="Approve one published action")
    action.add_argument("--revoke", metavar="ACTION_ID", help="Revoke one approval")
    action.add_argument(
        "--resolve-order", metavar="INTENT_KEY", help="Resolve an UNKNOWN ledger order after broker check"
    )

    parser.add_argument("--host", default=None, help="OpenD host (default: connection config)")
    parser.add_argument("--port", type=int, default=None, help="OpenD port (default: connection config)")
    parser.add_argument("--account-id", default=None, help="Broker account id (REAL requires it explicitly)")
    parser.add_argument("--ledger-path", default=None, help="Execution ledger database file")
    parser.add_argument("--lock-path", default=None, help="Single-instance lock file for --loop/--once")
    parser.add_argument(
        "--reclaim-stale-lock",
        action="store_true",
        help="Reclaim an existing --loop lock file when its recorded PID is confirmed dead",
    )
    parser.add_argument("--heartbeat-path", default=None, help="JSON heartbeat file updated every cycle")
    parser.add_argument(
        "--heartbeat-sec",
        type=float,
        default=safe_float(os.environ.get("EXECUTION_HEARTBEAT_SEC"), 0.0) or 0.0,
        help="Optional periodic webhook heartbeat interval in seconds (0 disables)",
    )
    parser.add_argument("--db-path", default=None, help="Options database file holding published runs")
    parser.add_argument(
        "--interval-sec",
        type=_interval_arg,
        default=DEFAULT_INTERVAL_SEC,
        help=f"Seconds between loop cycles (minimum {MIN_CLI_INTERVAL_SEC:g})",
    )
    parser.add_argument("--max-cycles", type=_positive_int_arg, default=None, help="Stop the loop after N cycles")
    parser.add_argument("--mode", choices=EXECUTION_MODES, default="exits_only", help="Execution mode")
    parser.add_argument("--max-contracts", type=_positive_int_arg, default=5, help="Contracts per order / approval cap")
    parser.add_argument("--max-orders-day", type=_positive_int_arg, default=10, help="Orders allowed per trading day")
    parser.add_argument("--max-notional-day", type=float, default=50_000.0, help="Daily notional ceiling in USD")
    parser.add_argument("--min-roll-credit", type=float, default=0.0, help="Minimum net credit for a roll")
    parser.add_argument("--allow-tickers", default="", help="Comma-separated open-candidate allowlist")
    parser.add_argument("--enable-combo-rolls", action="store_true", help="Allow combo-order rolls")
    parser.add_argument(
        "--auto-refresh",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Refresh stale/missing snapshots during RTH via WheelRunner (default: on for --loop, off for --once)",
    )
    parser.add_argument(
        "--no-rth-check",
        action="store_true",
        help="Skip the US regular session gate (refused in REAL mode)",
    )
    parser.add_argument("--live-submit", action="store_true", help="Leave dry-run mode and submit real orders")
    parser.add_argument("--realmoney", action="store_true", help="Use the REAL account (needs --confirm-real)")
    parser.add_argument("--confirm-real", action="store_true", help="Second, explicit REAL money confirmation")
    parser.add_argument(
        "--webhook-url",
        default=os.environ.get("EXECUTION_WEBHOOK_URL", ""),
        help="Notification target: https or loopback http only",
    )
    parser.add_argument("--note", default="", help="Operator note stored with an approval")
    parser.add_argument("--revision", default=None, help="Pin an approval to one action revision")
    parser.add_argument(
        "--resolve-state", choices=RESOLVABLE_STATES, default=None, help="Terminal state for --resolve-order"
    )
    parser.add_argument("--filled-qty", type=int, default=None, help="Filled quantity for --resolve-order")
    parser.add_argument("--avg-fill-price", type=float, default=None, help="Average fill price for --resolve-order")
    parser.add_argument("--sample-code", default=None, help="Contract code for the probe, e.g. US.SPY261218P400000")
    parser.add_argument("--submit-test-order", action="store_true", help="Probe with one $0.01 test order, cancelled")
    parser.add_argument(
        "--all-envs",
        action="store_true",
        help=(
            "With --kill/--unkill: also trip/clear the other env's control row for the resolved account id "
            "(a REAL account with a different id still needs its own --kill --realmoney --confirm-real --account-id)"
        ),
    )
    return parser


# --------------------------------------------------------------------------- #
# Context and safety gates
# --------------------------------------------------------------------------- #
def make_pin_provider():
    """Return a callable that yields the trade PIN without ever echoing it."""
    pin_path = str(os.environ.get("MOOMOO_TRADE_PIN_FILE") or "").strip()
    if pin_path:

        def read_pin_file() -> str:
            with open(pin_path, encoding="utf-8") as handle:
                return handle.read().strip()

        return read_pin_file
    return lambda: getpass.getpass("Moomoo trade PIN: ")


def _resolve_local_path(value: str | Path) -> str:
    """Anchor relative DB/ledger/lock paths to the repo root so CWD never splits the desk."""
    path = Path(value)
    if path.is_absolute():
        return str(path)
    return str((REPO_ROOT / path).resolve())


def _context(args: argparse.Namespace) -> dict:
    from config import Config

    config = Config()
    env = ENV_REAL if args.realmoney else ENV_SIMULATE
    config_env = str(config.get("portfolio_env") or ENV_SIMULATE).strip().upper()
    default_account = ""
    if env == ENV_SIMULATE:
        default_account = str(os.environ.get("MOOMOO_SIMULATE_ACCOUNT_ID") or "").strip()
        if not default_account and config_env == ENV_SIMULATE:
            default_account = str(config.get("account_id") or "").strip()
    elif config_env == ENV_REAL:
        default_account = str(config.get("account_id") or "").strip()
    raw_ledger = args.ledger_path or os.environ.get("EXECUTION_LEDGER_PATH") or DEFAULT_LEDGER_PATH
    ledger_path = _resolve_local_path(raw_ledger)
    db_path = _resolve_local_path(args.db_path or str(config.get("db_path") or "options.db"))
    lock_path = _resolve_local_path(args.lock_path) if args.lock_path else f"{ledger_path}.daemon.lock"
    raw_heartbeat = getattr(args, "heartbeat_path", None) or os.environ.get("EXECUTION_HEARTBEAT_PATH")
    heartbeat_path = _resolve_local_path(raw_heartbeat) if raw_heartbeat else f"{ledger_path}.heartbeat.json"
    return {
        "env": env,
        "host": args.host or str(config.get("host") or "127.0.0.1"),
        "port": int(args.port or config.get("port") or 11111),
        "security_firm": str(config.get("security_firm") or "FUTUSECURITIES"),
        "account_id": str(args.account_id or default_account).strip(),
        "db_path": db_path,
        "ledger_path": ledger_path,
        "lock_path": lock_path,
        "heartbeat_path": heartbeat_path,
    }


def guard_arguments(args: argparse.Namespace) -> str:
    """Return the refusal message for an unsafe argument combination, else ""."""
    if args.realmoney and not args.confirm_real:
        return "--realmoney requires --confirm-real: real money is a deliberate, explicit choice"
    if args.probe_sim and args.realmoney:
        return "--probe-sim never touches a REAL account and refuses --realmoney"
    if args.no_rth_check and args.realmoney:
        return "--no-rth-check is refused in REAL mode: session gates protect a real book"
    if getattr(args, "resolve_order", None) and not getattr(args, "resolve_state", None):
        return "--resolve-order requires --resolve-state CANCELLED or FILLED"
    if getattr(args, "all_envs", False) and not (args.kill or args.unkill):
        return "--all-envs is only valid with --kill or --unkill"
    return ""


def _limits(args: argparse.Namespace) -> RiskLimits:
    allow = tuple(ticker.strip().upper() for ticker in str(args.allow_tickers or "").split(",") if ticker.strip())
    return RiskLimits(
        mode=args.mode,
        max_contracts_per_order=args.max_contracts,
        max_orders_per_day=args.max_orders_day,
        max_daily_notional=args.max_notional_day,
        min_roll_net_credit=args.min_roll_credit,
        require_rth=not args.no_rth_check,
        allowed_open_tickers=allow or None,
    )


def _broker(args: argparse.Namespace, context: dict) -> MoomooExecutionBroker:
    real = bool(args.realmoney)
    return MoomooExecutionBroker(
        host=context["host"],
        port=context["port"],
        env=context["env"],
        security_firm=context["security_firm"],
        account_id=context["account_id"],
        dry_run=not args.live_submit,
        allow_real=real,
        confirm_real=real and bool(args.confirm_real),
        enable_combo_orders=bool(args.enable_combo_rolls),
        pin_provider=make_pin_provider() if real and args.live_submit else None,
    )


# --------------------------------------------------------------------------- #
# Read-only evidence for the engine
# --------------------------------------------------------------------------- #
def _position_row(code: str, row: dict) -> dict:
    """One broker position row in the shape the engine and ticket checks read."""
    payload = dict(row)
    payload["symbol"] = str(code)
    payload["position"] = safe_float(row.get("shares", row.get("position", 0)))
    return payload


_BROKER_NET_CASH_SOURCES = frozenset(
    {"usd_net_cash_power", "us_avl_withdrawal_cash", "avl_withdrawal_cash", "available_funds"}
)


def _cash_available_for_csp(account: dict, rows: list[dict]) -> float | None:
    """Compute conservative free cash for CSP opens from a Moomoo portfolio payload."""
    cash = None
    for field in ("available_cash", "cash_balance", "cash_available", "cash"):
        value = safe_float(account.get(field), None)
        if value is not None:
            cash = float(value)
            break
    if cash is None:
        return None
    source = str(account.get("available_cash_source") or "").strip()
    if source in _BROKER_NET_CASH_SOURCES:
        return max(0.0, cash)
    reserved = sum(
        abs(safe_float(row.get("position"), 0.0) or 0.0) * (safe_float(row.get("strike"), 0.0) or 0.0) * 100.0
        for row in rows
        if str(row.get("security_type") or "").upper() == "OPT"
        and str(row.get("option_type") or "").upper() in ("PUT", "P")
        and (safe_float(row.get("position"), 0.0) or 0.0) < 0
    )
    return max(0.0, cash - reserved)


def build_quote_and_position_fetchers(conn):
    """OpenD read-only ``fetch_quote``/``fetch_positions`` for ``ExecutionEngine``.

    ``conn`` is a ``core.connection_manager.MoomooConnection`` built with
    ``readonly=True``, so this path can only query. One option snapshot is read
    per revalidated contract, which is cheaper than a full chain fetch.
    """

    def fetch_positions() -> dict:
        account = conn.get_portfolio() or {}
        positions = account.get("positions") or {}
        rows = [_position_row(code, row or {}) for code, row in positions.items()]
        payload: dict = {"positions": rows}
        cash_for_csp = _cash_available_for_csp(account, rows)
        if cash_for_csp is not None:
            payload["cash_available_for_csp"] = cash_for_csp
        return payload

    def fetch_quote(*, ticker, expiration, right, strike) -> dict:
        try:
            code = format_us_option_code(ticker, right, expiration, strike)
        except ValueError as exc:
            return {"source": None, "option": None, "error": str(exc)}
        option = (conn.get_option_quotes([code]) or {}).get(code)
        if not isinstance(option, dict):
            return {"source": None, "option": None, "error": "contract is not quoted by OpenD"}
        return {"source": "broker", "option": option, "quote_fetched_at_utc": option.get("quote_fetched_at_utc", "")}

    return fetch_quote, fetch_positions


def _connection(context: dict):
    from core.connection_manager import MoomooConnection

    return MoomooConnection(
        host=context["host"],
        port=context["port"],
        readonly=True,
        account_id=context["account_id"] or None,
        portfolio_env=context["env"],
        security_firm=context["security_firm"],
    )


def _snapshot_provider(context: dict):
    from core.wheel_runner import opaque_account_id
    from db.database import OptionsDatabase

    database = OptionsDatabase(context["db_path"])
    opaque = opaque_account_id(context["account_id"])
    env = context["env"]

    def provider() -> dict | None:
        return database.get_latest_snapshot(env=env, account_id=opaque)

    provider._database = database  # type: ignore[attr-defined]
    return provider


def _build_refresh_provider(context: dict):
    """Build a single-instance lazy WheelRunner refresher aligned with ``context``."""
    state: dict = {"app": None}

    def refresh() -> None:
        from api import get_service
        from app import create_application

        flask_app = state["app"]
        if flask_app is None:
            os.environ["MOOMOO_OPEND_HOST"] = str(context["host"])
            os.environ["MOOMOO_OPEND_PORT"] = str(context["port"])
            os.environ["MOOMOO_PORTFOLIO_ENV"] = str(context["env"])
            os.environ["MOOMOO_SECURITY_FIRM"] = str(context["security_firm"])
            if context.get("account_id"):
                os.environ["MOOMOO_ACCOUNT_ID"] = str(context["account_id"])
            flask_app = create_application()
            flask_app.config["connection_config"]["db_path"] = context["db_path"]
            state["app"] = flask_app
        with flask_app.app_context():
            runner = get_service("wheel_runner")
            runner.refresh()

    def close() -> None:
        flask_app = state.get("app")
        state["app"] = None
        if flask_app is None:
            return
        database = flask_app.config.get("database")
        close_db = getattr(database, "close", None)
        if callable(close_db):
            close_db()

    refresh._close = close  # type: ignore[attr-defined]
    return refresh


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _now_et() -> datetime:
    """US Eastern clock; the single seam a test may replace with a fixed time."""
    return market_now()


def _ledger(context: dict) -> ExecutionLedger:
    return ExecutionLedger(context["ledger_path"])


def _account_scope(context: dict) -> tuple[str, str] | None:
    account = context["account_id"]
    if not account:
        _fail("an account id is required: pass --account-id or set MOOMOO_ACCOUNT_ID")
        return None
    return context["env"], account


def _fail(message: str, code: int = 2) -> int:
    """Report a refusal on stderr as well as the log, then return ``code``."""
    logger.error("%s", message)
    print(f"refused: {message}", file=sys.stderr)
    return code


def _print(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _redact_account(payload: dict) -> dict:
    """Replace raw account ids in ``account_id`` and ``intent_key`` before printing."""
    from core.wheel_runner import opaque_account_id

    redacted = dict(payload)
    if "account_id" in redacted:
        redacted["account_id"] = opaque_account_id(str(redacted.get("account_id") or ""))
    if "intent_key" in redacted:
        redacted["intent_key"] = redact_intent_key(str(redacted.get("intent_key") or ""))
    return redacted


def _cmd_status(args: argparse.Namespace, context: dict) -> int:
    from core.wheel_runner import opaque_account_id

    scope = _account_scope(context)
    if scope is None:
        return 2
    env, account = scope
    ledger = _ledger(context)
    trading_day = _now_et().strftime("%Y-%m-%d")
    _print(
        {
            "env": env,
            "account": opaque_account_id(account),
            "ledger_path": context["ledger_path"],
            "control_state": ledger.get_control_state(env, account),
            "daily_stats": ledger.daily_stats(env, account, trading_day),
            "approvals": [_redact_account(row) for row in ledger.list_approvals(env, account)],
            "active_orders": [_redact_account(record.to_dict()) for record in ledger.list_active_orders(env, account)],
            "recent_orders": [
                _redact_account(record.to_dict())
                for record in ledger.list_recent_orders(env, account, limit=STATUS_RECENT_LIMIT)
            ],
        }
    )
    return 0


def _control_envs(args: argparse.Namespace, env: str) -> tuple[str, ...]:
    """Resolved env first; ``--all-envs`` adds the other control scope."""
    if not getattr(args, "all_envs", False):
        return (env,)
    other = ENV_REAL if env == ENV_SIMULATE else ENV_SIMULATE
    return (env, other)


def _print_control(env: str, account: str, states: dict) -> None:
    """Print the resolved scope plus every touched scope when broadened."""
    from core.wheel_runner import opaque_account_id

    payload = {"env": env, "account": opaque_account_id(account), "control_state": states[env]}
    if len(states) > 1:
        payload["control_states"] = states
    _print(payload)


def _cmd_kill(args: argparse.Namespace, context: dict) -> int:
    scope = _account_scope(context)
    if scope is None:
        return 2
    env, account = scope
    ledger = _ledger(context)
    # Trip only the resolved env/account by default. REAL and SIMULATE can use
    # different account ids, so --all-envs broadens within this account id and
    # still cannot claim another REAL account was halted.
    states = {target: ledger.trip_kill_switch(target, account, str(args.kill)) for target in _control_envs(args, env)}
    _print_control(env, account, states)
    return 0


def _cmd_unkill(args: argparse.Namespace, context: dict) -> int:
    scope = _account_scope(context)
    if scope is None:
        return 2
    env, account = scope
    ledger = _ledger(context)
    states = {target: ledger.clear_kill_switch(target, account) for target in _control_envs(args, env)}
    _print_control(env, account, states)
    return 0


def _cmd_resolve_order(args: argparse.Namespace, context: dict) -> int:
    intent_key = str(args.resolve_order).strip()
    target_state = str(args.resolve_state).strip().upper()
    ledger = _ledger(context)
    existing = ledger.get_order(intent_key)
    if existing is None:
        return _fail(f"order not found in ledger: {intent_key}")
    if existing.state != "UNKNOWN":
        return _fail(f"order {intent_key} is {existing.state}; only UNKNOWN orders may be resolved manually")
    updated = ledger.transition(
        intent_key,
        target_state,
        filled_qty=args.filled_qty,
        avg_fill_price=args.avg_fill_price,
        error="operator resolved after broker check",
    )
    _print({"order": _redact_account(updated.to_dict())})
    return 0


def _cmd_approve(args: argparse.Namespace, context: dict) -> int:
    scope = _account_scope(context)
    if scope is None:
        return 2
    env, account = scope
    approval = _ledger(context).approve_action(
        env,
        account,
        str(args.approve),
        revision=args.revision,
        max_contracts=args.max_contracts,
        note=args.note,
    )
    _print({"approval": _redact_account(approval)})
    return 0


def _cmd_revoke(args: argparse.Namespace, context: dict) -> int:
    scope = _account_scope(context)
    if scope is None:
        return 2
    env, account = scope
    revoked = _ledger(context).revoke_approval(env, account, str(args.revoke))
    _print({"action_id": str(args.revoke), "revoked": revoked})
    return 0


def _cmd_probe(args: argparse.Namespace, context: dict) -> int:
    result = run_simulate_probe(
        host=context["host"],
        port=context["port"],
        security_firm=context["security_firm"],
        account_id=context["account_id"],
        sample_option_code=args.sample_code,
        submit_test_order=bool(args.submit_test_order),
    )
    _print(result)
    return 0 if result.get("ok") else 1


def _cmd_cancel_all(args: argparse.Namespace, context: dict) -> int:
    try:
        broker = _broker(args, context)
    except ValueError as exc:
        return _fail(f"cancel-all refused: {exc}")
    if not broker.connect():
        return _fail(f"broker connect failed: {getattr(broker, 'last_error', None) or 'unknown error'}", 1)
    try:
        result = broker.cancel_all_orders()
    finally:
        broker.close()
    _print({"ok": result.ok, "status": result.status, "error": result.error})
    return 0 if result.ok else 1


def _install_stop_handlers(stop_event: threading.Event) -> dict:
    """Point SIGINT/SIGTERM at ``stop_event``; return the previous handlers."""

    def handler(signum, _frame):
        logger.info("Signal %s received; stopping after the current cycle.", signum)
        stop_event.set()

    previous: dict = {}
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):  # not the main thread: leave the default
            continue
    return previous


def _restore_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            continue


def _cmd_run(args: argparse.Namespace, context: dict) -> int:
    """Run one locked cycle for ``--once``, or hand ``--loop`` to the daemon."""
    if not args.once:
        return _run_session(args, context)
    lock = None
    if context.get("lock_path"):
        lock = InstanceLock(context["lock_path"], reclaim_stale=bool(getattr(args, "reclaim_stale_lock", False)))
        try:
            lock.acquire()
        except RuntimeError as exc:
            return _fail(str(exc), 1)
    try:
        return _run_session(args, context)
    finally:
        if lock is not None:
            lock.release()


def _run_exit_code(reports: list) -> int:
    """Non-zero when any cycle failed, was killed, or halted on the breaker."""
    return 1 if any(report.status in FAILURE_REPORT_STATUSES for report in reports) else 0


def _run_session(args: argparse.Namespace, context: dict) -> int:
    try:
        broker = _broker(args, context)
    except ValueError as exc:
        return _fail(f"execution refused: {exc}")
    if not broker.connect():
        return _fail(f"broker connect failed: {getattr(broker, 'last_error', None) or 'unknown error'}", 1)
    context = dict(context)
    if getattr(broker, "account_id", ""):
        context["account_id"] = str(broker.account_id)
    conn = None
    snapshot_provider = None
    refresh_provider = None
    try:
        conn = _connection(context)
        fetch_quote, fetch_positions = build_quote_and_position_fetchers(conn)
        snapshot_provider = _snapshot_provider(context)
        auto_refresh = args.auto_refresh if args.auto_refresh is not None else bool(args.loop)
        refresh_provider = _build_refresh_provider(context) if auto_refresh else None
        engine = ExecutionEngine(
            broker=broker,
            ledger=_ledger(context),
            limits=_limits(args),
            fetch_quote=fetch_quote,
            fetch_positions=fetch_positions,
        )
        daemon = ExecutionDaemon(
            engine=engine,
            snapshot_provider=snapshot_provider,
            refresh_provider=refresh_provider,
            lock_path=context["lock_path"],
            reclaim_stale_lock=bool(getattr(args, "reclaim_stale_lock", False)),
            heartbeat_path=context.get("heartbeat_path"),
            heartbeat_interval_sec=float(getattr(args, "heartbeat_sec", 0.0) or 0.0),
            webhook_url=args.webhook_url,
            interval_sec=args.interval_sec,
            now_et_fn=_now_et,
        )
        if args.once:
            report = None
            try:
                report = daemon.run_cycle()
            finally:
                daemon.mark_stopped(report)
            _print(_redact_account(report.to_dict()))
            return _run_exit_code([report])
        stop_event = threading.Event()
        previous = _install_stop_handlers(stop_event)
        try:
            reports = daemon.run_loop(max_cycles=args.max_cycles, stop_event=stop_event)
        finally:
            _restore_handlers(previous)
        _print([_redact_account(report.to_dict()) for report in reports])
        return _run_exit_code(reports)
    finally:
        close_refresher = getattr(refresh_provider, "_close", None)
        if callable(close_refresher):
            close_refresher()
        close_conn = getattr(conn, "close", None)
        if callable(close_conn):
            close_conn()
        database = getattr(snapshot_provider, "_database", None)
        close_db = getattr(database, "close", None)
        if callable(close_db):
            close_db()
        broker.close()


COMMANDS = {
    "status": _cmd_status,
    "kill": _cmd_kill,
    "unkill": _cmd_unkill,
    "approve": _cmd_approve,
    "revoke": _cmd_revoke,
    "resolve_order": _cmd_resolve_order,
    "probe_sim": _cmd_probe,
    "cancel_all": _cmd_cancel_all,
    "once": _cmd_run,
    "loop": _cmd_run,
}


def _selected_action(args: argparse.Namespace) -> str:
    for name in COMMANDS:
        if getattr(args, name, None):
            return name
    raise AssertionError("argparse guarantees one action flag")


def main(argv: list[str] | None = None) -> int:
    """Run one operator action; return the process exit code."""
    from dotenv import load_dotenv

    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    refusal = guard_arguments(args)
    if refusal:
        return _fail(refusal)
    context = _context(args)
    return COMMANDS[_selected_action(args)](args, context)


if __name__ == "__main__":
    raise SystemExit(main())
