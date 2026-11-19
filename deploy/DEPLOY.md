# Live server deployment

Deploys the trading-algo stack (Postgres + algo loop + FastAPI + Next.js) behind an HTTPS
reverse proxy on your VPS, with the dashboard firewalled to your own IP. A server gives you a
**static IP to whitelist with Kotak** and keeps the loop running through market hours.

Target: Ubuntu 22.04+ VPS with a static public IP. Replace `SERVER_IP`, `YOUR_IP`, and
`algo.example.com` with real values.

## 1. Whitelist the server IP with Kotak

Register the server's public IP (`SERVER_IP`) with Kotak Neo (developer portal / support), the
same way your current IP is authorised. Live API calls are rejected from non-whitelisted IPs.

## 2. Install Docker on the server

```bash
ssh ubuntu@SERVER_IP
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # log out/in so the group applies
```

## 3. Get the code

```bash
git clone <this repo's SSH URL> ~/trading-algo
cd ~/trading-algo
```

## 4. Create `.env` on the server (never commit it)

Copy your working local `.env` and add the production lines below. Generate a strong
`WEB_AUTH_SECRET` (`openssl rand -hex 32`).

```dotenv
# --- production access ---
BIND_ADDR=127.0.0.1:                 # bind api/web to localhost only (proxy fronts them)
SITE_ADDRESS=algo.example.com        # your domain -> real TLS. Or ":443" for a self-signed cert.
NEXT_PUBLIC_API_BASE=                # leave EMPTY: the web app calls the API same-origin via the proxy

# --- must be strong on a public server ---
WEB_AUTH_PASSWORD=<a long random password>
WEB_AUTH_SECRET=<openssl rand -hex 32>

# --- live trading (only when you intend real orders) ---
ALGO_MODE=live
ALGO_CONFIRM_LIVE=YES
INSTALL_BROKER=1                     # retained for compatibility; the SDK is always installed
```

### IP only (no domain) — generate a self-signed cert

Clients don't send SNI for a bare IP, so Caddy needs an explicit cert (with the IP in its SAN):

```bash
cd ~/trading-algo && mkdir -p deploy/certs
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout deploy/certs/key.pem -out deploy/certs/cert.pem \
  -subj "/CN=SERVER_IP" -addext "subjectAltName=IP:SERVER_IP"
```

