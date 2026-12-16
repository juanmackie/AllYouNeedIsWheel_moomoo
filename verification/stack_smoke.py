#!/usr/bin/env python3
"""Host-local smoke test of the dashboard and execution-monitor HTTP surfaces.

Runs the two real processes (``run_api.py`` and ``python -m execution.monitor``)
on loopback with temporary state, a stand-in OpenD listener, and a token-gated
trusted-host configuration. It then checks, over real HTTP:

- ``GET /health`` answers without a token and reports real OpenD reachability;
  it stays ``503`` while OpenD is unreachable or the daemon heartbeat is stale.
- An untrusted ``Host`` header is refused with ``403`` (loopback trust boundary).
- A configured ``WHEEL_AUTH_TOKEN`` is required on every other path, with
  HTTP Basic and Bearer both accepted.
- The monitor renders its read-only page and redacts the account id.

No Moomoo SDK, OpenD, or Docker is needed, so this runs on the Linux container
target and on Windows. Use it before a TrueNAS trial and after deploying, to
prove the publish/trust/auth contract instead of assuming it.

Usage::

    uv run python verification/stack_smoke.py
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "stack-smoke-token"
TRUSTED_HOST = "ayniwheel.smoke.invalid"
BOOT_TIMEOUT_SEC = 60.0
results: list[tuple[bool, str, object, object]] = []


def record(name: str, got: object, want: object) -> None:
    ok = got == want
    results.append((ok, name, got, want))
    print(f"{'PASS' if ok else 'FAIL'} {name}: got {got!r} want {want!r}")


def free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def start_opend_stand_in() -> tuple[socket.socket, int]:
    """Accept and immediately close connections, the way a reachable gateway behaves."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    port = int(srv.getsockname()[1])

    def loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                return

    import threading

    threading.Thread(target=loop, daemon=True).start()
    return srv, port


def write_heartbeat(path: Path, age_sec: float) -> None:
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_sec)
    path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "running": True,
                "interval_sec": 300,
                "cycle_count": 1,
                "status": "ok",
                "env": "SIMULATE",
                "updated_at_utc": stamp.isoformat(),
            }
        ),
        encoding="utf-8",
    )


def request(port: int, path: str, *, host: str | None = None, token: str | None = None) -> tuple[int, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    req.add_header("Host", host or f"127.0.0.1:{port}")
    if token:
        raw = base64.b64encode(f"user:{token}".encode()).decode()
        req.add_header("Authorization", f"Basic {raw}")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def wait_for_port(proc: subprocess.Popen, port: int, label: str) -> bool:
    deadline = time.monotonic() + BOOT_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = proc.communicate(timeout=5)[0] or ""
            print(f"{label} exited before listening:\n{output[-3000:]}")
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    print(f"{label} did not listen on {port} within {BOOT_TIMEOUT_SEC:.0f}s")
    return False


def spawn(args: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, *args],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()


def base_env(work: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "WHEEL_AUTH_TOKEN": TOKEN,
            "WHEEL_TRUSTED_HOSTS": TRUSTED_HOST,
            "WHEEL_LOG_DIR": str(work / "logs"),
        }
    )
    return env


