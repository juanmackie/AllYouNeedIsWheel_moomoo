"""Automated wheel execution engine behind a hard, non-skippable risk gate.

The engine turns the published ``next_actions`` of one immutable run snapshot
into limit orders through ``ExecutionBrokerProtocol`` only. Every action is
re-validated against current broker evidence at submit time, every submission
is reserved in ``ExecutionLedger`` first (so a retry can never duplicate a
leg), and every failure counts against a persistent consecutive-error breaker
that halts the desk and cancels working orders.

Safety invariants:

* Nothing here imports ``moomoo``; order entry goes through the adapter
  protocol, whose forbidden SDK members are unreachable from this module.
* Risk limits (mode, contract/order/day caps, slippage, spread, cash and share
  coverage) are enforced in Python on every path. No flag disables them.
* The engine never guesses: an order whose broker state cannot be confirmed
  becomes ``UNKNOWN`` and trips the kill switch instead of being resubmitted.
* Only executable-price limit orders are used, never market orders.
* A legged roll opens the new short leg only after the closing leg filled.
* Covered-call openings reapply ``call_quote_blocker``, so a call whose strike
  no longer clears the stock basis stays blocked unless the repair gates still
  pass on fresh evidence.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from api.services.ticket_validation import call_quote_blocker, validate_exit_ticket
from core.run_model import (
    CANDIDATE_LANES,
    max_tradeable_age_sec,
    recompute_effective_snapshot,
    resolve_coverage_truth,
    resolve_session_context,
)
from core.scoring_factors import parse_broker_timestamp
from core.ticker_utils import earnings_underlying_ticker
from core.utils import market_now, normalize_expiration, safe_float
from execution.broker import (
    ComboLeg,
    ComboOrderRequest,
    ExecutionBrokerProtocol,
    OrderRequest,
    format_us_option_code,
)
from execution.ledger import ExecutionLedger, make_intent_key

EXECUTION_MODES = ("exits_only", "approved_queue", "full_auto")
EXIT_VERDICTS = ("CLOSE", "TAKE_PROFIT", "ROLL")
OPEN_VERDICTS = ("SELL_CALL", "SELL_REPAIR_CALL", "DEPLOY_CASH")

_UNSET: Any = object()
_STOCK = "STK"
_COUNTED = ("submitted", "blocked", "skipped")


def _count(outcomes: list, status: str) -> int:
    return sum(1 for outcome in outcomes if outcome.status == status)


# --- Risk limits ----------------------------------------------------------- #
def _limit_int(name: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _limit_number(name: str, value: object, minimum: float, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} must be {f'between {minimum} and {maximum}' if maximum else f'>= {minimum}'}")
    return float(value)


def _limit_tickers(name: str, value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (tuple, list)):
        raise ValueError(f"{name} must be a tuple of tickers or None")
    tickers = tuple(str(item or "").strip().upper() for item in value)
    if not all(tickers):
        raise ValueError(f"{name} contains an empty ticker")
    return tickers


@dataclass(frozen=True)
class RiskLimits:
    """Hard, code-enforced execution limits for one desk account."""

    mode: str = "exits_only"
    max_contracts_per_order: int = 5
    max_orders_per_day: int = 10
    max_daily_notional: float = 50_000.0
    max_slippage_pct: float = 0.05
    max_spread_pct: float = 0.25
    min_roll_net_credit: float = 0.0
    max_consecutive_errors: int = 3
    require_rth: bool = True
    allow_leveraged_etf_opens: bool = False
    leveraged_etf_tickers: tuple[str, ...] = ("SOXL", "SOXS", "MSTU", "TSLL", "CONL", "ETHU")
    allowed_open_tickers: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.mode not in EXECUTION_MODES:
            raise ValueError(f"mode must be one of {EXECUTION_MODES}")
        _limit_int("max_contracts_per_order", self.max_contracts_per_order, 1)
        _limit_int("max_orders_per_day", self.max_orders_per_day, 1)
        _limit_int("max_consecutive_errors", self.max_consecutive_errors, 1)
        if _limit_number("max_daily_notional", self.max_daily_notional, 0.0) <= 0:
            raise ValueError("max_daily_notional must be greater than 0")
        _limit_number("max_slippage_pct", self.max_slippage_pct, 0.0, 1.0)
        _limit_number("max_spread_pct", self.max_spread_pct, 0.0, 1.0)
        _limit_number("min_roll_net_credit", self.min_roll_net_credit, 0.0)
        for name in ("require_rth", "allow_leveraged_etf_opens"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")
        for name in ("leveraged_etf_tickers", "allowed_open_tickers"):
            object.__setattr__(self, name, _limit_tickers(name, getattr(self, name)))


# --- Results --------------------------------------------------------------- #
@dataclass
class ActionOutcome:
    """What the engine did with one published action (or one leg of it)."""

    action_id: str
    revision: str
    verdict: str
    ticker: str
    status: str
    reason: str
    order_id: str | None = None
    leg_role: str = "single"
    dry_run: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CycleReport:
    """Summary of one ``run_once`` pass."""

    status: str
    reason: str
    env: str = ""
    account_id: str = ""
    run_id: str = ""
    reconciled: int = 0
    submitted: int = 0
    blocked: int = 0
    skipped: int = 0
    errors: int = 0
    killed: bool = False
    outcomes: list[ActionOutcome] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _Result:
    """Internal per-leg decision before it is stamped into an ``ActionOutcome``."""

    status: str
    reason: str
    leg: dict | None = None
    order_id: str | None = None
    leg_role: str = "single"
    action_id: str = ""


# --- Pure helpers ---------------------------------------------------------- #
def _ticker(leg: dict | None) -> str:
    return earnings_underlying_ticker(str((leg or {}).get("ticker") or "")).upper()


def _right(leg: dict) -> str:
    text = str(leg.get("option_type") or "").strip().upper()
    return {"C": "CALL", "P": "PUT"}.get(text, text)


def _qty(leg: dict) -> int:
    return int(safe_float(leg.get("quantity"), 0.0) or 0)


def _leg_code(leg: dict) -> str:
    try:
        strike = safe_float(leg.get("strike"), 0.0)
        return format_us_option_code(_ticker(leg), _right(leg), str(leg.get("expiration") or ""), strike)
    except ValueError:
        return ""


def _ledger_state(status: object) -> str | None:
    text = str(status or "").strip().upper()
    return text if text in ("WORKING", "PARTIAL", "FILLED", "CANCELLED", "REJECTED") else None


def _blocker(check: dict) -> str:
    """Turn a ``validate_exit_ticket`` payload into a blocking reason ("" when live)."""
    reasons = [str(reason) for reason in (check.get("reasons") or [])]
    if reasons:
        return "copy revalidation blocked: " + "; ".join(reasons)
    if check.get("mode") != "live":
        return f"copy revalidation is {check.get('mode') or 'unavailable'}, not live"
    return ""


def _symbol(row: dict) -> str:
    return earnings_underlying_ticker(str(row.get("symbol") or row.get("ticker") or "")).upper()


def _free_contracts(positions: list[dict], ticker: str) -> int:
    """Free covered-call lots: unencumbered 100-share blocks for ``ticker``."""
    shares = sum(safe_float(row.get("position")) for row in positions if _stock(row) and _symbol(row) == ticker)
    covered = sum(
        abs(safe_float(row.get("position")))
        for row in positions
        if _symbol(row) == ticker
        and str(row.get("option_type") or "").upper() in ("CALL", "C")
        and safe_float(row.get("position")) < 0
    )
    return max(0, int(shares // 100) - int(covered))


def _stock(row: dict) -> bool:
    return str(row.get("security_type") or "").upper() == _STOCK


def _stock_basis(positions: list[dict], ticker: str) -> float | None:
    row = next((row for row in positions if _stock(row) and _symbol(row) == ticker), None)
    return None if row is None else safe_float(row.get("adjusted_basis", row.get("avg_cost")), None)


def _fingerprint(ticker: object, right: object, expiration: object, strike: object) -> str:
    try:
        return f"{str(ticker or '').upper()}|{str(right or '').upper()}|{normalize_expiration(expiration)}|{float(strike):.2f}"
    except (TypeError, ValueError):
        return ""


def find_run_contract(view: dict, ticker, option_type, expiration, strike) -> tuple[dict | None, str | None]:
    """Locate a contract in any copy-addressable lane.

    The public replacement for the route-layer lookup: same fingerprint and lane
    order, without a private cross-package import.
    """
    target = _fingerprint(ticker, option_type, expiration, strike)
    for lane in CANDIDATE_LANES if target else ():
        for candidate in view.get(lane) or []:
            if isinstance(candidate, dict):
                fields = (candidate.get("ticker"), candidate.get("option_type"))
                if _fingerprint(*fields, candidate.get("expiration"), candidate.get("strike")) == target:
                    return candidate, lane
    return None, None


def _run_id(snapshot: dict | None) -> str:
    run = (snapshot or {}).get("run") if isinstance(snapshot, dict) else None
    return str((run or {}).get("run_id") or "")


def _close_request(cycle: "_Cycle", leg: dict) -> dict:
    request = {"kind": "close", "run_id": cycle.run_id, "ticker": _ticker(leg), "option_type": _right(leg)}
    request.update(expiration=leg.get("expiration"), strike=leg.get("strike"), quantity=_qty(leg))
    return request


def _roll_request(cycle: "_Cycle", close_leg: dict, open_leg: dict) -> dict:
    request = _close_request(cycle, close_leg)
    request["kind"] = "roll"
    request["close_expiration"], request["close_strike"] = request.pop("expiration"), request.pop("strike")
    request.update(expiration=open_leg.get("expiration"), strike=open_leg.get("strike"))
    return request


@dataclass
class _Cycle:
    """Mutable per-run budget and broker-evidence cache (one cycle only)."""

    now_et: datetime
    now_utc: datetime
    run: dict
    trading_day: str
    working: set[str]
    orders_left: int
    notional_left: float
    quotes: dict = field(default_factory=dict)
    portfolio: Any = _UNSET
    cash_left: Any = _UNSET
    killed: bool = False

    @property
    def run_id(self) -> str:
        return str(self.run.get("run_id") or "")


# --- Engine ---------------------------------------------------------------- #
class ExecutionEngine:
    """Execute one pass of published actions under hard risk limits."""

    def __init__(self, *, broker, ledger, limits=None, fetch_quote=None, fetch_positions=None) -> None:
        self.broker: ExecutionBrokerProtocol = broker
        self.ledger: ExecutionLedger = ledger
        self.limits: RiskLimits = limits or RiskLimits()
        self.fetch_quote = fetch_quote
        self.fetch_positions = fetch_positions
        self._open_orders: list | None = None
        self._reconcile_errors = 0

    @property
    def env(self) -> str:
        value = str(getattr(self.broker, "env", "") or "").strip().upper()
        if value not in ("SIMULATE", "REAL"):
            raise ValueError(f"execution broker env must be SIMULATE or REAL, got {value!r}")
        return value

    @property
    def account_id(self) -> str:
        value = str(getattr(self.broker, "account_id", "") or "").strip()
        if not value:
            raise ValueError("execution broker has no resolved account_id")
        return value

    # -- reconciliation ------------------------------------------------ #
    def reconcile_orders(self) -> tuple[int, bool]:
        """Match active ledger rows against broker state; kill on ambiguity."""
        self._reconcile_errors = 0
        self._open_orders = None
        try:
            orders = list(self.broker.list_open_orders() or [])
        except Exception as exc:
            self._reconcile_errors += 1
            return 0, self._note_error(f"open order query failed: {exc}")
        self._open_orders = orders
        by_id = {str(order.order_id): order for order in orders if str(getattr(order, "order_id", "") or "")}
        reconciled = 0
        for record in self.ledger.list_active_orders(self.env, self.account_id, include_dry_run=False):
            if not record.broker_order_id:
                if record.state == "PENDING_SUBMIT":
                    continue
                return reconciled, self._ambiguous(record, f"{record.state} order never reported a broker order id")
            order = by_id.get(record.broker_order_id) or self._lookup(record.broker_order_id)
            state = _ledger_state(getattr(order, "status", "")) if order is not None else None
            if state is None:
                return reconciled, self._ambiguous(record, f"broker cannot confirm order {record.broker_order_id}")
            self.ledger.transition(
                record.intent_key,
                state,
                broker_order_id=str(order.order_id or ""),
                filled_qty=int(getattr(order, "filled_qty", 0) or 0),
                avg_fill_price=getattr(order, "avg_fill_price", None),
            )
            reconciled += 1
        return reconciled, False

    def _lookup(self, broker_order_id: str):
        try:
            return self.broker.get_order(broker_order_id)
        except Exception as exc:
            self._reconcile_errors += 1
            self._note_error(f"order lookup failed: {exc}")
            return None

    def _ambiguous(self, record, reason: str) -> bool:
        """Park an unresolvable order as UNKNOWN and trip the kill switch."""
        self.ledger.transition(record.intent_key, "UNKNOWN", error=reason)
        self.ledger.trip_kill_switch(self.env, self.account_id, "unreconciled order in ambiguous state")
        return True

    def _note_error(self, message: str) -> bool:
        """Count one failure; return True when the circuit breaker tripped."""
        control = self.ledger.record_error(
            self.env, self.account_id, str(message), max_consecutive_errors=self.limits.max_consecutive_errors
        )
        return bool(control.get("killed"))

    # -- cycle --------------------------------------------------------- #
    def run_once(
        self, snapshot: dict | None, *, now_et: datetime | None = None, now_utc: datetime | None = None
    ) -> CycleReport:
        """Reconcile, gate, and execute at most one pass of ``snapshot``."""
        now_et = now_et or market_now()
        now_utc = now_utc or now_et.astimezone(timezone.utc)
        run_id = _run_id(snapshot)
        reconciled = 0

        def report(status: str, reason: str, **fields) -> CycleReport:
            return self._report(
                status, reason, run_id=run_id, reconciled=reconciled, errors=self._reconcile_errors, **fields
            )

        control = self.ledger.get_control_state(self.env, self.account_id)
        if control.get("killed"):
            reason = str(control.get("kill_reason") or "manual stop")
            return report("killed", f"kill switch is tripped: {reason}", killed=True)
        reconciled, killed = self.reconcile_orders()
        if killed:
            reason = str(self.ledger.get_control_state(self.env, self.account_id).get("kill_reason") or "unknown")
            return report("killed", f"kill switch tripped in reconciliation: {reason}", killed=True)
        view = recompute_effective_snapshot(snapshot, now=now_utc, now_et=now_et)
        run = (view or {}).get("run") or {}
        if not run:
            return report("skipped", "no published run snapshot to execute")
        session, _ = resolve_session_context(run, now_et)
        coverage, coverage_reasons = resolve_coverage_truth(run, session)
        if coverage != "complete":
            return report("skipped", "; ".join(coverage_reasons) or f"run coverage is {coverage}")
        if self.limits.require_rth and session != "open":
            return report("skipped", "market session is not open")
        try:
            open_orders = self._open_orders if self._open_orders is not None else list(self.broker.list_open_orders())
        except Exception as exc:
            self._note_error(f"open order query failed: {exc}")
            return report("skipped", "open orders are unreadable; refusing to submit")
        cycle = self._new_cycle(run, open_orders or [], now_et, now_utc)
        run_id = cycle.run_id
        outcomes: list[ActionOutcome] = []
        for action in view.get("next_actions") or []:
            if not isinstance(action, dict):
                continue
            # Re-read the switch per action: a kill during this cycle must stop
            # every remaining submission, not only the next cycle.
            if self.ledger.get_control_state(self.env, self.account_id).get("killed"):
                self._cancel_ledger_orders()
                return report(
                    "halted",
                    "kill switch tripped mid-cycle; ledger working orders cancelled",
                    outcomes=outcomes,
                    killed=True,
                )
            try:
                outcomes.extend(self._dispatch(view, action, cycle))
            except Exception as exc:
                verdict = str(action.get("verdict") or "").strip().upper()
                cycle.killed = self._note_error(f"dispatch error: {exc}")
                outcomes.append(self._outcome(action, verdict, _Result("error", f"dispatch error: {exc}")))
            if cycle.killed:
                self._cancel_ledger_orders()
                return report(
                    "halted", "circuit breaker tripped; ledger working orders cancelled", outcomes=outcomes, killed=True
                )
        return report("completed", f"{len(outcomes)} action(s) evaluated", outcomes=outcomes)

    def _cancel_ledger_orders(self) -> None:
        """Cancel only working orders owned by this desk's ledger, never unrelated manual orders."""
        for record in self.ledger.list_active_orders(self.env, self.account_id, include_dry_run=False):
            if not record.broker_order_id or record.state not in ("WORKING", "PARTIAL"):
                continue
            try:
                self.broker.cancel_limit_order(record.broker_order_id)
            except Exception as exc:  # pragma: no cover - broker already failing
                self._note_error(f"cancel ledger order failed: {exc}")

    def _new_cycle(self, run: dict, open_orders: list, now_et: datetime, now_utc: datetime) -> _Cycle:
        active = self.ledger.list_active_orders(self.env, self.account_id, include_dry_run=False)
        working = {str(getattr(order, "contract_code", "") or "") for order in open_orders}
        working |= {record.contract_code for record in active}
        working.discard("")
        day = now_et.strftime("%Y-%m-%d")
        stats = self.ledger.daily_stats(self.env, self.account_id, day)
        orders_left = max(0, self.limits.max_orders_per_day - int(stats["order_count"]))
        notional_left = max(0.0, self.limits.max_daily_notional - float(stats["notional"]))
        return _Cycle(now_et, now_utc, run, day, working, orders_left, notional_left)

    def _report(self, status: str, reason: str, outcomes: list[ActionOutcome] | None = None, **fields) -> CycleReport:
        outcomes = list(outcomes or [])
        payload = dict(status=status, reason=reason, env=self.env, account_id=self.account_id, outcomes=outcomes)
        payload.update({name: _count(outcomes, name) for name in _COUNTED})
        payload.update(fields)
        payload["errors"] = int(payload.get("errors", 0)) + _count(outcomes, "error")
        return CycleReport(**payload)

    # -- action routing ------------------------------------------------ #
    def _outcome(self, action: dict, verdict: str, res: _Result) -> ActionOutcome:
        aid = res.action_id or str(action.get("action_id") or "")
        rev = str(action.get("revision") or "")
        ticker = _ticker(res.leg) or str(action.get("underlying") or "")
        dry = bool(getattr(self.broker, "dry_run", False))
        return ActionOutcome(aid, rev, verdict, ticker, res.status, res.reason, res.order_id, res.leg_role, dry)

    def _dispatch(self, view: dict, action: dict, cycle: _Cycle) -> list[ActionOutcome]:
        verdict = str(action.get("verdict") or "").strip().upper()
        ticket = action.get("ticket") if isinstance(action.get("ticket"), dict) else {}
        legs = [leg for leg in ticket.get("legs") or [] if isinstance(leg, dict)]
        if not legs:
            return [self._outcome(action, verdict, _Result("skipped", "action has no executable ticket"))]
        if verdict in OPEN_VERDICTS and self.limits.mode == "exits_only":
            results = [_Result("skipped", "exits_only mode does not open new positions", legs[0])]
        elif verdict in OPEN_VERDICTS:
            results = self._open(view, action, verdict, legs, cycle)
        elif verdict == "ROLL":
            results = [self._roll(view, action, legs, cycle)]
        elif verdict in EXIT_VERDICTS:
            results = [self._close(view, action, verdict, legs[0], cycle)]
        else:
            results = [_Result("skipped", f"{verdict or 'unknown'} verdict has no executable ticket", legs[0])]
        return [self._outcome(action, verdict, result) for result in results]

    def _revalidate(self, view: dict, requested: dict, cycle: _Cycle) -> dict:
        try:
            return validate_exit_ticket(
                view,
                requested,
                now_et=cycle.now_et,
                now_utc=cycle.now_utc,
                fetch_quote=self.fetch_quote,
                fetch_positions=self.fetch_positions,
                find_contract=find_run_contract,
            )
        except Exception as exc:
            return {"mode": "review_only", "reasons": [f"revalidation failed: {exc}"], "contract": None}

    # -- exits --------------------------------------------------------- #
    def _close(self, view: dict, action: dict, verdict: str, leg: dict, cycle: _Cycle) -> _Result:
        code, qty = _leg_code(leg), _qty(leg)
        if not code or qty <= 0:
            return _Result("skipped", "held leg has no tradeable contract code", leg)
        if code in cycle.working:
            return _Result("skipped", "contract already has a live order", leg)
        check = self._revalidate(view, _close_request(cycle, leg), cycle)
        reason = _blocker(check) or self._price_blocker(leg, check.get("contract") or {}, buying=True)
        if reason:
            return _Result("blocked", reason, leg)
        price = safe_float((check.get("contract") or {}).get("ask"), 0.0) or 0.0
        reason = self._gate(cycle, qty, price * 100 * qty)
        if reason:
            return _Result("blocked", reason, leg)
        return self._place(cycle, action, verdict, leg, "single", "BUY", code, qty, price, price * 100 * qty)

    # -- rolls --------------------------------------------------------- #
    def _roll(self, view: dict, action: dict, legs: list[dict], cycle: _Cycle) -> _Result:
        if len(legs) < 2 or not _leg_code(legs[0]) or not _leg_code(legs[1]):
            return _Result("skipped", "roll ticket needs a closing and an opening leg", legs[0])
        if self.broker.supports_combo_orders():
            return self._combo_roll(view, action, legs[0], legs[1], cycle)
        return self._legged_roll(view, action, legs[0], legs[1], cycle)

    def _combo_roll(self, view: dict, action: dict, close_leg: dict, open_leg: dict, cycle: _Cycle) -> _Result:
        qty, code = _qty(close_leg), _leg_code(close_leg)
        if qty <= 0:
            return _Result("skipped", "roll ticket has no contract quantity", close_leg)
        if code in cycle.working:
            return _Result("skipped", "contract already has a live order", close_leg)
        check = self._revalidate(view, _roll_request(cycle, close_leg, open_leg), cycle)
        net = safe_float(check.get("net_credit"), None)
        close_quote = check.get("close_contract") or {}
        open_quote = check.get("contract") or {}
        close_ask = safe_float(close_quote.get("ask"), 0.0) or 0.0
        open_strike = safe_float(open_leg.get("strike"), 0.0) or 0.0
        notional = max(abs(float(net or 0.0)), close_ask, open_strike) * 100 * qty
        reason = (
            _blocker(check)
            or self._credit_blocker(net, "roll net credit")
            or self._spread_blocker(open_quote)
            or self._price_blocker(close_leg, close_quote, buying=True)
            or self._price_blocker(open_leg, open_quote, buying=False)
            or self._gate(cycle, qty, notional)
            or (self._cover(view, open_leg, open_quote, qty, notional, cycle) if _right(open_leg) == "PUT" else "")
        )
        if reason:
            return _Result("blocked", reason, close_leg)
        combo = tuple(
            ComboLeg(_leg_code(leg), str(leg.get("side") or "").upper(), qty) for leg in (close_leg, open_leg)
        )
        return self._place(cycle, action, "ROLL", close_leg, "roll_combo", "BUY", code, qty, net, notional, combo=combo)

    def _roll_key(self, cycle: _Cycle, action: dict, leg_role: str) -> str:
        return make_intent_key(
            self.env,
            self.account_id,
            cycle.run_id,
            str(action.get("action_id") or ""),
            str(action.get("revision") or ""),
            leg_role,
        )

    def _legged_roll(self, view: dict, action: dict, close_leg: dict, open_leg: dict, cycle: _Cycle) -> _Result:
        qty = _qty(close_leg)
        if qty <= 0:
            return _Result("skipped", "roll ticket has no contract quantity", close_leg)
        record = self.ledger.get_order(self._roll_key(cycle, action, "roll_close"))
        if record is None:
            return self._roll_close(view, action, close_leg, open_leg, qty, cycle)
        if record.state in ("CANCELLED", "REJECTED"):
            return _Result(
                "blocked", "roll close leg did not fill; open leg suppressed", close_leg, leg_role="roll_close"
            )
        if record.state != "FILLED":
            reason = "waiting for the roll close leg to fill before opening the new short leg"
            return _Result("waiting", reason, close_leg, leg_role="roll_close")
        if int(record.filled_qty or 0) < qty:
            filled = int(record.filled_qty or 0)
            return _Result(
                "blocked", f"roll close filled {filled} of {qty}; open leg suppressed", close_leg, leg_role="roll_close"
            )
        return self._roll_open(view, action, open_leg, record, qty, cycle)

    def _roll_close(
        self, view: dict, action: dict, close_leg: dict, open_leg: dict, qty: int, cycle: _Cycle
    ) -> _Result:
        code = _leg_code(close_leg)
        if code in cycle.working:
            return _Result("skipped", "contract already has a live order", close_leg, leg_role="roll_close")
        check = self._revalidate(view, _roll_request(cycle, close_leg, open_leg), cycle)
        net = safe_float(check.get("net_credit"), None)
        price = safe_float((check.get("close_contract") or {}).get("ask"), 0.0) or 0.0
        reason = (
            _blocker(check)
            or self._credit_blocker(net, "projected roll net credit")
            or self._price_blocker(close_leg, check.get("close_contract") or {}, buying=True)
            or self._gate(cycle, qty, price * 100 * qty)
        )
        if reason:
            return _Result("blocked", reason, close_leg, leg_role="roll_close")
        return self._place(cycle, action, "ROLL", close_leg, "roll_close", "BUY", code, qty, price, price * 100 * qty)

    def _roll_open(self, view: dict, action: dict, open_leg: dict, close_record, qty: int, cycle: _Cycle) -> _Result:
        code = _leg_code(open_leg)
        if not code:
            return _Result("blocked", "roll target has no tradeable contract code", open_leg, leg_role="roll_open")
        if self.ledger.get_order(self._roll_key(cycle, action, "roll_open")) is not None:
            return _Result("skipped", "open leg already reserved for this revision", open_leg, leg_role="roll_open")
        if code in cycle.working:
            return _Result("skipped", "contract already has a live order", open_leg, leg_role="roll_open")
        quote, reason = self._live_quote(cycle, open_leg)
        if quote is None:
            return _Result("blocked", reason, open_leg, leg_role="roll_open")
        closed_at = safe_float(close_record.avg_fill_price, None)
        closed_at = closed_at if closed_at is not None else safe_float(close_record.limit_price, 0.0) or 0.0
        bid = safe_float(quote.get("bid"), 0.0) or 0.0
        notional = (safe_float(open_leg.get("strike"), 0.0) or 0.0) * 100 * qty
        reason = (
            self._spread_blocker(quote)
            or self._price_blocker(open_leg, quote, buying=False)
            or self._credit_blocker(bid - closed_at, "roll credit after the close fill")
            or self._gate(cycle, qty, notional)
            or self._cover(view, open_leg, quote, qty, notional, cycle)
        )
        if reason:
            return _Result("blocked", reason, open_leg, leg_role="roll_open")
        return self._place(cycle, action, "ROLL", open_leg, "roll_open", "SELL", code, qty, bid, notional)

    # -- opens --------------------------------------------------------- #
    def _open(self, view: dict, action: dict, verdict: str, legs: list[dict], cycle: _Cycle) -> list[_Result]:
        approval = None
        if self.limits.mode == "approved_queue":
            approval = self.ledger.is_approved(
                self.env,
                self.account_id,
                str(action.get("action_id") or ""),
                revision=str(action.get("revision") or ""),
            )
            if approval is None:
                return [_Result("blocked", "open is not approved for this action revision", legs[0])]
        cap = approval.get("max_contracts") if approval else None
        multiple = len(legs) > 1
        results = []
        for leg in legs:
            action_id = f"{action.get('action_id')}:{_leg_code(leg)}" if multiple else ""
            results.append(self._open_leg(view, action, verdict, leg, cycle, cap, action_id))
            if cycle.killed:
                break
        return results

    def _open_leg(
        self, view: dict, action: dict, verdict: str, leg: dict, cycle: _Cycle, cap: int | None, action_id: str
    ) -> _Result:
        code = _leg_code(leg)
        qty = min(_qty(leg), int(cap)) if cap else _qty(leg)
        ticker = _ticker(leg)

        def blocked(reason: str) -> _Result:
            return _Result("blocked", reason, leg, action_id=action_id)

        if not code or qty <= 0:
            return _Result("skipped", "leg has no tradeable contract quantity", leg, action_id=action_id)
        limits = self.limits
        if ticker in limits.leveraged_etf_tickers and not limits.allow_leveraged_etf_opens:
            return blocked(f"{ticker} is a leveraged ETF and leveraged-ETF opens are disabled")
        if limits.allowed_open_tickers is not None and ticker not in limits.allowed_open_tickers:
            return blocked(f"{ticker} is not in the allowed open ticker list")
        if code in cycle.working:
            return _Result("skipped", "contract already has a live order", leg, action_id=action_id)
        quote, reason = self._live_quote(cycle, leg)
        if quote is None:
            return blocked(reason)
        notional = (safe_float(leg.get("strike"), 0.0) or 0.0) * 100 * qty
        reason = (
            self._spread_blocker(quote)
            or self._price_blocker(leg, quote, buying=False)
            or self._gate(cycle, qty, notional)
            or self._cover(view, leg, quote, qty, notional, cycle)
        )
        if reason:
            return blocked(reason)
        result = self._place(
            cycle, action, verdict, leg, "single", "SELL", code, qty, quote.get("bid"), notional, action_id=action_id
        )
        return _Result(result.status, result.reason, leg, result.order_id, "single", action_id)

    # -- gates --------------------------------------------------------- #
    def _gate(self, cycle: _Cycle, qty: int, notional: float) -> str:
        if qty > self.limits.max_contracts_per_order:
            return f"qty {qty} exceeds max_contracts_per_order {self.limits.max_contracts_per_order}"
        if cycle.orders_left <= 0:
            return f"daily order limit {self.limits.max_orders_per_day} reached"
        if notional > cycle.notional_left:
            return f"notional {notional:.2f} exceeds the remaining daily budget {cycle.notional_left:.2f}"
        return ""

    def _credit_blocker(self, credit: float | None, label: str) -> str:
        minimum = self.limits.min_roll_net_credit
        if credit is None or credit <= 0 or credit < minimum:
            shown = "unknown" if credit is None else f"{credit:.2f}"
            return f"{label} {shown} does not clear the {minimum:.2f} minimum"
        return ""

    def _spread_blocker(self, quote: dict) -> str:
        bid, ask = safe_float(quote.get("bid"), None), safe_float(quote.get("ask"), None)
        if bid is None or ask is None or bid <= 0 or ask < bid:
            return "executable broker bid/ask is unavailable"
        mid = (bid + ask) / 2
        if mid > 0 and (ask - bid) / mid > self.limits.max_spread_pct:
            return f"live spread {(ask - bid) / mid:.1%} exceeds the {self.limits.max_spread_pct:.0%} cap"
        return ""

    def _price_blocker(self, leg: dict, quote: dict, *, buying: bool) -> str:
        target = safe_float(leg.get("limit_target"), None)
        slip = self.limits.max_slippage_pct
        side = "ask" if buying else "bid"
        price = safe_float(quote.get(side), None)
        if price is None or price <= 0 or target is None or target <= 0:
            return f"live executable {side} is unavailable"
        if buying and price > target * (1 + slip):
            return f"live ask {price:.2f} exceeds the {slip:.0%} slippage cap over {target:.2f}"
        if not buying and price < target * (1 - slip):
            return f"live bid {price:.2f} is below the {slip:.0%} slippage floor under {target:.2f}"
        return ""

    def _cover(self, view: dict, leg: dict, quote: dict, qty: int, notional: float, cycle: _Cycle) -> str:
        if _right(leg) == "PUT":
            cash = self._cash(cycle)
            if cash is None:
                return "available cash for a cash-secured put is unavailable"
            return f"cash-secured put needs {notional:.2f} but only {cash:.2f} is available" if notional > cash else ""
        positions = self._positions(cycle)
        if positions is None:
            return "current broker positions are unavailable"
        ticker = _ticker(leg)
        free = _free_contracts(positions, ticker)
        if free < qty:
            return f"{ticker} has {free} free share lot(s); {qty} contract(s) requested"
        candidate, _ = find_run_contract(view, ticker, _right(leg), leg.get("expiration"), leg.get("strike"))
        if candidate is None:
            return "contract is not in the current run shortlist"
        return call_quote_blocker(candidate, quote, _stock_basis(positions, ticker), view.get("preset") or {}) or ""

    # -- broker evidence ----------------------------------------------- #
    def _portfolio(self, cycle: _Cycle) -> dict | None:
        if cycle.portfolio is _UNSET:
            try:
                context = self.fetch_positions() if self.fetch_positions else None
            except Exception:
                context = None
            cycle.portfolio = context if isinstance(context, dict) else None
        return cycle.portfolio

    def _positions(self, cycle: _Cycle) -> list[dict] | None:
        context = self._portfolio(cycle)
        if context is None:
            return None
        positions = context.get("positions")
        if isinstance(positions, dict):
            positions = list(positions.values())
        return [row for row in positions or [] if isinstance(row, dict)]

    def _cash(self, cycle: _Cycle) -> float | None:
        if cycle.cash_left is _UNSET:
            value = safe_float((self._portfolio(cycle) or {}).get("cash_available_for_csp"), None)
            cycle.cash_left = None if value is None or value < 0 else float(value)
        return cycle.cash_left

    def _live_quote(self, cycle: _Cycle, leg: dict) -> tuple[dict | None, str]:
        key = (_ticker(leg), _right(leg), normalize_expiration(leg.get("expiration")), safe_float(leg.get("strike")))
        if key not in cycle.quotes:
            cycle.quotes[key] = self._read_quote(cycle, key)
        return cycle.quotes[key]

    def _read_quote(self, cycle: _Cycle, key: tuple) -> tuple[dict | None, str]:
        ticker, right, expiration, strike = key
        if self.fetch_quote is None:
            return None, "current broker quotes are unavailable"
        try:
            evidence = self.fetch_quote(ticker=ticker, expiration=expiration, right=right[:1], strike=strike)
        except Exception as exc:
            return None, f"broker quote failed: {exc}"
        option = evidence.get("option") if isinstance(evidence, dict) else None
        if not isinstance(option, dict) or evidence.get("source") != "broker":
            return None, "fresh direct broker quote is unavailable"
        stamp = parse_broker_timestamp(option.get("update_time") or option.get("quote_update_time"))
        if stamp is None:
            return None, "broker quote timestamp is unavailable"
        age = (cycle.now_utc - stamp.astimezone(timezone.utc)).total_seconds()
        if age < 0 or age > max_tradeable_age_sec(cycle.run):
            return None, "broker quote is stale for an automated submit"
        return dict(option), ""

    # -- reservation and submission ------------------------------------ #
    def _place(
        self,
        cycle,
        action,
        verdict,
        leg,
        leg_role,
        side,
        code,
        qty,
        limit_price,
        notional,
        *,
        combo: tuple | None = None,
        action_id: str = "",
    ) -> _Result:
        """Reserve one leg exactly once, submit it, and report the broker result."""
        intent, created = self.ledger.reserve_intent(
            env=self.env,
            account_id=self.account_id,
            run_id=cycle.run_id,
            action_id=action_id or str(action.get("action_id") or ""),
            revision=str(action.get("revision") or ""),
            leg_role=leg_role,
            verdict=verdict,
            ticker=_ticker(leg),
            contract_code=code,
            side=side,
            qty=qty,
            limit_price=round(max(float(safe_float(limit_price, 0.0) or 0.0), 0.01), 2),
            notional=notional,
            trading_day=cycle.trading_day,
            dry_run=bool(getattr(self.broker, "dry_run", False)),
        )
        if not created:
            return _Result(
                "skipped", "intent already reserved for this revision", leg, leg_role=leg_role, action_id=action_id
            )
        status, reason, order_id = self._submit(cycle, intent, self._submitter(intent, side, action, combo))
        if status == "submitted" and side == "SELL" and _right(leg) == "PUT" and isinstance(cycle.cash_left, float):
            cycle.cash_left -= notional
        return _Result(status, reason, leg, order_id, leg_role, action_id)

    def _submitter(self, intent, side: str, action: dict, combo: tuple | None):
        remark = f"{intent.action_id} {intent.revision}"[:64]

        def submit():
            if combo is None:
                return self.broker.place_limit_order(
                    OrderRequest(intent.contract_code, side, intent.qty, intent.limit_price, remark)
                )
            return self.broker.place_combo_limit_order(ComboOrderRequest(combo, intent.limit_price, intent.qty, remark))

        return submit

    def _submit(self, cycle: _Cycle, intent, submit) -> tuple[str, str, str | None]:
        """Drive one reserved leg through SUBMITTING to its broker result."""
        self.ledger.transition(intent.intent_key, "SUBMITTING")
        try:
            result = submit()
        except Exception as exc:
            self.ledger.transition(intent.intent_key, "UNKNOWN", error=str(exc) or "broker submit raised")
            return self._fail(cycle, f"broker submit error: {exc}")
        if not bool(getattr(result, "ok", False)):
            message = str(getattr(result, "error", "") or "broker rejected the order")
            self.ledger.transition(intent.intent_key, "REJECTED", error=message)
            return self._fail(cycle, message)
        order_id = getattr(result, "order_id", None)
        resolved = _ledger_state(getattr(result, "status", ""))
        if not order_id or resolved is None:
            reason = "broker returned an ambiguous submit result without order id or known status"
            cycle.killed = self._ambiguous(intent, reason)
            return "error", f"{reason} (kill switch tripped)", order_id
        self.ledger.transition(intent.intent_key, resolved, broker_order_id=order_id, error="")
        self.ledger.reset_errors(self.env, self.account_id)
        cycle.orders_left -= 1
        cycle.notional_left -= float(intent.notional)
        cycle.working.add(intent.contract_code)
        return "submitted", "", order_id

    def _fail(self, cycle: _Cycle, message: str) -> tuple[str, str, None]:
        cycle.killed = self._note_error(message)
        return "error", f"{message}{' (circuit breaker tripped)' if cycle.killed else ''}", None
