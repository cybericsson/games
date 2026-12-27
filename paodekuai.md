# Pao De Kuai (跑得快 — "Who Runs Faster") — Technical, Multiplayer & Security Guide

Complete technical documentation for the 2-deck (108-card) **Pao De Kuai** card game implementation, covering game rules, client/server architecture, Home LAN setup, router port forwarding, password gate internals, and defense-in-depth hardening for public internet deployment.

---

## 1. Project Files & Architecture Overview

| File | Role |
| --- | --- |
| [`./run_fast_card_game.html`](./run_fast_card_game.html) | Single-file responsive web client with full game UI, drag-to-select 27-card hand, combination validator/hint engine, Web Audio synthesizer (pentatonic BGM + card/bomb/straight-flush/win/lose SFX), LAN lobby, and standalone offline fallback (`file://`). |
| [`./run_fast_lan_server.py`](./run_fast_lan_server.py) | Zero-dependency Python 3 standard-library multiplayer server (`ThreadingHTTPServer` + Server-Sent Events + JSON REST API), authoritative 108-card game engine, server-side tactical AI, password login gate (`/login`), and brute-force/DoS protection. |

### How Multiplayer Synchronization & Card Privacy Work
1. **Server-Authoritative State**: [`./run_fast_lan_server.py`](./run_fast_lan_server.py) shuffles the 108-card shoe, validates every play and pass on the server, runs AI turns on background daemon threads, and computes end-of-round scores.
2. **Strict Hand Privacy**: Each browser tab generates an independent player token (`sessionStorage['pdk_player_token']`) and subscribes to `GET /api/events?token=<token>&room=<room>` via **Server-Sent Events (`EventSource`)**. The server filters every outgoing snapshot through `build_state_for(token)` so **each client only ever receives its own hand cards** (`yourHand`) and only sees `cardCount` and table plays for other seats.
3. **Perspective Seat Rotation**: Regardless of whether you sit in Seat 1 (South), Seat 2 (East), Seat 3 (North), or Seat 4 (West), the client maps `relPos = (absSeat - yourSeat + 4) % 4` so **your seat always renders at the bottom of your screen** and turns progress counter-clockwise (`Bottom → Right → Top → Left`).
4. **Flexible Player Counts (With or Without AI)**:
   - Supports **2, 3, or 4 active seats** (27 cards dealt per active seat).
   - **Humans Only (No AI)**: Unoccupied seats are skipped automatically in turn rotation and trick pass counting (`needed_passes = len(active_seats) - 1`).
   - **Humans + AI**: Any empty seat can be toggled to an AI bot (`AI Nan`, `AI Zhang`, `AI Li`, `AI Wu`) individually or with the one-click **Fill Empty Seats with AI** button.

---

## 2. Quick Start & Running Modes

### A. Default Persistent Salted-Hash Password Mode (`.pdk_auth.json`)
The server loads its access credential from a gitignored, owner-only (`chmod 600`) local file `.pdk_auth.json` containing **only** a random 16-byte cryptographic salt and a **310,000-iteration `PBKDF2-HMAC-SHA256` one-way hash** (never the plaintext password).

To start the server using the stored hash in `.pdk_auth.json`:

```bash
python3 run_fast_lan_server.py --port 8765
```

To change or rotate the stored password hash at any time (prompts invisibly without saving plaintext to disk or shell history):

```bash
python3 run_fast_lan_server.py --set-password
```

*(If `.pdk_auth.json` does not exist and `PDK_PASSWORD` is not set, the server automatically generates a fresh 5-word Diceware-style memorable passphrase on startup and prints it in your terminal.)*

### B. One-Time Runtime Override via Environment Variable
You can temporarily override `.pdk_auth.json` for a single run via `PDK_PASSWORD`:

```bash
PDK_PASSWORD="your-custom-passphrase" python3 run_fast_lan_server.py --port 8765
```

### C. Trusted Home-LAN-Only Mode (No Password Prompt)
If you are only playing inside a trusted private home Wi-Fi network without port forwarding:

```bash
python3 run_fast_lan_server.py --port 8765 --no-auth
```

### D. Behind an HTTPS Reverse Proxy or Cloudflare Tunnel
Bind Python strictly to loopback (`127.0.0.1`) so only your local reverse proxy/tunnel can reach it, and enable `--trust-proxy` so client IPs from `CF-Connecting-IP` / `X-Forwarded-For` are used for brute-force rate limiting:

