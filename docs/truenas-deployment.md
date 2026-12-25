# TrueNAS Linux Custom App Deployment (Tailscale + In-Container OpenD)

This stack runs **Tailscale Serve**, **Moomoo OpenD**, the **read-only Wheel Dashboard (`web`)**, the **execution daemon (`exec-daemon`)**, and the **read-only Execution Monitor (`monitor`)** in one shared-loopback Docker Compose pod (`compose.yaml`).

## Security & Network Topology

- `tailscale` owns the pod network namespace (`network_mode: "service:tailscale"` on every service) with **zero host ports exposed on your TrueNAS LAN**.
- `docker/tailscale/serve.json` terminates Tailscale HTTPS and proxies:
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net` (`:443`) -> `http://127.0.0.1:8000` (Wheel Dashboard)
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443` -> `http://127.0.0.1:8001` (Execution Monitor)
- `opend`, `web`, and `monitor` bind **strictly to `127.0.0.1`** inside the pod. OpenD (`11111`) is never published to either the LAN or the Tailnet.
- `WHEEL_TRUSTED_HOSTS` + `WHEEL_AUTH_TOKEN` validate `Host`/`Origin` headers and require HTTP Basic/Bearer authentication for Tailscale HTTPS access (`GET /health` remains unauthenticated on loopback/trusted hosts for health probes). Non-loopback binds or `WHEEL_TRUSTED_HOSTS` **fail closed** if `WHEEL_AUTH_TOKEN` is missing.
- **Security review**: Before enabling `REAL` money or exposing access beyond loopback, complete a human security review of your Tailscale ACLs, `WHEEL_AUTH_TOKEN`, and trade PIN file permissions.

## Prerequisites in Tailscale Admin

1. Enable **MagicDNS** and **HTTPS Certificates** in your Tailscale admin DNS settings.
2. Generate an auth key (`tskey-auth-...`, reusable or tagged, e.g. `tag:server`).

## Dataset & Environment Setup on TrueNAS

### Option A: Docker Compose CLI / Dockge (Recommended)

Create a persistent directory on your TrueNAS dataset (for example `/mnt/pool/apps/ayniwheel`) with `./data` alongside `compose.yaml` and `.env`:

```bash
git clone <your-repo-url> /mnt/pool/apps/ayniwheel
cd /mnt/pool/apps/ayniwheel
mkdir -p data
```

Create `.env` in `/mnt/pool/apps/ayniwheel/.env` (`chmod 600 .env`):

```dotenv
TS_HOSTNAME=ayniwheel
TS_AUTHKEY=tskey-auth-replace-me
WHEEL_TRUSTED_HOSTS=ayniwheel.your-tailnet.ts.net
WHEEL_AUTH_TOKEN=replace-with-a-long-random-secret

MOOMOO_LOGIN=your_moomoo_login
MOOMOO_PASSWORD=your_moomoo_password
MOOMOO_SIMULATE_ACCOUNT_ID=228348
MOOMOO_PORTFOLIO_ENV=SIMULATE
MOOMOO_SECURITY_FIRM=FUTUSECURITIES
WATCHLIST=AAPL,MSFT,NVDA

# Optional webhook alerts + hourly heartbeat (https:// or loopback http:// only)
EXECUTION_WEBHOOK_URL=https://discord.com/api/webhooks/...
EXECUTION_HEARTBEAT_SEC=3600
```

### Option B: TrueNAS Scale UI ("Install via YAML")

If pasting `compose.yaml` directly into TrueNAS **Apps -> Discover Apps -> Custom App -> Install via YAML**:
- Pre-create `/mnt/<pool>/apps/ayniwheel/data` and `/mnt/<pool>/apps/ayniwheel/docker/tailscale` (containing `serve.json`).
- Replace the relative `./data` and `./docker/tailscale` volume paths in `compose.yaml` with absolute host paths (`/mnt/<pool>/apps/ayniwheel/data:/data`, etc.) and replace relative `build:` contexts if building locally first (`docker compose build` or pushing to a private registry).
- Ensure `/dev/net/tun` and `NET_ADMIN` / `SYS_MODULE` are permitted for the `tailscale` container.