Set `SITE_ADDRESS=:443` in `.env`. The `deploy/Caddyfile` already points at these cert files.
(With a domain instead: set `SITE_ADDRESS=algo.example.com`, delete the `tls` line in the
Caddyfile, and Caddy auto-provisions a real Let's Encrypt cert.)

## 5. Firewall — restrict the dashboard to your IP

Host-level with ufw (SSH stays open; key-only auth):

```bash
sudo ufw allow OpenSSH
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw --force enable
```

**Two ufw + Docker gotchas** handled by the script below:
1. Docker-published ports (Caddy's 80/443) go into the `nat` table and **BYPASS ufw** — a
   `ufw allow 443` rule does NOT restrict them. They must be gated in the `DOCKER-USER` chain.
2. Enabling ufw makes its `FORWARD` chain **reject Docker's forwarded traffic**, so containers
   lose outbound internet (the algo can't reach Kotak). Fix: `DEFAULT_FORWARD_POLICY="ACCEPT"`
   plus explicit `FORWARD` ACCEPT for the Docker bridges (outbound + return only, so the inbound
   80/443 restriction is preserved).

```bash
sudo sed -i 's/^DEFAULT_FORWARD_POLICY=.*/DEFAULT_FORWARD_POLICY="ACCEPT"/' /etc/default/ufw
sudo tee /etc/docker-user-firewall.sh >/dev/null <<'EOF'
#!/bin/bash
ALLOW=YOUR_IP
# INBOUND: restrict Docker-published 80/443 to the operator IP (DOCKER-USER bypasses ufw)
for r in "-j DROP" "-s 127.0.0.1 -j RETURN" "-s $ALLOW -j RETURN"; do
  while iptables -D DOCKER-USER -p tcp -m multiport --dports 80,443 $r 2>/dev/null; do :; done
done
iptables -I DOCKER-USER -p tcp -m multiport --dports 80,443 -j DROP
iptables -I DOCKER-USER -p tcp -m multiport --dports 80,443 -s 127.0.0.1 -j RETURN
iptables -I DOCKER-USER -p tcp -m multiport --dports 80,443 -s $ALLOW -j RETURN
# FORWARD: allow container bridge OUTBOUND + established RETURN (NEW inbound still hits DOCKER-USER)
for r in "-i br+ -j ACCEPT" "-i docker0 -j ACCEPT" "-m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"; do
  while iptables -D FORWARD $r 2>/dev/null; do :; done
done
iptables -I FORWARD -i br+ -j ACCEPT
iptables -I FORWARD -i docker0 -j ACCEPT
iptables -I FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
EOF
sudo chmod +x /etc/docker-user-firewall.sh
sudo tee /etc/systemd/system/docker-user-firewall.service >/dev/null <<'EOF'
[Unit]
After=docker.service
Requires=docker.service
# PartOf makes systemd re-run this unit whenever docker restarts. Without it, `After`/`Requires`
# only order the units at boot — a later `systemctl restart docker` re-inserts DOCKER-USER at the
# top of FORWARD, pushing the bridge ACCEPT rules below it, and container outbound silently dies.
PartOf=docker.service
[Service]
Type=oneshot
# Keeps the oneshot "active" after it exits, so PartOf restart propagation actually fires.
RemainAfterExit=yes
ExecStart=/etc/docker-user-firewall.sh
[Install]
WantedBy=multi-user.target
EOF
sudo systemctl enable --now docker-user-firewall.service
```

> If you enabled ufw before adding the FORWARD rules and containers went offline, run
> `sudo systemctl restart docker && sudo systemctl start docker-user-firewall` to restore.

**Rule order is what matters.** The bridge ACCEPTs must sit *above* the `DOCKER-USER` jump —
`DOCKER-USER` is in the `FORWARD` chain, which carries both directions, so its 80/443 `DROP`
also kills containers' *outbound* HTTPS if it is hit first. Verify with:

```bash
sudo iptables -L FORWARD -n -v --line-numbers | head -6   # ESTABLISHED, docker0, br+ ... then DOCKER-USER
sudo docker exec trading-algo-api-1 python -c \
  "import socket; socket.create_connection(('mis.kotaksecurities.com',443),8); print('outbound OK')"
```

If `DOCKER-USER` is at position 1, the rules went stale — `sudo systemctl start docker-user-firewall`
restores them. Symptom when stale: the `algo` container crash-loops on startup with
`[Errno 101] Network is unreachable` reaching `mis.kotaksecurities.com`, while `api`/`web`/`caddy`
stay up (they need no outbound), so the dashboard looks healthy and only trading is dead. Check
`docker inspect -f '{{.RestartCount}}' trading-algo-algo-1` — a large count is the tell.

`BIND_ADDR=127.0.0.1:` also keeps ports 8000/3001 on localhost only, so they are never reachable
from the internet. Your public IP is dynamic — if it changes, update `ALLOW` in the script (and
re-run it) and the dashboard will be reachable again; SSH stays open so you can always get back in.

## 6. Build and start

```bash
cd ~/trading-algo
docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d --build
```

Verify:

```bash
docker compose ps                      # db, algo, api, web, caddy all up
docker compose logs -f algo | grep -E "kotak_login_ok|running|session_started"
curl -sk https://localhost/health      # {"status":"ok"} through the proxy
```

Open `https://algo.example.com` (or `https://SERVER_IP`) from your allowlisted IP and log in.

## 7. Updating

```bash
cd ~/trading-algo && git pull
docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d --build
```

## Notes / safety

- The algo boots into a live session automatically (mode=live, confirm=YES). To bring it up
  **without** trading, start with `ALGO_MODE=paper`, confirm the dashboard, then switch to live.
- The API's `/api/login` is only reachable from your IP behind the firewall; if you later open
  access wider, add rate-limiting there first.
- Postgres is not published; back up the `pgdata` volume if you care about history.
- Keep `SITE_ADDRESS`, `BIND_ADDR`, and secrets **only** in the server `.env` (gitignored).

## Operating a live session (read before setting `ALGO_MODE=live`)

A redeploy after 15:30 IST is the right window: `run_algo` boots **idle** outside the trading
window (`boot_idle`, "awaiting market_open"), reconciles broker state for the dashboard, and arms
at 09:15. Square-off is a scheduled job, not a startup action, so a post-close deploy places
nothing.

### Pre-arm checks

1. **Verify the container host's clock is NTP-synced, and record the offset.**
   ```bash
   timedatectl status     # expect: "System clock synchronized: yes"
   chronyc tracking       # offset should be milliseconds
   ```
   The duplicate-order guard tolerates **5 s** of skew between this host and Kotak's stamps; the
   cliff is measured at -6 s. Past it, a live order reads as *absent*, its local row is stamped
   REJECTED, and a **second live order** is placed — and the log line does not distinguish that
   from a true absence. If the box has ever been suspended/resumed, or has no time service, fix
   that **before** arming.
2. **Do not arm on an account you are also trading by hand.** `square_off_all` treats the broker
   as the source of truth and flattens *every* position it finds, with no algo-ownership filter.
   It will square off your manual legs at `ALGO_SQUAREOFF_TIME`.
3. **Do not restart the container while a position is open.** State is not rehydrated: a position
   carried across a restart has **no stop, no target and no trailing stop**, and the entry block
   and unattributed-fill evidence are in-process only.

### What to watch, in priority order

1. **`order_feed_fill_not_booked` — the most important line, read as a pair.** If a
   `fill_recorded` with the same `client_tag` follows within seconds, it was an intermediate
   tranche and nothing is wrong (a 75-qty order filling in three pieces emits two of these). If no
   `fill_recorded` follows **and** the order goes CANCELLED/REJECTED while `filled` was non-zero,
   **there is live exposure with no stop** — flatten it by hand at the broker. A partial fill is
   deliberately *loud but unmanaged*: the operator is the fill accounting. Known false positive to
   discount: `state=CANCELLED` carrying a quantity you already saw booked.
2. **`unknown_submit_absent_at_broker`** — the only line meaning "we concluded our order does not
   exist", and it releases the entry block onto a second real order. Check the broker's order book
   by hand for that strike before letting the next entry go. Good companions:
   `unknown_submit_live_at_broker` (block correctly held) and
   `unknown_submit_fill_unattributed_in_flight` (held on a fill in hand). Also
   `unattributed_fill_evidence_evicted` means one instrument has had 16+ unattributable fills —
   abnormal in itself; reconcile that strike by hand.
3. **The chain spot's age** — it is now the system's **only** ATM input. Past 60 s the ticker dims
   and shows "stale"; past 90 s the futures basis is refused too (`future_atm_basis_stale`). Read
   `chain_health` from `/api/state` (there is no UI panel yet) for `spot_age_s` and
   `refresh_failures`. `option_chain_refresh_failing_using_feed` now names a specific `reason`:
   `expiry_unknown` is our resolver, `expiry_mismatch` is the broker's payload, `band_incomplete`
   with `missing_ce`/`missing_pe` is degraded-but-working, `no_atm` is an ordinary cold start.

Entries stalling with `coverage_blocks` climbing but **no** `refresh_failures` /
`band_drift_fallbacks` means the band is genuinely thin, not broken.
