# AD — Deployment & operations (operator manual)

Everything needed to ship Teopard to the VPS, verify it, and put it back the way it was.
First-time provisioning lives in [`vps_setup.md`](./vps_setup.md); this file assumes the box
already exists and runs the three services.

> **Model in one line:** the frontend is built **locally** and only the finished
> `miniapp/.output` is uploaded; the backend is plain Python source with no build step.
> The VPS (1 vCPU / 1 GB) never runs `vite build`.

> **First time on a fresh box?** You create the droplet by hand in the provider panel, then run
> **one command** from this machine:
> `./scripts/provision.sh manual --ip <IP> [--domain …] [--email …] [--env-file .env.local]`.
> It provisions everything and finishes with `./scripts/deploy.sh all`. Full description:
> [`vps_setup.md` → One command](./vps_setup.md#one-command-recommended). Everything in *this*
> file assumes the box already exists and the three services already run.

---

## 1. What runs where

```
                        Telegram WebView (HTTPS)
                                  │
                                  ▼
                    ┌─────────────────────────────┐
        :443/:80    │  nginx  (systemd: nginx)    │  TLS, HSTS, CSP frame-ancestors,
                    │  ops/teopard-miniapp.nginx  │  dotfile/DB deny, rate limits
                    └───────┬─────────────┬───────┘
                location /  │             │  location /api/
                            ▼             ▼
             127.0.0.1:3000             127.0.0.1:8787
        ┌──────────────────────┐   ┌──────────────────────────────┐
        │ teopard-bot-ui       │   │ teopard-bot                  │
        │ bun .output/server   │   │ bot.py + .venv               │
        │ /opt/teopard-bot-ui  │   │ /opt/teopard_bot             │
        │ (nitro + assets)     │   │ (Telegram poller            │
        └──────────────────────┘   │  + HTTP API + autoscan)      │
                                   └──────────────┬───────────────┘
                                                  ▼
                                       /data/bot.db   /etc/teopard_bot/data_encryption_key
```

**The API is not a separate service.** `api/server.py` runs inside the bot process:
`bot.py::main()` calls `start_miniapp_server()` before `run_polling()`. So
`systemctl restart teopard-bot` briefly drops `/api/` too, and a crash there takes the
Mini App's data with it (the UI shell stays up, the tables go empty).

| Component | systemd unit | Listener | Code / artifacts | Runtime |
|---|---|---|---|---|
| Bot + API | `teopard-bot` | `127.0.0.1:8787` (`MINIAPP_PORT`) | `/opt/teopard_bot` ← repo root | Python 3.12 `.venv`, entry `bot.py` |
| Mini App UI | `teopard-bot-ui` | `127.0.0.1:3000` | `/opt/teopard-bot-ui/.output` ← `miniapp/.output` | bun (`node-server` nitro preset) |
| Reverse proxy | `nginx` | `:80`, `:443` | `ops/teopard-miniapp.nginx` | nginx |
| State | — | — | `/data/bot.db` (+ `-wal`/`-shm`) | SQLite |
| Secrets | — | — | `/opt/teopard_bot/.env`, `/etc/teopard_bot/data_encryption_key` | — |

Only **22, 80, 443** are open. 3000 and 8787 must stay on loopback — they have no TLS and
the API trusts `X-Real-IP` from nginx.

### Directories

| Path | Owner / mode | Contents |
|---|---|---|
| `/opt/teopard_bot` | `teopard:teopard` 750 dirs / 640 files | backend source, `.venv`, `.env` (600) |
| `/opt/teopard-bot-ui` | `teopard:teopard` 750 | `.output` (current), `.output.prev` (rollback copy) |
| `/data` | `teopard:teopard` 750 | `bot.db` 600 — the only state worth backing up |
| `/etc/teopard_bot` | `root:teopard` 750 | `data_encryption_key` 640 |
| `/var/www/html` | root | ACME challenge webroot |

---

## 2. nginx map (`ops/teopard-miniapp.nginx`)

| Location | Upstream | Purpose / expected code |
|---|---|---|
| `/` | `127.0.0.1:3000` | UI shell, SSR HTML, `/assets/*` → **200** |
| `/api/` | `127.0.0.1:8787` | bot API. Unauthenticated `/api/market` → **401** |
| `/.well-known/acme-challenge/` | static, `^~` | certbot renewal must never be denied |
| `~ /\.(?!well-known)` | — | `.env`, `.git/…` → **403** (both `:80` and `:443`) |
| `~* \.(?:env\|db\|sqlite\|sqlite3\|bak\|old\|swp\|log\|pem\|key\|crt\|ini)$` | — | secrets/state by extension → **403** (`:443`; `:80` 301-redirects to `:443` first) |
| `= /healthz` | `127.0.0.1:3000` | see gotcha below |

Why it is shaped this way:

* **No `X-Frame-Options`.** The Mini App lives *inside* a Telegram iframe; framing is
  restricted with `Content-Security-Policy: frame-ancestors https://*.telegram.org …`
  instead. Re-adding `X-Frame-Options` breaks the app in Telegram.
* **HSTS only on the 443 block** — sending it over plain HTTP is meaningless.
* `proxy_hide_header Server` hides `BaseHTTP/0.6 Python/3.11` from `api/server.py`.
* Rate limits: `teopard_general` 30 r/s per IP, `limit_conn` 20 per IP, `429` on overflow.

**Gotcha:** `location = /healthz` proxies to **3000** (the UI), not to the API's own
`/healthz`. It is not a meaningful health probe. Use `/` (UI) and `/api/market` →
401 (API) for checks, as the `deploy.sh check` verb does. If you want a real API probe,
point that location at `127.0.0.1:8787`.

Verify what nginx *actually* loaded (never trust the file on disk):

```bash
sudo nginx -t
sudo nginx -T | grep -n -A6 'location /api/'
sudo systemctl is-active nginx
```

---

## 3. Local build workflow (frontend)

`miniapp/` **is the source of truth**. `new_ui/` is retired; do not build or copy it.

```bash
cd miniapp
npm i
npm run build          # vite + TanStack Start → .output  (nitro preset: node-server)
```

`miniapp/.output` contains:

```
.output/
├── nitro.json                 # preset node-server, serverEntry server/index.mjs
├── public/
│   ├── assets/index-<hash>.js # the app entry bundle (content hash)
│   ├── assets/*-<hash>.js|css # route chunks, styles
│   └── favicon.ico, robots.txt
└── server/
    ├── index.mjs              # node/bun server + CLIENT MANIFEST (hashed asset map)
    ├── _ssr/, _chunks/, _libs/
    └── _tanstack-start-manifest_v-*.mjs
```

Why never on the VPS: `vite build` wants ~1–1.5 GB RSS. On the 1 GB box it either OOMs or
swap-thrashes long enough that the bot looks hung. Building locally also means the artifact
you smoke-tested is byte-for-byte the artifact that ships.

Smoke the artifact **before** uploading if you want to see the UI:

```bash
cd miniapp && bun .output/server/index.mjs      # http://127.0.0.1:3000/
```

The browser gets whatever `server/index.mjs` says, so the entry bundle name in the client
manifest **must** exist in `public/assets/`. That is the whole asset-hash contract, and
`deploy.sh fe` aborts when it is broken (§6, failure mode B).

---

## 4. `scripts/deploy.sh`

```bash
./scripts/deploy.sh [be|fe|all|check] [--dry-run]
```

| Verb | What it does |
|---|---|
| `be` | `tar` the backend paths → `scp` → extract into `$BE_DIR` → fix ownership → restart `$SERVICE_BE` → `journalctl -n 30`, grep for a traceback (**warns, does not fail**). |
| `fe` | `cd miniapp && npm i && npm run build` (**fails the run** if the build fails) → assert entry asset-hash consistency → `tar .output` → `scp` → keep the old tree as `.output.prev` → `rm -rf $FE_DIR/.output` → extract → restart `$SERVICE_FE` → `curl http://127.0.0.1:3000/` and the referenced `index-<hash>.js` on the box. |
| `all` | `be` → `fe` → `check` (backend first: the new API is live before the new UI polls it). |
| `check` | Read-only. Prints a PASS/FAIL table (§5) and exits non-zero if any row failed. |
| *(no verb)* | Defaults to `check` — a bare run never deploys. |

`--dry-run` prints every command (including the full remote script) and changes nothing.

### Configuration

Environment variables, or a `.deploy.env` file at the repo root (`KEY=value`, `#` comments).
**Shell environment wins over the file.**

| Variable | Default | Meaning |
|---|---|---|
| `VPS_HOST` | `174.138.24.111` | IP or hostname of the box |
| `VPS_USER` | `root` | ssh user (this setup deploys as root today) |
| `SSH_KEY` | `~/.ssh/teopard_do` (if present, else ssh agent/config) | path to the private key |
| `SSH_PORT` | `22` | sshd port |
| `BE_DIR` | `/opt/teopard_bot` | backend root on the VPS |
| `FE_DIR` | `/opt/teopard-bot-ui` | UI root on the VPS (holds `.output`) |
| `SERVICE_BE` | `teopard-bot` | backend unit |
| `SERVICE_FE` | `teopard-bot-ui` | UI unit |
| `DOMAIN` | `<VPS_HOST-with-dashes>.nip.io` (or `/etc/teopard/provision.json`) | public HTTPS host, e.g. `174-138-24-111.nip.io` |
| `APP_USER` | `teopard` | owner for the uploaded trees |
| `BE_PORT` | `8787` | documented API loopback port (nginx `/api/` target) |
| `FE_PORT` | `3000` | UI loopback port (curl target after `fe`) |
| `INSTALL_BE_DEPS` | `0` | `1` → run `.venv/bin/pip install -r requirements.txt` remotely |
| `BE_PATHS` | `bot.py requirements.txt api core credentials execution scheduler storage streams trading prompts ops systemd scripts` | include list for the `be` archive |

`.deploy.env` (git-ignored — add it yourself):

```bash
VPS_HOST=203.0.113.10
VPS_USER=root
SSH_KEY=~/.ssh/teopard_do
DOMAIN=teopard.example.com
```

### Guarantees and non-goals

* **Never touches secrets.** The archives are built from an explicit include list, then
  every member is re-checked: any `.env*`, `*.db`, `*.pem`, `*.key` member aborts the run
  before a single byte is uploaded. `.env` is never read, printed or scp'd.
* **Never builds on the VPS.** `fe` builds locally; the box only untars and restarts.
* **Never commits or pushes by default.** Both `scripts/deploy.sh` and the Windows one-click
  launcher `deploy_vps.bat` (`scripts/deploy_vps.py`, default verb `all` = `be` → `fe` → `check`)
  leave git alone unless `--push` is explicitly passed, and leave VPS `.env` untouched unless
  `--sync-env` is explicitly passed.
* Uploaded archives land in `/tmp/teopard-{be,fe}-<stamp>.tgz` and are deleted on the box
  immediately after extraction.

---

## 5. Smoke checklist

Same rows as `./scripts/deploy.sh check` (needs `DOMAIN` + `VPS_HOST`).

| # | Check | Command | Expected |
|---|---|---|---|
| 1 | UI shell | `curl -s -o /dev/null -w '%{http_code}' https://$DOMAIN/` | `200` |
| 2 | Spot route | `curl -s -o /dev/null -w '%{http_code}' https://$DOMAIN/spot` | `200` |
| 3 | API reachable & auth-gated | `curl -s -o /dev/null -w '%{http_code}' "https://$DOMAIN/api/market?market=futures"` | `401` |
| 4 | `.env` not downloadable | `curl -s -o /dev/null -w '%{http_code}' https://$DOMAIN/.env` | `403` |
| 5 | Entry bundle matches served HTML | asset name from `/`, then `curl -o /dev/null -w '%{http_code}' "https://$DOMAIN<asset>"` | `200` |
| 6 | `teopard-bot` active | `ssh … systemctl is-active teopard-bot` | `active` |
| 7 | `teopard-bot-ui` active | `ssh … systemctl is-active teopard-bot-ui` | `active` |
| 8 | `nginx` active | `ssh … systemctl is-active nginx` | `active` |

What a deviation means:

* `1`/`2` not 200 → UI service down or nitro failed to boot: `journalctl -u teopard-bot-ui -n 50`.
* `3` → `404`/`200`: nginx `/api/` points at the wrong port (failure mode **A**).
  `500`: the bot process answered but the handler raised — see `journalctl -u teopard-bot`.
* `4` → `200`: someone removed the dotfile deny rule. Fix immediately — that is `.env`.
* `5` → `404`: asset-hash mismatch (failure mode **B**).
* `6` → `failed`/`activating`: `journalctl -u teopard-bot -n 100`, usually a bad `.env`
  value or a missing encryption key file.

Manual one-liner for all HTTP rows:

```bash
for p in / /spot "/api/market?market=futures" /.env; do
  printf '%-35s %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code}' "https://$DOMAIN$p")"
done
```

---

## 6. The two documented failure modes

### A. nginx `/api/` proxying the UI port → 404 / empty data

**Symptom.** The app loads, tabs render, every table/card stays empty or shows a network
error. `/api/market` returns **404** (or an HTML page / 200 with the SPA shell) instead of
**401**. `teopard-bot` may be perfectly healthy.

**Cause.** `location /api/ { proxy_pass http://127.0.0.1:3000; }` — the UI port. nitro has no
`/api/*` routes, so the request never reaches the bot.

**Diagnose.**

```bash
curl -s -o /dev/null -w '%{http_code}\n' "https://$DOMAIN/api/market?market=futures"   # want 401
sudo nginx -T | grep -A8 'location /api/'
sudo ss -ltnp | grep -E ':(3000|8787)\b'
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/api/market?market=futures  # 401 = API fine
```

**Fix.**

```bash
cd ~/teopard_bot                                   # repo checkout on the box (or edit locally and scp)
sudo sed -i 's#proxy_pass http://127.0.0.1:3000;#proxy_pass http://127.0.0.1:8787;#' \
  /etc/nginx/sites-available/teopard-miniapp
sudo nginx -t && sudo systemctl reload nginx
# re-check: /api/market must answer 401 again
```

Keep `ops/teopard-miniapp.nginx` in the repo as the source of truth and re-install the file
rather than hand-editing the live one twice.

### B. Asset-hash mismatch → blank Mini App

**Symptom.** White/blank app, no JS error in the Telegram WebView (or `net::ERR_ABORTED`).
DevTools shows `/assets/index-<hashA>.js` → **404** while `/assets/index-<hashB>.js` exists.

**Cause.** The serverside HTML references the entry bundle recorded in the client manifest,
but `.output/public/assets/` holds a *different* hash — typically a partial upload, a
`.output` copied from another checkout, or `public/` overwritten without rebuilding.

**Diagnose.**

```bash
ASSET=$(curl -s https://$DOMAIN/ | grep -oE '/assets/index-[A-Za-z0-9_-]+\.js' | head -1)
echo "$ASSET"
curl -s -o /dev/null -w '%{http_code}\n' "https://$DOMAIN$ASSET"       # want 200
ssh root@$VPS_HOST "ls -1 /opt/teopard-bot-ui/.output/public/assets | grep '^index-.*\.js$'"
ssh root@$VPS_HOST "grep -rhoE '/assets/index-[A-Za-z0-9_.-]+\.js' /opt/teopard-bot-ui/.output/server | sort -u"
```

The last two lines must show the **same** name.

**Fix.**

```bash
./scripts/deploy.sh fe          # rebuilds locally, asserts the hash, then uploads
# or, immediately, from the box:
sudo -u teopard bash -c 'cd /opt/teopard-bot-ui && rm -rf .output && cp -a .output.prev .output'
sudo systemctl restart teopard-bot-ui
```

`deploy.sh fe` now refuses to upload a mismatched build (local assertion) and re-checks the
served asset on the box after restart, so the failure is caught before a user sees it.

---

## 7. Rollback

### Frontend

`fe` keeps exactly one previous generation: `/opt/teopard-bot-ui/.output.prev`.

```bash
ssh root@$VPS_HOST
cd /opt/teopard-bot-ui
mv .output .output.broken           # keep the evidence
mv .output.prev .output
systemctl restart teopard-bot-ui
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/     # 200
```

Then fix the build locally and `./scripts/deploy.sh fe` again. Never build on the box.

### Backend

The backend is source, so git is the rollback: revert and re-upload.

```bash
git checkout <last-good-tag-or-commit> -- .
./scripts/deploy.sh be
# or: git revert <bad-commit> && ./scripts/deploy.sh be
```

Tag every deploy you intend to be able to return to:

```bash
git tag -a deploy-$(date +%Y%m%d-%H%M) -m "deployed to VPS"
git push --tags        # your call — deploy.sh never pushes
```

### Database

Take a backup before any risky backend change (the legacy `deploy_vps.py` does this
automatically; `deploy.sh be` does not, by design — it must stay source-only):

```bash
ssh root@$VPS_HOST "/opt/teopard_bot/.venv/bin/python -c '
import sqlite3, time
s=sqlite3.connect(\"file:/data/bot.db?mode=ro\", uri=True)
d=sqlite3.connect(\"/root/predeploy-\"+time.strftime(\"%Y%m%d-%H%M%S\")+\".db\")
s.backup(d); d.close(); s.close()'"
```

Restore = stop `teopard-bot`, put the file back at `/data/bot.db` (owner `teopard`, mode
600), remove stale `bot.db-wal`/`bot.db-shm`, start the unit.

---

## 8. Secrets — where they live, what must never be committed

`.env` on the VPS is small on purpose. Exactly **seven** names carry a value there:

| Name | Where it comes from |
|---|---|
| `BOT_TOKEN` | @BotFather (Telegram) |
| `OPENROUTER_API_KEY` | OpenRouter — the bot's own LLM key, not the user's |
| `ADMIN_USER_IDS` | comma-separated Telegram numeric ids |
| `DATA_ENCRYPTION_KEY_FILE` | `/etc/teopard_bot/data_encryption_key` |
| `DB_PATH` | `/data/bot.db` |
| `MINIAPP_PORT` | `8787` |
| `MINI_APP_URL` | `https://<DOMAIN>` |

Everything else in `.env.example` keeps its code default. `DATA_ENCRYPTION_KEY` (the inline
variant) stays blank — when `DATA_ENCRYPTION_KEY_FILE` is set, the file wins
(`credentials/key_store.py`).

> **Binance user API keys are not here and never will be.** They are per-user, not per-box:
> each user pastes their own key into the Mini App, which stores it Fernet-encrypted in
> `user_api_keys` inside `/data/bot.db`. Nothing in `.env`, in a deploy archive or in the
> provisioning scripts carries a Binance key — do not add one to any template or prompt.

| Secret | Location | Mode / owner | Notes |
|---|---|---|---|
| Bot token, OpenRouter key, admin ids | `/opt/teopard_bot/.env` | 600 `teopard` | loaded by `load_dotenv()`; also `EnvironmentFile=` in the unit |
| Data encryption key (Fernet) | `/etc/teopard_bot/data_encryption_key` | 640 `root:teopard` | path from `DATA_ENCRYPTION_KEY_FILE`; read at runtime |
| User Binance API keys | `bot.db` → `user_api_keys` | — | Fernet-encrypted with the key above, entered in the Mini App GUI |
| TLS private key | `/etc/letsencrypt/live/<domain>/` | root | never copy into the repo |

Rules:

* `.env` is git-ignored, **never committed, never printed, never uploaded** by `deploy.sh`.
  `.env.example` (repo root) is the committed template: names + comments, all secrets blank.
* No `.db`, `.pem`, `.key`, `.env.bak.*` in git. `.gitignore` covers `.env`, `*.db`,
  `.env.bak.*`, `miniapp/.output/`, `miniapp/node_modules/`, `.deploy.env`.
* Installing/rotating secrets is a **manual, on-box** step:

  ```bash
  sudo -u teopard vim /opt/teopard_bot/.env          # chmod 600 afterwards
  sudo install -o root -g teopard -m 640 /dev/stdin /etc/teopard_bot/data_encryption_key <<<"$KEY"
  sudo systemctl restart teopard-bot
  ```

* Rotating `DATA_ENCRYPTION_KEY` makes every stored user API key permanently undecryptable
  (`credentials/key_store.py` is fail-closed). If you must rotate, users re-enter their keys.
* `key_store.py` refuses a world-readable key file — keep it 640/600.

---

## 9. Routine operations

```bash
# the three units
systemctl status teopard-bot teopard-bot-ui nginx --no-pager

# tail logs
journalctl -u teopard-bot -n 100 --no-pager -f
journalctl -u teopard-bot-ui -n 100 --no-pager -f

# disk (SQLite + WAL grows; 1 GB boxes die on this first)
df -h / /data ; du -sh /data/bot.db*

# disk pressure from the DB: checkpoint
sqlite3 /data/bot.db 'PRAGMA wal_checkpoint(TRUNCATE);'

# verify a deploy end-to-end
DOMAIN=your.domain VPS_HOST=1.2.3.4 ./scripts/deploy.sh check
```

Restart order after a reboot or a manual intervention:
`teopard-bot` (API) → `teopard-bot-ui` → `nginx`. All three are `enabled`, so a normal boot
handles it; check with `systemctl is-active`.

## 10. Related documents

* [`vps_setup.md`](./vps_setup.md) — first-time provisioning (Ubuntu 22.04/24.04, DO & VN providers).
  Its **"One command"** section covers `./scripts/provision.sh manual --ip <IP>`, which automates
  everything in this file's §1 and finishes with `./scripts/deploy.sh all`.
* [`bot_entrypoint.md`](./bot_entrypoint.md) — what `bot.py` does at boot.
* [`api_server.md`](./api_server.md) — the HTTP API behind `/api/`.
* `ops/teopard-miniapp.nginx`, `ops/99-teopard-sshd-hardening.conf`, `ops/migrate_agent_state.py`,
  `systemd/teopard-bot.service`, `systemd/teopard-bot-ui.service`, `.env.example`,
  `scripts/deploy.sh`, `deploy_vps.bat` / `scripts/deploy_vps.bat` (`scripts/deploy_vps.py`),
  `scripts/provision.sh`, `scripts/bootstrap_vps.sh`, `scripts/lib/common.sh`
  (and dev helpers `scripts/replay_gates.py`, `scripts/set_model.py`) — the deployed artifacts and
  operator/dev tooling.