## Container Environment Reference

| Variable | Default / Example | Purpose |
|---|---|---|
| `TS_HOSTNAME` | `ayniwheel` | Tailscale node name (`<TS_HOSTNAME>.<tailnet>.ts.net`) |
| `TS_AUTHKEY` | Required | Tailscale auth key (`tskey-auth-...`) |
| `WHEEL_TRUSTED_HOSTS` | Required for Tailscale | Comma-separated allowed `Host`/`Origin` names |
| `WHEEL_AUTH_TOKEN` | Required for Tailscale | HTTP Basic password / Bearer token |
| `MOOMOO_LOGIN` / `MOOMOO_PASSWORD` | Required (unless custom `FutuOpenD.xml`) | Moomoo OpenD credentials |
| `MOOMOO_PORTFOLIO_ENV` | `SIMULATE` | Account environment; `REAL` requires an explicit account id |
| `MOOMOO_ACCOUNT_ID` | — | Explicit account id; required for `REAL` |
| `MOOMOO_SIMULATE_ACCOUNT_ID` | — | Optional default account id for exec-daemon and monitor in `SIMULATE` |
| `MOOMOO_SECURITY_FIRM` | `FUTUSECURITIES` | Broker region matching the Moomoo account (e.g. `FUTUAU`, `FUTUINC`, `FUTUSG`) |
| `WATCHLIST` | — | Optional legacy static tickers merged as the config source |
| `OPEND_VERSION` | `10.1.6108` | OpenD version downloaded by `docker/opend/Dockerfile` |
| `OPEND_URL` | Futu CDN URL for `OPEND_VERSION` | Override the OpenD download URL |
| `WHEEL_DB_PATH` | `/data/options.db` | Persistent dashboard SQLite DB |
| `WHEEL_LOG_DIR` | `/data/logs` | Persistent logs directory (`moomoo/`, `api/`, `opend-runtime.log`) |
| `EXECUTION_LEDGER_PATH` | `/data/execution_ledger.db` | Persistent execution SQLite ledger |
| `EXECUTION_HEARTBEAT_PATH` | `/data/execution_ledger.db.heartbeat.json` | Atomic daemon heartbeat file read by `monitor` |
| `EXECUTION_HEARTBEAT_SEC` | `3600` | Periodic webhook liveness interval (`0` disables) |
| `EXECUTION_WEBHOOK_URL` | — | `https://` (or loopback `http://`) webhook target |
| `MOOMOO_TRADE_PIN_FILE` | — | `chmod 600` secret file containing the REAL trade PIN (never a CLI arg or env value) |

## First-Time OpenD Login / 2FA Inside the Container

1. Start Tailscale + OpenD first and watch OpenD logs for any first-time SMS/2FA verification prompt:
   ```bash
   docker compose up -d --build tailscale opend
   docker compose logs -f opend
   ```
2. Once OpenD opens `127.0.0.1:11111` (caching device trust under `/data/opend/AppData.dat` and `/data/opend/dot_moomoo`), start the rest of the pod:
   ```bash
   docker compose up -d --build
   ```
3. If OpenD requires an interactive verification code on first login, run OpenD interactively once (`docker compose run --rm -it opend`) or use its local telnet port (`127.0.0.1:22222` inside `ayniwheel-opend`). Once trusted, `/data/opend` preserves the session across rebuilds.

## Verify the HTTP contract (no Docker needed)

`verification/stack_smoke.py` starts the dashboard and the execution monitor on loopback with temporary state and a stand-in OpenD listener, then checks over real HTTP that:

- the monitor `GET /health` answers without a token and reports real OpenD reachability, and returns `503` while OpenD is unreachable or the daemon heartbeat is stale;
- an untrusted `Host` header is refused with `403`;
- `WHEEL_AUTH_TOKEN` is required on every path except `GET /health` (loopback included), with HTTP Basic and Bearer both accepted;
- the monitor page renders and the account id is redacted.

