"""Bounded execution daemon: US-session cycles plus a stdlib webhook notifier.

The daemon owns scheduling only. Order entry, risk limits, and reconciliation
stay in ``ExecutionEngine``; this module reaches the broker through that engine
and the ``ExecutionBrokerProtocol`` it holds, so no order-entry member of the
Moomoo SDK is named here. Importing this module opens no database, socket, or
thread.

A cycle is bounded in three ways:

* an operator kill switch in ``ExecutionLedger`` returns at once, before any
  broker call or refresh;
* ``require_rth`` returns at once outside 09:30-16:00 ET on weekdays, so an
  overnight or weekend loop never hammers OpenD;
* one cycle runs one engine pass, and ``run_loop`` stops as soon as a report is
  killed, so a tripped desk never spins.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from logging import getLogger
from pathlib import Path
from typing import Any

from core.run_model import SESSION_OPEN, resolve_session_context
from core.utils import market_now
from execution.engine import CycleReport, ExecutionEngine

logger = getLogger(__name__)

DEFAULT_INTERVAL_SEC = 300.0
MIN_CLI_INTERVAL_SEC = 30.0
DEFAULT_WEBHOOK_TIMEOUT_SEC = 5.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SESSION_OPEN_ET_MIN = 9 * 60 + 30
SESSION_CLOSE_ET_MIN = 16 * 60


# --------------------------------------------------------------------------- #
# Single-instance lock
# --------------------------------------------------------------------------- #
def _read_lock_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        pid = int(raw.splitlines()[0].strip())
    except ValueError:
        return None
    return pid if pid > 0 else None


def _pid_is_alive(pid: int) -> bool:
    """Return True when ``pid`` appears to belong to a live OS process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            # Access denied (error 5) means a live process we cannot inspect; missing PID is 87.
            return ctypes.GetLastError() == 5
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class InstanceLock:
    """Cross-platform single-instance lock file for one execution daemon.

    The lock is created with an atomic exclusive create, so two processes can
    never both believe they own the desk. A crash leaves the file behind: the
    message names the path so an operator can check the recorded PID and delete
    it deliberately, or pass ``reclaim_stale=True`` for container restarts.
    """

    def __init__(self, lock_path: str | Path, *, reclaim_stale: bool = False) -> None:
        self.path = Path(lock_path)
        self.reclaim_stale = bool(reclaim_stale)
        self.pid: int | None = None

    def _open_exclusive(self) -> int:
        return os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)

    def acquire(self) -> InstanceLock:
        """Create the lock file, or raise ``RuntimeError`` when it exists."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = self._open_exclusive()
        except FileExistsError:
            stale_pid = _read_lock_pid(self.path)
            if self.reclaim_stale and stale_pid is not None and not _pid_is_alive(stale_pid):
                logger.warning("Reclaiming stale execution daemon lock %s (dead pid=%s)", self.path, stale_pid)
                self.path.unlink(missing_ok=True)
                try:
                    handle = self._open_exclusive()
                except FileExistsError:
                    raise RuntimeError(
                        f"execution daemon lock {self.path} already exists: another instance is running, "
                        "or delete the stale lock file after confirming no instance is alive"
                    ) from None
            else:
                raise RuntimeError(
                    f"execution daemon lock {self.path} already exists: another instance is running, "
                    "or delete the stale lock file after confirming no instance is alive"
                ) from None
        try:
            os.write(handle, f"{os.getpid()}\n".encode("utf-8"))
        except OSError:
            os.close(handle)
            self.path.unlink(missing_ok=True)
            raise
        os.close(handle)
        self.pid = os.getpid()
        return self

    def release(self) -> None:
        """Remove the lock file when this instance owns it."""
        if self.pid is None:
            return
        self.pid = None
        self.path.unlink(missing_ok=True)

    def __enter__(self) -> InstanceLock:
        return self.acquire()

    def __exit__(self, *exc_info: object) -> bool:
        self.release()
        return False


# --------------------------------------------------------------------------- #
# Webhook notification (stdlib only)
# --------------------------------------------------------------------------- #
def webhook_target_allowed(url: str) -> bool:
    """True only for ``https`` or a loopback ``http`` endpoint.

    A webhook carries account and order context, so a plain-text remote target
    is refused rather than leaked.
    """
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and host in LOOPBACK_HOSTS


def _target(url: str) -> str:
    """Scheme and host only: never log a token embedded in the path."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return "invalid-url"
    return f"{parsed.scheme}://{parsed.hostname or ''}"


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getter = getattr(response, "getcode", None)
        status = getter() if callable(getter) else 0
    try:
        return int(status or 0)
    except (TypeError, ValueError):
        return 0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 3xx redirects so a webhook cannot downgrade or pivot to an internal host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({msg})", headers, fp)