```bash
PDK_PASSWORD="your-five-word-passphrase-here" python3 run_fast_lan_server.py --host 127.0.0.1 --port 8765 --trust-proxy
```

### E. Standalone Offline Solo Mode
Double-clicking [`./run_fast_card_game.html`](./run_fast_card_game.html) directly from Finder/Explorer (`file://`) automatically boots into **Offline Solo vs 3 AI** with no server required.

---

## 3. Game Rules, Combinations & Bomb Hierarchy

### Deck & Ranking
- **Deck**: 2 standard 54-card decks (**108 cards** total, including 2 Small Jokers `SJ` and 2 Big Jokers `BJ`).
- **Deal**: **27 cards** per active player (`2–4` players). Round 1 starts with a player holding `3♦`; subsequent rounds start with the previous round's winner.
- **Card Rank (Low → High)**:
  `3 < 4 < 5 < 6 < 7 < 8 < 9 < 10 < J < Q < K < A < 2 < Small Joker (SJ) < Big Joker (BJ)`
  *(Note: `2` and Jokers cannot be part of Straights, Straight Flushes, Consecutive Pairs, or Airplanes.)*

### Standard Combinations
A standard play can only be beaten by a play of the **exact same type and card count** with a higher primary rank (or by any Bomb / Straight Flush):

| Combination | Description | Example |
| --- | --- | --- |
| **Single** | Any 1 card | `A♠` |
| **Pair (Double)** | 2 cards of identical rank (including `SJ+SJ` or `BJ+BJ`) | `10♥ 10♣` |
| **Triple** | 3 cards of identical rank | `Q♠ Q♥ Q♦` |
| **Triple + Single** | 3 of a kind + any 1 kicker (4 cards; ranked by triple) | `9♠ 9♥ 9♣ + 4♦` |
| **Full House (Triple + Double)** | 3 of a kind + any pair (5 cards; ranked by triple) | `K♠ K♥ K♦ + 6♣ 6♦` |
| **Straight** | 5 to 12 consecutive single ranks (`3` through `A`, mixed suits) | `7♠ 8♥ 9♦ 10♣ J♠` |
| **Consecutive Pairs** | 2+ consecutive pairs (`3` through `A`) | `88-99` or `55-66-77` |
| **Airplane** | 2+ consecutive triples (`3` through `A`), pure or with `k` single wings or `k` pair wings | `777-888` or `777-888 + 44 + 99` |

### Bomb & Straight Flush Power Hierarchy (Low → High)
Bombs beat **all** standard combinations and lower-tier bombs:
1. **4-of-a-Kind Bomb** (`bombPower = 400 + rank`, e.g. `8-8-8-8`)
2. **5-of-a-Kind Bomb** (`bombPower = 500 + rank`, e.g. `8-8-8-8-8`)
3. **5-Card Straight Flush** (`bombPower = 550 + highRank`, 5 consecutive cards of the **exact same suit**, `3–A`)
4. **6-of-a-Kind Bomb** (`600 + rank`) < **6-Card Straight Flush** (`650 + highRank`) < **7-of-a-Kind Bomb** (`700 + rank`) < **7+ Card Straight Flush** (`750 + (L-7)*80 + highRank`) < **8-of-a-Kind Bomb** (`950 + rank`)
5. **Four-Joker Bomb / 天王炸** (`bombPower = 1000`, `SJ + SJ + BJ + BJ` — unbeatable)

### Scoring
- When a player sheds their final card, each opponent loses **1 point per remaining card** (players down to **1 card** left suffer **0 penalty**; players **shut out** with all 27 cards unplayed pay **2× double penalty**). The round winner gains the sum of all opponents' penalties.

---

## 4. Built-In Security Architecture (`SecurityManager`)

