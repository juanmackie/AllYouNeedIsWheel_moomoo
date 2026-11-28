# TrueNAS Linux Custom App Deployment (Tailscale + In-Container OpenD)

This stack runs **Tailscale Serve**, **Moomoo OpenD**, the **read-only Wheel Dashboard (`web`)**, the **execution daemon (`exec-daemon`)**, and the **read-only Execution Monitor (`monitor`)** in one shared-loopback Docker Compose pod.

## Security & Network Topology

- `tailscale` owns the pod network namespace (`network_mode: "service:tailscale"` on every service) with **zero host ports exposed on your TrueNAS LAN**.
- `docker/tailscale/serve.json` terminates Tailscale HTTPS and proxies:
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net` (`:443`) -> `http://127.0.0.1:8000` (Dashboard)
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443` -> `http://127.0.0.1:8001` (Execution Monitor)
- `opend`, `web`, and `monitor` bind **strictly to `127.0.0.1`** inside the pod. OpenD (`11111`) is never published to either the LAN or the Tailnet.
- `WHEEL_TRUSTED_HOSTS` + `WHEEL_AUTH_TOKEN` validate `Host`/`Origin` headers and require HTTP Basic/Bearer authentication for Tailscale HTTPS access (`GET /health` remains unauthenticated on loopback/trusted hosts for health probes).

## Prerequisites in Tailscale Admin

1. Enable **MagicDNS** and **HTTPS Certificates** in your Tailscale admin DNS settings.
2. Generate an auth key (`tskey-auth-...`, reusable or tagged, e.g. `tag:server`).

## Dataset & Environment Setup on TrueNAS

Create a persistent directory on your TrueNAS dataset (for example `/mnt/pool/apps/ayniwheel`) with `./data` alongside `compose.yaml` and a `.env` file:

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
3. If OpenD prompts for an interactive verification code on first login, run OpenD interactively once (`docker compose run --rm -it opend`) or inspect/send via its local telnet port (`127.0.0.1:22222` inside `ayniwheel-opend`). Once trusted, `/data/opend` preserves the session across rebuilds.

## Monitoring

- **Wheel Dashboard**: `https://<TS_HOSTNAME>.<your-tailnet>.ts.net`
- **Execution Monitor UI**: `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443` (auto-refreshes every 15s: OpenD status, daemon heartbeat freshness, kill-switch banner, daily order/notional usage, active/recent orders, and `logs/moomoo` tail)
- **Health Endpoints**:
  - `https://<TS_HOSTNAME>.<your-tailnet>.ts.net:8443/health` returns `200` only when OpenD is reachable, the kill switch is not tripped, and the daemon heartbeat is fresh (`503` otherwise) — ideal for Uptime Kuma on your Tailnet.
- **Webhook Heartbeats**: Set `EXECUTION_WEBHOOK_URL` and `EXECUTION_HEARTBEAT_SEC=3600` for immediate alerts on submissions, errors, or kill-switch trips plus hourly liveness pings.

## Operator Commands

```bash
# Check ledger status from the daemon container
docker compose exec exec-daemon python run_execution.py --status --account-id 228348

# Probe SIMULATE connectivity
docker compose exec exec-daemon python run_execution.py --probe-sim --account-id 228348

# Trip or clear the kill switch
docker compose exec exec-daemon python run_execution.py --kill "manual stop" --account-id 228348
docker compose exec exec-daemon python run_execution.py --unkill --account-id 228348
```