def _default_open(request: urllib.request.Request, *, timeout: float):
    return urllib.request.build_opener(_NoRedirectHandler()).open(request, timeout=timeout)


def notify_webhook(
    url: str,
    payload: dict,
    *,
    timeout: float = DEFAULT_WEBHOOK_TIMEOUT_SEC,
    opener: Any = None,
) -> bool:
    """POST ``payload`` as JSON; return True on 2xx. Never raises.

    A refused target, redirect, DNS failure, timeout, or error status all return
    False, because a notification failure must never stop the desk.
    """
    if not webhook_target_allowed(url):
        logger.warning("Refusing webhook target %s: only https or loopback http is allowed", _target(url))
        return False
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")
    request = urllib.request.Request(
        str(url).strip(),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    open_fn = opener or _default_open
    response = None
    try:
        response = open_fn(request, timeout=timeout)
        status = _response_status(response)
    except Exception as exc:
        logger.warning("Webhook delivery to %s failed: %s", _target(url), exc)
        return False
    finally:
        closer = getattr(response, "close", None)
        if callable(closer):
            closer()
    return 200 <= status < 300


def format_cycle_notification(report: CycleReport, *, opaque_account: str) -> dict:
    """Compact operator payload; the raw broker account id never enters it."""
    summary = {
        "status": report.status,
        "reason": report.reason,
        "env": report.env,
        "account_id": str(opaque_account or ""),
        "run_id": report.run_id,
        "reconciled": report.reconciled,
        "submitted": report.submitted,
        "blocked": report.blocked,
        "skipped": report.skipped,
        "errors": report.errors,
        "killed": bool(report.killed),
        "outcomes": [
            {
                "action_id": outcome.action_id,
                "verdict": outcome.verdict,
                "ticker": outcome.ticker,
                "status": outcome.status,
                "reason": outcome.reason,
            }
            for outcome in report.outcomes
        ],
    }
    text = (
        f"wheel {report.status}: submitted {report.submitted}, blocked {report.blocked}, "
        f"errors {report.errors}, skipped {report.skipped}"
    )
    if report.killed:
        text += " [KILL SWITCH]"
    if report.reason:
        text += f" — {report.reason}"
    text += f" ({report.env} account {summary['account_id'] or 'unknown'})"
    return {"text": text, "report": summary}


# --------------------------------------------------------------------------- #
# Session and interval helpers
# --------------------------------------------------------------------------- #
def in_regular_session(now_et: datetime) -> bool:
    """Clock-only US regular session (09:30-16:00 ET, Mon-Fri).

    Parity with ``core.utils.is_market_open`` but pure, so a cycle can be tested
    with a fixed clock. Exchange holidays are not modelled here; the engine's
    quote-evidence freshness check covers a scheduled-open holiday.
    """
    if now_et.weekday() >= 5:
        return False
    minutes = now_et.hour * 60 + now_et.minute + now_et.second / 60.0
    return SESSION_OPEN_ET_MIN <= minutes <= SESSION_CLOSE_ET_MIN


def _interval(value: object) -> float:
    try:
        interval = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        interval = 0.0
    if not math.isfinite(interval) or interval <= 0:
        logger.warning("Invalid execution interval %r; using %ss", value, DEFAULT_INTERVAL_SEC)
        return DEFAULT_INTERVAL_SEC
    return interval


def _run_dict(snapshot: object) -> dict:
    if not isinstance(snapshot, dict):
        return {}
    run = snapshot.get("run")
    return run if isinstance(run, dict) else {}


def needs_refresh(snapshot: object, now_et: datetime) -> bool:
    """True when the published run is missing or has no fresh broker evidence."""
    run = _run_dict(snapshot)
    if not run:
        return True
    session, _ = resolve_session_context(run, now_et)
    return session != SESSION_OPEN


# --------------------------------------------------------------------------- #
# Daemon
# --------------------------------------------------------------------------- #
class ExecutionDaemon:
    """Schedule bounded engine cycles inside the US regular session."""

    def __init__(
        self,
        *,
        engine: ExecutionEngine,
        snapshot_provider,
        refresh_provider=None,
        lock_path: str | Path | None = None,
        reclaim_stale_lock: bool = False,
        heartbeat_path: str | Path | None = None,
        heartbeat_interval_sec: float = 0.0,
        webhook_url: str = "",
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        now_et_fn=market_now,
        sleep_fn=None,
        notify_fn=None,
        clock_fn=time.monotonic,
    ) -> None:
        self.engine = engine
        self.snapshot_provider = snapshot_provider
        self.refresh_provider = refresh_provider
        self.lock_path = lock_path
        self.reclaim_stale_lock = bool(reclaim_stale_lock)
        self.heartbeat_path = Path(heartbeat_path) if heartbeat_path is not None else None
        self.heartbeat_interval_sec = max(0.0, float(heartbeat_interval_sec or 0.0))
        self.webhook_url = str(webhook_url or "").strip()
        self.interval_sec = _interval(interval_sec)
        self.now_et_fn = now_et_fn or market_now
        self._sleep_fn = sleep_fn
        self._notify_fn = notify_fn
        self._clock_fn = clock_fn or time.monotonic
        self._last_heartbeat_notify: float | None = None
        self._started_at_utc = datetime.now(timezone.utc).isoformat()
        if self.webhook_url and not webhook_target_allowed(self.webhook_url):
            logger.warning(
                "Execution webhook %s is not https or loopback http; notifications will be skipped",
                _target(self.webhook_url),
            )

    # -- one cycle ------------------------------------------------------ #
    def run_cycle(self) -> CycleReport:
        """Run one bounded cycle: kill switch, session gate, refresh, execute."""
        now_et = self.now_et_fn()
        now_utc = now_et.astimezone(timezone.utc)
        control = self.engine.ledger.get_control_state(self.engine.env, self.engine.account_id)
        if control.get("killed"):
            reason = str(control.get("kill_reason") or "manual stop")
            report = self._report("killed", f"kill switch is tripped: {reason}", killed=True)
            self._write_heartbeat(report, running=True)
            return report
        if self.engine.limits.require_rth and not in_regular_session(now_et):
            report = self._report("skipped", "outside US regular trading hours")
            self._notify(report)
            self._write_heartbeat(report, running=True)
            return report
        try:
            snapshot = self._snapshot(now_et)
        except Exception as exc:
            report = self._report("error", f"snapshot refresh failed: {exc}", errors=1)
            self._notify(report)
            self._write_heartbeat(report, running=True)
            return report
        try:
            report = self.engine.run_once(snapshot, now_et=now_et, now_utc=now_utc)
        except Exception as exc:
            control = self.engine.ledger.record_error(
                self.engine.env,
                self.engine.account_id,
                f"cycle error: {exc}",
                max_consecutive_errors=self.engine.limits.max_consecutive_errors,
            )
            report = self._report(
                "killed" if control.get("killed") else "error",
                f"execution cycle error: {exc}",
                killed=bool(control.get("killed")),
                errors=1,
            )
        self._notify(report)
        self._write_heartbeat(report, running=True)
        return report

    def mark_stopped(self, report: CycleReport | None = None) -> None:
        """Record that this process is no longer running (one-shot finalization)."""
        self._write_heartbeat(report, running=False)

    def _snapshot(self, now_et: datetime) -> dict | None:
        snapshot = self.snapshot_provider()
        if self.refresh_provider is None or not needs_refresh(snapshot, now_et):
            return snapshot
        logger.info("Published run snapshot is missing or stale; refreshing before execution")
        self.refresh_provider()
        return self.snapshot_provider()

    def _report(self, status: str, reason: str, *, killed: bool = False, errors: int = 0) -> CycleReport:
        return CycleReport(
            status=status,
            reason=reason,
            env=self.engine.env,
            account_id=self.engine.account_id,
            errors=errors,
            killed=killed,
        )

    def _notify(self, report: CycleReport) -> bool:
        """Notify on submissions, errors, kill switch, or periodic heartbeat."""
        if not self.webhook_url:
            return False
        urgent = bool(report.submitted or report.errors or report.killed)
        periodic = False
        if not urgent and self.heartbeat_interval_sec > 0:
            now_mono = self._clock_fn()
            if (
                self._last_heartbeat_notify is None
                or (now_mono - self._last_heartbeat_notify) >= self.heartbeat_interval_sec
            ):
                periodic = True
        if not (urgent or periodic):
            return False
        from core.wheel_runner import opaque_account_id

        payload = format_cycle_notification(report, opaque_account=opaque_account_id(self.engine.account_id))
        sender = self._notify_fn or notify_webhook
        try:
            delivered = bool(sender(self.webhook_url, payload))
            if delivered:
                self._last_heartbeat_notify = self._clock_fn()
            return delivered
        except Exception as exc:  # pragma: no cover - defensive: a notifier cannot stop the desk
            logger.warning("Execution notification failed: %s", exc)
            return False

    def _write_heartbeat(self, report: CycleReport | None, *, running: bool, cycle_count: int | None = None) -> None:
        if self.heartbeat_path is None:
            return
        from core.wheel_runner import opaque_account_id

        payload = {
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "started_at_utc": self._started_at_utc,
            "pid": os.getpid(),
            "env": self.engine.env,
            "account": opaque_account_id(self.engine.account_id),
            "interval_sec": self.interval_sec,
            "running": bool(running),
            "cycle_count": cycle_count,
            "status": report.status if report is not None else "starting",
            "reason": report.reason if report is not None else "",
            "killed": bool(report.killed) if report is not None else False,
            "submitted": report.submitted if report is not None else 0,
            "blocked": report.blocked if report is not None else 0,
            "skipped": report.skipped if report is not None else 0,
            "errors": report.errors if report is not None else 0,
            "reconciled": report.reconciled if report is not None else 0,
            "run_id": report.run_id if report is not None else "",
        }
        tmp_path = self.heartbeat_path.with_name(f".{self.heartbeat_path.name}.{os.getpid()}.tmp")
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp_path, self.heartbeat_path)
        except OSError as exc:
            logger.warning("Failed to write execution heartbeat %s: %s", self.heartbeat_path, exc)
            tmp_path.unlink(missing_ok=True)

    # -- loop ----------------------------------------------------------- #
    def run_loop(
        self, *, max_cycles: int | None = None, stop_event: threading.Event | None = None
    ) -> list[CycleReport]:
        """Cycle until killed, ``max_cycles``, or ``stop_event``; own the lock."""
        limit = None if max_cycles is None else max(1, int(max_cycles))
        lock = (
            InstanceLock(self.lock_path, reclaim_stale=self.reclaim_stale_lock) if self.lock_path is not None else None
        )
        reports: list[CycleReport] = []
        if lock is not None:
            lock.acquire()
        self._write_heartbeat(None, running=True, cycle_count=0)
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                report = self.run_cycle()
                reports.append(report)
                self._write_heartbeat(report, running=True, cycle_count=len(reports))
                logger.info("Execution cycle %s: %s — %s", len(reports), report.status, report.reason)
                if report.killed:
                    logger.warning("Execution cycle killed; stopping the loop: %s", report.reason)
                    break
                if limit is not None and len(reports) >= limit:
                    break
                self._sleep(stop_event)
        finally:
            self._write_heartbeat(reports[-1] if reports else None, running=False, cycle_count=len(reports))
            if lock is not None:
                lock.release()
        return reports

    def _sleep(self, stop_event: threading.Event | None) -> None:
        if self._sleep_fn is not None:
            self._sleep_fn(self.interval_sec)
        elif stop_event is not None:
            stop_event.wait(self.interval_sec)
        else:
            time.sleep(self.interval_sec)