### Why Salted One-Way Hashing (`PBKDF2-HMAC-SHA256`) Is Used Instead of Reversible Encryption
If a server used reversible two-way encryption (such as AES) on a password, it would also have to store the decryption key on the same machine—meaning anyone who read the server files could decrypt the password back to plaintext. Instead, [`./run_fast_lan_server.py`](./run_fast_lan_server.py) uses **one-way salted cryptographic key derivation (`PBKDF2-HMAC-SHA256`, 310,000 iterations)**:
1. **At setup (`save_hashed_password_file`)**: Generates a unique 16-byte random salt via `secrets.token_bytes(16)`, computes `PBKDF2-HMAC-SHA256(password, salt, 310000)`, and writes **only** `salt_hex`, `iterations`, and `hash_hex` to `.pdk_auth.json` (`0600` permissions, excluded via [`.gitignore`](./.gitignore)). The plaintext password is never written to disk or source code.
2. **At login (`verify_password`)**: Takes the user's submitted password, runs the exact same `PBKDF2-HMAC-SHA256(user_input, stored_salt, 310000)` derivation, and compares the resulting 32-byte digest against `stored_hash` in constant time using `hmac.compare_digest`.
3. **Passphrase strength tip**: While the 5-attempt / 15-minute IP lockout blocks *online* guessing over HTTP, if you expose the server publicly on the internet, consider rotating to a longer 4–5 word passphrase (`python3 run_fast_lan_server.py --set-password`) so that even an *offline* attacker who somehow stole `.pdk_auth.json` could not crack the hash with dictionary + leetspeak rules.