```bash
uv run python verification/stack_smoke.py
```

Run it on the TrueNAS host before the first trial, and again on another machine to confirm the deployed Tailscale endpoints answer the same way.

## Monitoring

- **Wheel Dashboard**: `https://<TS_HOSTNAME>.<your-tailnet>.ts.net` (Basic Auth: any username, password = `WHEEL_AUTH_TOKEN`)
- **Execution Monitor UI**: `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443` (auto-refreshes every 15s: OpenD status, daemon heartbeat freshness, kill-switch banner, daily order/notional usage, active/recent orders, and `logs/moomoo` tail)
- **Health Endpoints**:
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443/health` returns `200` only when OpenD is reachable, the kill switch is not tripped, and the daemon heartbeat is fresh (`503` otherwise) — point Uptime Kuma here.
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net/health` reports web dashboard DB + OpenD status.
- **Webhook Heartbeats**: Set `EXECUTION_WEBHOOK_URL` and `EXECUTION_HEARTBEAT_SEC=3600` for immediate alerts on submissions, errors, or kill-switch trips plus hourly liveness pings.

## Safe Rollout: Dry-Run -> `SIMULATE --live-submit` -> `REAL`

1. **Dry-run (default)**: `compose.yaml` starts `exec-daemon` in `SIMULATE`, `exits_only`, without `--live-submit` (and with `--reclaim-stale-lock` for clean container restarts).
2. **SIMULATE soak**: After verifying `--probe-sim`, add `"--live-submit"` to `exec-daemon`'s `command` in `compose.yaml` and recreate (`docker compose up -d exec-daemon`). Monitor through a full US regular session (`09:30-16:00 ET`).
3. **REAL mode (only after soak + human security review)**:
   - Never pass the trade PIN as a CLI arg or env value; mount a `chmod 600` secret file (e.g. `./secrets/trade_pin.txt:/run/secrets/trade_pin:ro`) and set `MOOMOO_TRADE_PIN_FILE=/run/secrets/trade_pin` plus explicit `MOOMOO_ACCOUNT_ID`, `--realmoney`, and `--confirm-real`.

## Updates, Backups & Troubleshooting

- **Update & rebuild**:
  ```bash
  git pull && docker compose up -d --build
  ```
- **Back up state**: Snapshot or copy `/mnt/<pool>/apps/ayniwheel/data` (`options.db`, `execution_ledger.db`, `opend/`, `tailscale/`).
- **`403 loopback_trust_boundary`**: Confirm `WHEEL_TRUSTED_HOSTS` includes the exact MagicDNS hostname you open in the browser (`ayniwheel.<tailnet>.ts.net`).
- **`401 auth_required`**: Enter `WHEEL_AUTH_TOKEN` as the HTTP Basic Auth password (username can be anything, e.g. `wheel`).
- **`503` on `:8443/health`**: Check `docker compose logs opend` and `docker compose logs exec-daemon` — either OpenD is down, the kill switch is tripped, or `exec-daemon` hasn't written a fresh heartbeat within `max(900s, interval_sec * 3)`.

## Operator Commands

```bash
# Check ledger status from the daemon container
docker compose exec exec-daemon python run_execution.py --status --account-id 228348

# Probe SIMULATE connectivity
docker compose exec exec-daemon python run_execution.py --probe-sim --account-id 228348

# Trip or clear the kill switch for the resolved account id (both SIMULATE and REAL rows)
docker compose exec exec-daemon python run_execution.py --kill "manual stop" --all-envs --account-id 228348
docker compose exec exec-daemon python run_execution.py --unkill --all-envs --account-id 228348
# If the REAL account id differs from the SIMULATE one, halt it separately:
docker compose exec exec-daemon python run_execution.py --kill "manual stop" --realmoney --confirm-real --account-id <REAL_ID>
```
