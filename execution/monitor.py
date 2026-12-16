"""Read-only HTTP monitoring server for the isolated wheel execution daemon.

Exposes ``/health``, ``/api/status``, and a self-contained HTML monitor page
backed by ``ExecutionLedger`` (read-only queries), the daemon's atomic
heartbeat file, a lightweight OpenD TCP probe, and the tail of ``logs/moomoo``.

Never imports ``execution.broker`` or any Moomoo SDK order-entry member.
Non-loopback binds and ``WHEEL_TRUSTED_HOSTS`` fail closed unless
``WHEEL_AUTH_TOKEN`` is configured.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import socket
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging import getLogger
from pathlib import Path
from typing import Any

from core.utils import market_now
from core.wheel_runner import opaque_account_id
from execution.ledger import ExecutionLedger, redact_intent_key

logger = getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_MONITOR_PORT = 8001
DEFAULT_LOG_LINES = 60
MIN_HEARTBEAT_TTL_SEC = 900.0


def _parse_trusted_hosts(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    items = set()
    for part in str(raw).split(","):
        cleaned = part.strip().lower()
        if cleaned and cleaned != "*":
            items.add(cleaned)
    return frozenset(items)


def _is_loopback_netloc(netloc: str) -> bool:
    raw = (netloc or "").strip().lower()
    if not raw:
        return False
    host = raw.split("]", 1)[0].lstrip("[") if raw.startswith("[") else raw.rsplit(":", 1)[0]
    if host in ("localhost", "::1", "::ffff:127.0.0.1"):
        return True
    if host.startswith("127.") and host.count(".") == 3:
        parts = host.split(".")
        return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)
    return False


def _host_allowed(host_header: str, trusted_hosts: frozenset[str]) -> bool:
    if _is_loopback_netloc(host_header):
        return True
    if not trusted_hosts:
        return False
    normalized = (host_header or "").strip().lower()
    if normalized in trusted_hosts:
        return True
    bare = normalized.split("]", 1)[0].lstrip("[") if normalized.startswith("[") else normalized.rsplit(":", 1)[0]
    return bare in trusted_hosts


def _extract_secret(header_value: str) -> str:
    header = (header_value or "").strip()
    if not header:
        return ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer":
        return token.strip()
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
        except Exception:
            return ""
        if ":" in decoded:
            return decoded.split(":", 1)[1]
    return ""


def _probe_tcp(host: str, port: int, timeout: float = 1.0) -> dict[str, Any]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return {"reachable": True, "host": host, "port": int(port), "error": ""}
    except OSError as exc:
        return {"reachable": False, "host": host, "port": int(port), "error": str(exc)}


def _read_heartbeat(path: Path, now_utc: datetime) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False, "fresh": False, "running": False, "age_sec": None, "data": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"present": True, "fresh": False, "running": False, "age_sec": None, "error": str(exc), "data": {}}
    if not isinstance(data, dict):
        return {"present": True, "fresh": False, "running": False, "age_sec": None, "data": {}}
    age_sec = None
    updated_raw = str(data.get("updated_at_utc") or "").strip()
    if updated_raw:
        try:
            updated = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age_sec = max(0.0, (now_utc - updated.astimezone(timezone.utc)).total_seconds())
        except ValueError:
            age_sec = None
    interval = float(data.get("interval_sec") or 300.0)
    ttl = max(MIN_HEARTBEAT_TTL_SEC, interval * 3.0)
    running = bool(data.get("running"))
    fresh = bool(running and age_sec is not None and age_sec <= ttl)
    return {"present": True, "fresh": fresh, "running": running, "age_sec": age_sec, "ttl_sec": ttl, "data": data}


def _tail_moomoo_logs(log_dir: Path, limit: int = DEFAULT_LOG_LINES) -> list[str]:
    moomoo_dir = log_dir / "moomoo"
    if not moomoo_dir.is_dir():
        return []
    files = sorted(moomoo_dir.glob("moomoo_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return []
    try:
        lines = files[0].read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-max(1, int(limit)) :]


def _redact_row(row: dict[str, Any]) -> dict[str, Any]:
    copy = dict(row)
    if "account_id" in copy:
        copy["account_id"] = opaque_account_id(str(copy.get("account_id") or ""))
    if "intent_key" in copy:
        copy["intent_key"] = redact_intent_key(str(copy.get("intent_key") or ""))
    return copy


def build_monitor_snapshot(
    *,
    env: str,
    account_id: str,
    ledger_path: str | Path,
    heartbeat_path: str | Path,
    opend_host: str = "127.0.0.1",
    opend_port: int = 11111,
    log_dir: str | Path | None = None,
    log_lines: int = DEFAULT_LOG_LINES,
    now_utc: datetime | None = None,
    tcp_probe_fn=None,
) -> dict[str, Any]:
    """Assemble a read-only execution monitor payload without raw account IDs."""
    current_utc = now_utc or datetime.now(timezone.utc)
    ledger_file = Path(ledger_path)
    heartbeat = _read_heartbeat(Path(heartbeat_path), current_utc)
    opend = (tcp_probe_fn or _probe_tcp)(opend_host, opend_port)

    control_state: dict[str, Any] = {
        "killed": False,
        "kill_reason": "",
        "killed_at": None,
        "consecutive_errors": 0,
        "last_error": "",
    }
    daily_stats: dict[str, Any] = {"order_count": 0, "notional": 0.0}
    approvals: list[dict[str, Any]] = []
    active_orders: list[dict[str, Any]] = []
    recent_orders: list[dict[str, Any]] = []

    ledger_exists = ledger_file.is_file()
    if ledger_exists and account_id:
        # Read-only: the monitor may run on a volume that cannot take write locks.
        ledger = ExecutionLedger(ledger_file, read_only=True)
        trading_day = market_now().strftime("%Y-%m-%d")
        control_state = ledger.get_control_state(env, account_id)
        daily_stats = ledger.daily_stats(env, account_id, trading_day)
        approvals = [_redact_row(row) for row in ledger.list_approvals(env, account_id)]
        active_orders = [_redact_row(rec.to_dict()) for rec in ledger.list_active_orders(env, account_id)]
        recent_orders = [_redact_row(rec.to_dict()) for rec in ledger.list_recent_orders(env, account_id, limit=20)]

    logs_root = Path(log_dir) if log_dir is not None else Path(os.environ.get("WHEEL_LOG_DIR") or (REPO_ROOT / "logs"))
    killed = bool(control_state.get("killed"))
    healthy = bool(opend.get("reachable") and not killed and heartbeat.get("fresh"))

    return {
        "ok": healthy,
        "status": "healthy" if healthy else "degraded",
        "timestamp_utc": current_utc.isoformat(),
        "env": env,
        "account": opaque_account_id(account_id) if account_id else "",
        "ledger_exists": ledger_exists,
        "opend": opend,
        "daemon": heartbeat,
        "control_state": control_state,
        "daily_stats": daily_stats,
        "approvals": approvals,
        "active_orders": active_orders,
        "recent_orders": recent_orders,
        "recent_logs": _tail_moomoo_logs(logs_root, limit=log_lines),
    }


_MONITOR_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AYNIWHEEL Execution Monitor</title>
  <style>
    :root { color-scheme: dark; --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --ok:#2ea043; --warn:#d29922; --bad:#f85149; }
    * { box-sizing: border-box; }
    body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:var(--bg); color:var(--text); padding:20px; }
    .wrap { max-width: 1120px; margin: 0 auto; }
    header { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:18px; }
    h1 { margin:0; font-size:20px; letter-spacing:0.02em; }
    .pill { display:inline-block; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; border:1px solid var(--border); }
    .pill.ok { background:rgba(46,160,67,.18); color:#7ee787; border-color:rgba(46,160,67,.5); }
    .pill.bad { background:rgba(248,81,73,.18); color:#ffa198; border-color:rgba(248,81,73,.5); }
    .pill.warn { background:rgba(210,153,34,.18); color:#e3b341; border-color:rgba(210,153,34,.5); }
    .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap:12px; margin-bottom:16px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:14px; }
    .label { font-size:11px; text-transform:uppercase; color:var(--muted); margin-bottom:6px; letter-spacing:0.06em; }
    .val { font-size:18px; font-weight:600; }
    .sub { font-size:12px; color:var(--muted); margin-top:4px; word-break:break-word; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px; border-bottom:1px solid var(--border); }
    th { color:var(--muted); font-weight:600; font-size:11px; text-transform:uppercase; }
    pre { margin:0; font-size:12px; line-height:1.45; max-height:280px; overflow:auto; background:#090c10; padding:12px; border-radius:6px; border:1px solid var(--border); color:#c9d1d9; }
    .section { margin-bottom:16px; }
  </style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>AYNIWHEEL Execution Monitor (Read-Only)</h1>
      <div class="sub" id="meta">Loading...</div>
    </div>
    <div>
      <span class="pill" id="overall-badge">CHECKING</span>
    </div>
  </header>

  <div class="grid">
    <div class="card">
      <div class="label">OpenD Gateway</div>
      <div class="val" id="opend-val">—</div>
      <div class="sub" id="opend-sub"></div>
    </div>
    <div class="card">
      <div class="label">Execution Daemon</div>
      <div class="val" id="daemon-val">—</div>
      <div class="sub" id="daemon-sub"></div>
    </div>
    <div class="card">
      <div class="label">Kill Switch</div>
      <div class="val" id="kill-val">—</div>
      <div class="sub" id="kill-sub"></div>
    </div>
    <div class="card">
      <div class="label">Daily Risk Usage</div>
      <div class="val" id="daily-val">—</div>
      <div class="sub" id="daily-sub"></div>
    </div>
  </div>

  <div class="card section">
    <div class="label">Active &amp; Recent Orders</div>
    <table>
      <thead><tr><th>Updated</th><th>Ticker</th><th>Side</th><th>Qty</th><th>Limit</th><th>State</th><th>Contract</th></tr></thead>
      <tbody id="orders-body"><tr><td colspan="7" class="sub">No orders</td></tr></tbody>
    </table>
  </div>

  <div class="card section">
    <div class="label">Recent Execution Logs</div>
    <pre id="logs-pre">Waiting for logs...</pre>
  </div>
</div>
<script>
async function refreshMonitor() {
  try {
    const resp = await fetch('/api/status', { cache: 'no-store' });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const d = await resp.json();
    const badge = document.getElementById('overall-badge');
    badge.textContent = d.status.toUpperCase();
    badge.className = 'pill ' + (d.ok ? 'ok' : 'bad');
    document.getElementById('meta').textContent =
      `Env: ${d.env} | Account: ${d.account || 'unset'} | Updated: ${d.timestamp_utc}`;
    document.getElementById('opend-val').textContent = d.opend.reachable ? 'CONNECTED' : 'UNREACHABLE';
    document.getElementById('opend-sub').textContent = `${d.opend.host}:${d.opend.port} ${d.opend.error || ''}`;
    const hb = d.daemon || {};
    const hbData = hb.data || {};
    document.getElementById('daemon-val').textContent = hb.fresh ? (hbData.status || 'ALIVE').toUpperCase() : (hb.running ? 'STALE' : 'STOPPED');
    document.getElementById('daemon-sub').textContent = hb.present
      ? `PID ${hbData.pid || '?'} | cycles=${hbData.cycle_count ?? '?'} | ${hbData.reason || 'ok'} | age=${hb.age_sec != null ? Math.round(hb.age_sec) + 's' : '?'}`
      : 'No heartbeat file yet';
    const ctl = d.control_state || {};
    document.getElementById('kill-val').textContent = ctl.killed ? 'TRIPPED' : 'ARMED';
    document.getElementById('kill-sub').textContent = ctl.killed
      ? (ctl.kill_reason || 'killed')
      : `Errors: ${ctl.consecutive_errors || 0} ${ctl.last_error ? '| ' + ctl.last_error : ''}`;
    const ds = d.daily_stats || {};
    document.getElementById('daily-val').textContent = `${ds.order_count || 0} orders`;
    document.getElementById('daily-sub').textContent = `Notional: $${Number(ds.notional || 0).toFixed(2)} | Approvals: ${(d.approvals || []).length}`;
    const orders = (d.active_orders || []).concat(d.recent_orders || []);
    const seen = new Set();
    const rows = orders.filter(o => !seen.has(o.intent_key) && seen.add(o.intent_key));
    const tbody = document.getElementById('orders-body');
    tbody.innerHTML = rows.length ? rows.map(o =>
      `<tr><td>${o.updated_at || ''}</td><td>${o.ticker}</td><td>${o.side}</td><td>${o.qty}</td><td>${o.limit_price}</td><td>${o.state}</td><td>${o.contract_code}</td></tr>`
    ).join('') : '<tr><td colspan="7" class="sub">No orders recorded</td></tr>';
    document.getElementById('logs-pre').textContent = (d.recent_logs || []).join('\\n') || 'No log lines found.';
  } catch (err) {
    const badge = document.getElementById('overall-badge');
    badge.textContent = 'ERROR';
    badge.className = 'pill bad';
    document.getElementById('meta').textContent = 'Monitor poll failed: ' + err.message;
  }
}
refreshMonitor();
setInterval(refreshMonitor, 15000);
</script>
</body>
</html>
"""