def check_monitor(work: Path, *, opend_port: int, heartbeat_age: float, expected_health: int, label: str) -> None:
    port = free_port()
    heartbeat = work / f"ledger-{label}.heartbeat.json"
    write_heartbeat(heartbeat, heartbeat_age)
    env = base_env(work)
    env.update(
        {
            "MONITOR_BIND_HOST": "127.0.0.1",
            "MONITOR_PORT": str(port),
            "EXECUTION_LEDGER_PATH": str(work / f"ledger-{label}.db"),
            "EXECUTION_HEARTBEAT_PATH": str(heartbeat),
            "MOOMOO_OPEND_HOST": "127.0.0.1",
            "MOOMOO_OPEND_PORT": str(opend_port),
        }
    )
    proc = spawn(["-m", "execution.monitor", "--account-id", "SMOKE-ACCOUNT"], env)
    try:
        if not wait_for_port(proc, port, f"monitor[{label}]"):
            record(f"monitor[{label}] boot", False, True)
            return
        code, body = request(port, "/health")
        record(f"monitor[{label}] /health status", code, expected_health)
        payload = json.loads(body)
        record(f"monitor[{label}] /health ok", payload["ok"], expected_health == 200)
        record(f"monitor[{label}] opend_reachable", payload["opend_reachable"], opend_port != 0)

        code, _ = request(port, "/health", host="evil.example.com")
        record(f"monitor[{label}] untrusted host", code, 403)

        code, body = request(port, "/api/status", host=TRUSTED_HOST)
        record(f"monitor[{label}] status without token", code, 401)
        record(f"monitor[{label}] auth error code", json.loads(body).get("error_code"), "auth_required")

        code, body = request(port, "/api/status", host=TRUSTED_HOST, token=TOKEN)
        record(f"monitor[{label}] status with token", code, 200)
        record(f"monitor[{label}] account redacted", json.loads(body).get("account") != "SMOKE-ACCOUNT", True)

        code, body = request(port, "/", host=TRUSTED_HOST, token=TOKEN)
        record(f"monitor[{label}] page", code, 200)
        record(f"monitor[{label}] page title", "AYNIWHEEL Execution Monitor" in body, True)

        req = urllib.request.Request(f"http://127.0.0.1:{port}/")
        req.add_header("Host", TRUSTED_HOST)
        req.add_header("Authorization", f"Bearer {TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                record(f"monitor[{label}] bearer token", resp.status, 200)
        except urllib.error.HTTPError as exc:
            record(f"monitor[{label}] bearer token", exc.code, 200)
    finally:
        stop(proc)


def check_dashboard(work: Path, opend_port: int) -> None:
    port = free_port()
    env = base_env(work)
    env.update(
        {
            "PORT": str(port),
            "WHEEL_BIND_HOST": "127.0.0.1",
            "WHEEL_DB_PATH": str(work / "options.db"),
            "CONNECTION_CONFIG": "connection.json.example",
            "MOOMOO_OPEND_HOST": "127.0.0.1",
            "MOOMOO_OPEND_PORT": str(opend_port),
            "MOOMOO_PORTFOLIO_ENV": "SIMULATE",
        }
    )
    proc = spawn(["run_api.py"], env)
    try:
        if not wait_for_port(proc, port, "dashboard"):
            record("dashboard boot", False, True)
            return
        code, body = request(port, "/health")
        record("dashboard /health status", code, 200)
        record("dashboard /health json", "status" in json.loads(body), True)

        code, _ = request(port, "/health", host="evil.example.com")
        record("dashboard untrusted host", code, 403)

        code, _ = request(port, "/", host=TRUSTED_HOST)
        record("dashboard page without token", code, 401)

        code, body = request(port, "/", host=TRUSTED_HOST, token=TOKEN)
        record("dashboard page with token", code, 200)
        record("dashboard page html", "<html" in body.lower(), True)
    finally:
        stop(proc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__ or "stack smoke")
    parser.add_argument("--keep", action="store_true", help="keep the temporary state directory")
    args = parser.parse_args(argv)

    (ROOT / "_tmp").mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="stack-smoke-", dir=str(ROOT / "_tmp")))
    (work / "logs").mkdir(parents=True, exist_ok=True)
    fake_opend: socket.socket | None = None
    try:
        fake_opend, opend_port = start_opend_stand_in()

        check_monitor(
            work,
            opend_port=0,
            heartbeat_age=1,
            expected_health=503,
            label="opend-down",
        )
        check_monitor(
            work,
            opend_port=opend_port,
            heartbeat_age=7200,
            expected_health=503,
            label="stale-heartbeat",
        )
        check_monitor(
            work,
            opend_port=opend_port,
            heartbeat_age=1,
            expected_health=200,
            label="healthy",
        )
        check_dashboard(work, opend_port)
    finally:
        if fake_opend is not None:
            fake_opend.close()
        if args.keep:
            print(f"state kept in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

    failed = [row for row in results if not row[0]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