### Application-Layer Defenses Implemented in [`./run_fast_lan_server.py`](./run_fast_lan_server.py)
1. **PBKDF2-HMAC-SHA256 + Constant-Time Verification**:
   - Plaintext passwords are never stored. `.pdk_auth.json` stores a 16-byte cryptographic salt and a 256-bit derived key (`310,000` SHA-256 iterations, matching OWASP guidelines).
   - Login verification runs PBKDF2 outside the thread lock (so legitimate gameplay isn't blocked) and compares digests with `hmac.compare_digest` to eliminate timing side channels.
2. **Brute-Force Rate Limiter & IP Lockout**:
   - Progressive exponential delay (`0.35s → 0.7s → 1.4s → 2.5s`) after failed tries.
   - **5 failed attempts within 10 minutes** locks out the offending IP for **15 minutes** (`HTTP 429 Too Many Requests` with `Retry-After` header)—even a correct password from that IP is rejected until lockout expiry.
   - The failed-IP tracking dictionary is capped at `4,096` entries (FIFO eviction) so spoofed/distributed floods cannot exhaust server RAM.
3. **Anti-Spoofing Proxy Handling**:
   - `X-Forwarded-For` and `CF-Connecting-IP` headers are **ignored by default** so external attackers cannot send fake `X-Forwarded-For` headers to bypass IP lockouts. They are trusted only when `--trust-proxy` is enabled **and** the TCP peer is `127.0.0.1` / `::1`.
4. **Hardened Session Cookies & CSRF Protection**:
   - Authenticated users receive a 256-bit random session ID (`secrets.token_urlsafe(32)`) in `Set-Cookie: pdk_session=...; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200` (plus `; Secure` automatically when served behind HTTPS).
   - `HttpOnly` prevents any XSS script from reading the cookie; `SameSite=Strict` + `Sec-Fetch-Site: cross-site` rejection blocks Cross-Site Request Forgery (CSRF).
   - Clicking **🔒 Lock** (`POST /api/logout`) immediately deletes the session server-side and clears the cookie.
5. **DoS, Traversal & Browser Header Hardening**:
   - **Slowloris mitigation**: Unauthenticated TCP sockets enforce a `20.0s` timeout.
   - **Payload cap**: Requests with `Content-Length > 8192` bytes are rejected immediately with `HTTP 413`.
   - **API & SSE limits**: Capped at `120` API actions/minute per IP, `8` concurrent SSE streams per IP (`64` global), and `32` rooms max.
   - **Zero path traversal**: Static files are served strictly from an exact route allowlist (`/`, `/run_fast_card_game.html`, `/blackjack.html`), never by joining arbitrary URL paths to the filesystem.
   - **Security headers**: Sends `Content-Security-Policy` (`frame-ancestors 'none'`, `default-src 'self'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cross-Origin-Opener-Policy: same-origin`.

### Security & Intrusion Audit Logging (`security_audit.log`)
`SecurityAuditLogger` records every authentication event and suspicious probe to `security_audit.log` (customizable via `--audit-log <path>`, created with owner-only `0600` permissions and excluded from Git via [`.gitignore`](./.gitignore)):

- **Events recorded**:
  - `SERVER_START`: Host, port, and auth status when the server boots.
  - `LOGIN_SUCCESS`: Client IP, prior failed attempts, and sanitized `User-Agent`.
  - `LOGIN_FAILED`: Client IP, attempt count (`1/5`..`4/5`), remaining retries, and `User-Agent` (**submitted password strings are never logged**, preventing accidental leakage if a legitimate user mistypes their password).
  - `IP_LOCKOUT_TRIGGERED`: Logged when an IP hits 5 failed attempts and receives a 15-minute ban.
  - `LOGIN_BLOCKED_LOCKOUT`: Logged whenever a banned IP continues hammering `/api/login` during lockout.
  - `LOGOUT`: Logged when an authenticated session clicks **🔒 Lock**.
  - `SCANNER_PROBE` / `UNAUTH_API_POST` / `CSRF_CROSS_SITE_BLOCKED` / `PAYLOAD_TOO_LARGE` / `API_RATE_LIMIT_EXCEEDED` / `SSE_LIMIT_EXCEEDED`: Tracks automated vulnerability scanners (e.g., probing `/.env`, `/wp-admin`), cross-site POST attempts, oversized payloads, and flood attacks.
- **Anti-DoS & Anti-Injection Protections on the Log File**:
  - **Size-capped rotation**: Uses `RotatingFileHandler` (`5 MB` per file × `3` backups = `20 MB` maximum disk footprint) so a botnet flood can never fill up your hard drive.
  - **Log/Terminal injection sanitization**: Strips control characters, newlines (`\r`, `\n`), quotes, and ANSI escape sequences (`\x1b...`) from `User-Agent` and URL paths so viewing logs in a terminal is safe.
- **Monitoring live login & hacking activity**:
  ```bash
  tail -f security_audit.log
  ```
- **Language toggle**: The login gate has an **English / 中文** toggle (persisted via `localStorage`), and the game page has a **中文 / EN** button in the top bar that switches all UI text, combo labels, the instruction manual, and emotes between English and Mandarin Chinese.

---

## 5. Step-by-Step Guide: Exposing via Router Port Forwarding

> **Security Warning:** Do **not** expose raw unencrypted `http://` over port forwarding to the public internet without adding HTTPS (Section 6.1 or 6.2), because plain HTTP transmits passwords and session cookies in cleartext over public networks.

1. **Assign a DHCP Static IP Reservation on Your Router**
   - Open your router admin panel (typically `http://192.168.0.1` or `http://192.168.1.1`).
   - Go to **LAN Setup / DHCP Reservation** and bind your host computer's MAC address to its local LAN IP (e.g., `192.168.0.219`) so the local IP never changes after rebooting.
2. **Check for ISP CGNAT**
   - Compare the **WAN / Internet IPv4 address** shown inside your router admin panel with the public IP shown by `curl ifconfig.me`.
   - If they **match**, you have a true public IPv4 address and port forwarding will work.
   - If your router's WAN IP is in `100.64.0.0/10` (`100.64.x.x` – `100.127.x.x`) or `10.x.x.x`, your ISP uses **CGNAT**, which blocks inbound port forwarding—skip straight to **Cloudflare Tunnel** or **Tailscale** in Section 6.2.
3. **Set Up Dynamic DNS (Optional but Recommended)**
   - Register a free hostname (e.g., `yourtable.duckdns.org` on DuckDNS) pointing to your public IP so friends get a memorable URL and automatic Let's Encrypt HTTPS certificates.
4. **Forward TCP Traffic on Your Router**
   - Best practice (with Caddy HTTPS reverse proxy on your host): forward external **TCP `443`** (and `80` for certificate renewal) → internal IP `192.168.0.219` ports `443` / `80`, while Python listens only on `127.0.0.1:8765`.
   - Direct testing fallback (LAN/temporary test): forward external **TCP `<chosen-port>`** → `192.168.0.219:8765`.
5. **Check Host OS Firewall**
   - On macOS (**System Settings → Network → Firewall → Options**), ensure your reverse proxy (`caddy`) or `python3` is permitted to receive incoming connections.

---

## 6. Production Hardening Against Cyber Attacks (Defense-in-Depth)

### 6.1 Encrypt Traffic with an HTTPS Reverse Proxy (Caddy or Nginx)
Python's standard-library `http.server` is great as an internal application backend, while a memory-safe reverse proxy like **Caddy** handles TLS 1.3 encryption, HTTP/2, header sanitization, and malformed-packet attacks at the edge.

1. Run the game server bound **only** to localhost:
   ```bash
   PDK_PASSWORD="maple-river-golden-lantern-panda-428" \
     python3 run_fast_lan_server.py --host 127.0.0.1 --port 8765 --trust-proxy
   ```
2. Install Caddy (`brew install caddy`) and create a `Caddyfile`:
   ```caddyfile
   yourtable.duckdns.org {
       reverse_proxy 127.0.0.1:8765 {
           flush_interval -1
       }
   }
   ```
   *(Note: `flush_interval -1` in Caddy—or `proxy_buffering off;` in Nginx—ensures Server-Sent Events stream immediately without buffering.)*

### 6.2 Zero-Open-Port Alternatives (Cloudflare Tunnel or Tailscale)
Opening a port on your home router exposes your home IP to continuous automated internet port scanners (Shodan, Censys, botnets). Two modern alternatives avoid opening **any** inbound router ports:

- **Option A — Tailscale / WireGuard (Best for Regular Friends & Family)**
  - Install Tailscale on your host Mac and invite friends to your free Tailnet (or share just that machine node).
  - Zero ports opened on your router; encrypted end-to-end with WireGuard; completely invisible to the public internet.
- **Option B — Cloudflare Tunnel + Cloudflare Zero Trust Access (Best for Browser-Only Guests)**
  - Run `cloudflared tunnel` pointing `https://cards.yourdomain.com` → `http://127.0.0.1:8765`.
  - Your home IP remains hidden behind Cloudflare's anycast network with free HTTPS and DDoS mitigation.
  - Enable **Cloudflare Access** on the hostname to require a one-time email PIN or Google login *at Cloudflare's edge* before a single packet ever reaches your home Mac—layered on top of the game's built-in `/login` password gate.

### 6.3 Edge & OS Brute-Force / Botnet Mitigation
- **Firewall-level IP Banning (`Fail2Ban` / `CrowdSec`)**: Configure Fail2Ban or Cloudflare WAF rate-limiting rules on `POST /api/login` (e.g., block IP at the firewall/edge after 5 `HTTP 401/429` responses) so abusive bots cannot even complete a TCP handshake.
- **Geo-Blocking / IP Allowlisting**: If all players are in the same country, adding a Cloudflare WAF country rule (e.g., block requests outside your country) eliminates the vast majority of automated credential-stuffing and vulnerability-scanner traffic.
- **Disable Router UPnP & Remote Admin**: In your router settings, ensure **UPnP** and **WAN Remote Management** are turned **OFF** so malware or external scanners cannot attack your router's admin login.

### 6.4 Host & Container Sandboxing
When exposing any self-hosted service to the internet, isolate the process so it cannot read personal files on your computer:
```bash
docker run --rm -it \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -e PDK_PASSWORD="maple-river-golden-lantern-panda-428" \
  -p 127.0.0.1:8765:8765 \
  -v "$(pwd)/run_fast_lan_server.py:/app/run_fast_lan_server.py:ro" \
  -v "$(pwd)/run_fast_card_game.html:/app/run_fast_card_game.html:ro" \
  -w /app python:3.12-alpine \
  python3 -u run_fast_lan_server.py --host 0.0.0.0 --port 8765 --trust-proxy
```

---

## 7. Server HTTP & API Endpoint Reference

| Method & Path | Auth Required | Purpose |
| --- | --- | --- |
| `GET /login` | Public | Renders the password access gate HTML page (redirects to `/` if already authenticated). |
| `POST /api/login` | Public (Rate-limited) | Accepts `{"password": "..."}`. Verifies PBKDF2 hash, enforces 5-try lockout, sets `HttpOnly; SameSite=Strict` session cookie. |
| `POST /api/logout` | Session Cookie | Revokes active session ID server-side and expires `pdk_session` cookie. |
| `GET /` or `/run_fast_card_game.html` | Session Cookie | Serves [`./run_fast_card_game.html`](./run_fast_card_game.html) (redirects `302` to `/login` if unauthenticated). |
| `GET /api/info` | Session Cookie | Returns detected `lanUrls` and `authEnabled` flag. |
| `GET /api/events?token=<t>&room=<r>` | Session Cookie | Server-Sent Events stream pushing real-time personalized room & table state (`15s` keepalive heartbeats). |
| `POST /api/action` | Session Cookie | Executes lobby and game actions: `join`, `take_seat`, `leave_seat`, `set_seat_mode`, `fill_ai`, `kick_seat`, `start_game`, `play`, `pass`, `next_round`, `return_lobby`, and `chat`. |