def make_monitor_handler(
    *,
    snapshot_fn,
    trusted_hosts: frozenset[str] = frozenset(),
    auth_token: str = "",
):
    """Build an HTTP handler class bound to ``snapshot_fn`` and trust rules."""

    class MonitorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            logger.debug("monitor http: " + format, *args)

        def _send_json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, indent=2, sort_keys=True, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_access(self, *, require_auth: bool) -> bool:
            host_header = self.headers.get("Host") or ""
            if not _host_allowed(host_header, trusted_hosts):
                self._send_json(403, {"error": "untrusted host", "error_code": "loopback_trust_boundary"})
                return False
            if require_auth and auth_token:
                supplied = _extract_secret(self.headers.get("Authorization") or "")
                if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), auth_token.encode("utf-8")):
                    self._send_json(
                        401,
                        {"error": "authentication required", "error_code": "auth_required"},
                        headers={"WWW-Authenticate": 'Basic realm="AYNIWHEEL-MONITOR", charset="UTF-8"'},
                    )
                    return False
            return True

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                if not self._check_access(require_auth=False):
                    return
                snap = snapshot_fn()
                health_payload = {
                    "ok": snap["ok"],
                    "status": snap["status"],
                    "opend_reachable": snap["opend"]["reachable"],
                    "heartbeat_fresh": snap["daemon"]["fresh"],
                    "killed": snap["control_state"].get("killed", False),
                    "consecutive_errors": snap["control_state"].get("consecutive_errors", 0),
                    "timestamp_utc": snap["timestamp_utc"],
                }
                self._send_json(200 if snap["ok"] else 503, health_payload)
                return
            if path == "/api/status":
                if not self._check_access(require_auth=True):
                    return
                self._send_json(200, snapshot_fn())
                return
            if path == "/":
                if not self._check_access(require_auth=True):
                    return
                self._send_html(200, _MONITOR_HTML)
                return
            self._send_json(404, {"error": "not found"})

    return MonitorHandler


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only HTTP execution monitor")
    parser.add_argument("--host", default=os.environ.get("MONITOR_BIND_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MONITOR_PORT") or DEFAULT_MONITOR_PORT))
    parser.add_argument("--account-id", default=None)
    parser.add_argument("--realmoney", action="store_true")
    parser.add_argument("--ledger-path", default=os.environ.get("EXECUTION_LEDGER_PATH") or "execution_ledger.db")
    parser.add_argument("--heartbeat-path", default=os.environ.get("EXECUTION_HEARTBEAT_PATH") or None)
    parser.add_argument("--opend-host", default=os.environ.get("MOOMOO_OPEND_HOST") or "127.0.0.1")
    parser.add_argument("--opend-port", type=int, default=int(os.environ.get("MOOMOO_OPEND_PORT") or 11111))
    parser.add_argument("--trusted-hosts", default=os.environ.get("WHEEL_TRUSTED_HOSTS") or "")
    parser.add_argument("--auth-token", default=os.environ.get("WHEEL_AUTH_TOKEN") or "")
    return parser


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv()
    args = build_parser().parse_args(argv)
    bind_host = str(args.host or "127.0.0.1").strip()
    trusted_hosts = _parse_trusted_hosts(args.trusted_hosts)
    auth_token = str(args.auth_token or "").strip()

    if (bind_host not in LOOPBACK_BIND_HOSTS or trusted_hosts) and not auth_token:
        print("refused: non-loopback monitor bind or WHEEL_TRUSTED_HOSTS requires WHEEL_AUTH_TOKEN", file=sys.stderr)
        return 2

    env = "REAL" if args.realmoney else "SIMULATE"
    default_account = (
        os.environ.get("MOOMOO_ACCOUNT_ID")
        if env == "REAL"
        else (os.environ.get("MOOMOO_SIMULATE_ACCOUNT_ID") or os.environ.get("MOOMOO_ACCOUNT_ID"))
    )
    account_id = str(args.account_id or default_account or "").strip()
    ledger_path = Path(args.ledger_path)
    if not ledger_path.is_absolute():
        ledger_path = (REPO_ROOT / ledger_path).resolve()
    heartbeat_path = Path(args.heartbeat_path) if args.heartbeat_path else Path(f"{ledger_path}.heartbeat.json")
    if not heartbeat_path.is_absolute():
        heartbeat_path = (REPO_ROOT / heartbeat_path).resolve()

    handler = make_monitor_handler(
        snapshot_fn=lambda: build_monitor_snapshot(
            env=env,
            account_id=account_id,
            ledger_path=ledger_path,
            heartbeat_path=heartbeat_path,
            opend_host=args.opend_host,
            opend_port=args.opend_port,
        ),
        trusted_hosts=trusted_hosts,
        auth_token=auth_token,
    )
    server = ThreadingHTTPServer((bind_host, int(args.port)), handler)
    logger.info("Execution monitor listening on %s:%s (%s)", bind_host, args.port, env)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
