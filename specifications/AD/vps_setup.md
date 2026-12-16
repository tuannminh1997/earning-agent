# AD — First-time VPS provisioning (Ubuntu 22.04 / 24.04)

From an empty instance to a working Teopard deployment: DigitalOcean or a Vietnamese
provider (OceanDigital, Vietnix, Tenten, …) — the steps are identical, only the control
panel differs (noted per step). For day-to-day shipping see
[`deployment.md`](./deployment.md).

Current production shape (for reference): 1 vCPU / 1 GB Ubuntu, deployed as `root`,
public HTTPS host `174-138-24-111.nip.io` (a `nip.io` wildcard name — no DNS zone needed),
backend `/opt/teopard_bot`, UI `/opt/teopard-bot-ui`, DB `/data/bot.db`.

---

## One command (recommended)

**Provider model:** you create the droplet **by hand** in the panel (OceanDigital, DigitalOcean,
Vietnix, … — Ubuntu 22.04/24.04 x64, a public IPv4, your ssh key or a root password you change),
then run **one command from the dev machine**. There is no provider API, no token, no terraform,
and no DNS work: the default hostname is `<ip-with-dashes>.nip.io`, which already resolves to the
box, so Let's Encrypt can issue a real certificate for it.

```bash
./scripts/provision.sh manual --ip 203.0.113.10
```

That is the whole first-time setup. It ends with the same PASS/FAIL smoke table as
`./scripts/deploy.sh check`.

### What it does, in order

| # | Step | Runs on |
|---|---|---|
| 1 | ssh preflight — `BatchMode=yes` (a password prompt is a failure, not a wait); `sudo -n true` when `--user` is not root | dev |
| 2 | reads `/etc/teopard/provision.json`; **refuses** if the box is stamped for a different domain (unless `--force`) | VPS |
| 3 | `git archive HEAD` → payload tarball, checked member-by-member for `.env*` / `*.db` / `*.pem` | dev |
| 4 | reads the three secrets (`--env-file`, or already-exported vars, or a hidden prompt) | dev |
| 5 | uploads `bootstrap_vps.sh` + `lib/common.sh` + the payload, stages the secrets in a 0600 file over **stdin**, runs the bootstrap, shreds the seed file | both |
| 6 | `./scripts/deploy.sh all` — backend source up, UI built here and uploaded, then the smoke table | dev |

Inside the bootstrap (steps 2–4 of the run above), in this order:

1. root + Ubuntu 22.04/24.04 + outbound HTTPS checks; `--domain` defaults to `<ip>.nip.io`
2. `apt` (python3.12 + venv + pip, nginx, certbot + its nginx plugin, git, curl, build-essential,
   ufw, rsync, sqlite3), **2 GB swap when RAM < 2 GB**, `ufw allow 22/80/443` (never enabled
   blind: if the current ssh session's port is not allowed it warns instead of locking you out)
3. bun from the official installer with `BUN_INSTALL=/usr/local` (npm fallback)
4. user `teopard` (system account, **locked**, shell `/bin/bash` so `sudo -u teopard bash` is
   usable for debugging — sshd has no key for it), then `/opt/teopard_bot`, `/opt/teopard-bot-ui`,
   `/data`, `/etc/teopard_bot` (750 root:teopard), `/etc/teopard`
5. the code: the uploaded tracked tree (preferred — exact commit, no git credentials on the box),
   else `git clone --branch <branch>`
6. `.venv` + `pip install -r requirements.txt`
7. the Fernet key → `/etc/teopard_bot/data_encryption_key`, **640 root:teopard**, generated on the
   box and never printed; a re-run keeps it (rotating it destroys every stored user API key)
8. `.env` from the repo's `.env.example`, mode 600 `teopard`
9. systemd units from `systemd/`, `daemon-reload`, enable both, start `teopard-bot`
   (`teopard-bot-ui` stays idle until `.output` exists)
10. `ops/teopard-miniapp.nginx` → `/etc/nginx/sites-available/teopard-miniapp` with the hard-coded
    host substituted for `--domain`; temporary HTTP-only vhost → `certbot --nginx` → real site →
    `nginx -t` → reload → `nginx -t` (order matters: the 443 block cannot load before the
    certificate exists)
11. optional UI build **on the box** — only with `--build-on-vps` (needs ≥ 2 GB + swap); the
    default is the local build + `deploy.sh fe`
12. `/etc/teopard/provision.json` stamp: commit sha, domain, provider, `provisioned_at`, versions

### Secrets: what goes in `.env` (names only)

`/opt/teopard_bot/.env` is 600 `teopard`. These are the names that carry a value on the VPS —
nothing else is required (everything else in `.env.example` keeps its code default):

| Name | Source |
|---|---|
| `BOT_TOKEN` | @BotFather — from `--env-file`, the shell environment, or a hidden prompt |
| `OPENROUTER_API_KEY` | OpenRouter dashboard — same three sources |
| `ADMIN_USER_IDS` | Telegram numeric ids, comma-separated |
| `DATA_ENCRYPTION_KEY_FILE` | `/etc/teopard_bot/data_encryption_key` (set by the script) |
| `DB_PATH` | `/data/bot.db` (set by the script) |
| `MINIAPP_PORT` | `8787` (set by the script) |
| `MINI_APP_URL` | `https://<domain>` (set by the script) |

`DATA_ENCRYPTION_KEY` stays **blank** — the file variant wins (`credentials/key_store.py`).

> **Binance user API keys are NOT environment variables.** Each user pastes their own key into
> the Mini App and it is stored Fernet-encrypted in `/data/bot.db`. Do not put Binance keys in
> any env file, template or prompt; the provisioning scripts never ask for them.

Values are never echoed: the output lists variable **names** only (`BOT_TOKEN   set`).

### The other invocations you will actually need

```bash
# explicit domain + Let's Encrypt email + a local secrets file
./scripts/provision.sh manual --ip 203.0.113.10 \
    --domain teopard.example.com --email ops@example.com --env-file .env.local

# rehearse: prints every ssh / scp / local command, touches nothing anywhere
./scripts/provision.sh manual --ip 203.0.113.10 --dry-run

# provision now, build + upload the UI later
./scripts/provision.sh manual --ip 203.0.113.10 --skip-deploy
VPS_HOST=203.0.113.10 DOMAIN=203-0-113-10.nip.io ./scripts/deploy.sh fe

# re-provision an existing box (re-installs units / nginx site / .env;
# never touches bot.db or the encryption key)
./scripts/provision.sh manual --ip 203.0.113.10 --force

# --env-file format (anything else in it is ignored; keep it out of git)
#   BOT_TOKEN=...
#   OPENROUTER_API_KEY=...
#   ADMIN_USER_IDS=1111111,2222222
```

On the box itself (no dev machine involved — e.g. re-running after an OS upgrade):

```bash
sudo bash scripts/bootstrap_vps.sh --domain 203-0-113-10.nip.io --env-file /root/seed.env
sudo bash scripts/bootstrap_vps.sh --domain 203-0-113-10.nip.io --env-file /root/seed.env --force
sudo bash scripts/bootstrap_vps.sh --dry-run --domain 203-0-113-10.nip.io
```

### Rules the scripts hold themselves to

* `--dry-run` prints a numbered plan plus **every** command it would run (local and remote) and
  changes nothing: no ssh mutation, no scp, no packet, no file.
* **Idempotent.** The stamp decides: with `/etc/teopard/provision.json` present and the same
  domain, a re-run prints "nothing to do" and exits 0 (before touching apt). `--force` re-installs
  units, nginx site and `.env`; the encryption key and `bot.db` are never rewritten.
* **Never prints a secret**, never puts one in argv (the seed file travels over stdin, `.env`
  values go through `awk`'s `ENVIRON`), and shreds the seed file when done.
* **Never uploads** `.env`, `*.db` or keys (git archive tracks none of them; the tarballs are
  re-checked member-by-member on both ends), never commits/pushes, never builds the UI on the box.
* `key_store.py` refuses a world-readable key, so the script asserts `mode & 0o007 == 0` on the
  key file it just wrote.

Everything below (§0–§15) is the **manual** version of the same steps — the reference for what
the scripts do, and the fallback when they cannot run (non-Ubuntu image, no outbound HTTPS, a
provider that hands you a locked-down box).

---

## 0. Sizing

| Item | Minimum | Recommended | Why |
|---|---|---|---|
| vCPU | 1 | 1–2 | Telegram polling + autoscan + SQLite |
| RAM | 1 GB (+ 2 GB swap) | **2 GB** | headroom for autoscan bursts and `certbot` |
| Disk | 25 GB SSD | 40 GB+ | SQLite grows with evaluation history |
| Arch | x86_64 | x86_64 | prebuilt `bun` binaries |

The box **never builds the frontend** (that happens on your laptop), so 2 GB is comfort, not
a build requirement. If you pick 1 GB, add swap in step 2 — SQLite + autoscan + a `certbot`
run can otherwise OOM-kill `teopard-bot`.

---

## 1. Create the instance and add the SSH key

**DigitalOcean** — *Create → Droplets*:

1. Image **Ubuntu 24.04 LTS x64** (22.04 also fine; step 5 differs).
2. Plan **Basic**, 2 GB / 1 vCPU ($12) or 1 GB / 1 vCPU ($6, add swap).
3. Region closest to the Telegram users (SGP1 for Vietnam).
4. Authentication → **SSH keys** → add your public key (`~/.ssh/id_ed25519.pub`).
5. Optional but recommended: *Advanced Options → Add monitoring*, and give the droplet a
   hostname like `teopard-prod`.
6. Create, then note the public IPv4.

**OceanDigital / Vietnamese providers** — panel differences to expect:

| Topic | DigitalOcean | OceanDigital (VN) |
|---|---|---|
| Panel language | English | Vietnamese UI, similar VPS/Instance vocabulary |
| OS image | One-click Ubuntu 24.04 | Usually a template dropdown — pick **Ubuntu 22.04/24.04 64-bit**; some plans ship CentOS by default, change it |
| SSH key at creation | Supported (injected via cloud-init) | Often **not** offered — you get a root password by email; log in and add your key yourself (step 2) |
| Cloud firewall | Yes (Networking → Firewalls) | Usually **absent** — rely on `ufw` only |
| Snapshots | Yes, weekly option | Varies; usually manual snapshot or provider-side backup add-on |
| Public IP | Always public | Sometimes NAT + separate public IPv4 add-on — confirm you get a real public IPv4 |
| Billing/support | Card, tickets | Local transfer/MoMo, Zalo/ticket support |

Either way you need: **Ubuntu 22.04/24.04, root (or sudo) access, a public IPv4, and ports
22/80/443 reachable.**

---

## 2. First login, base system

```bash
ssh root@<VPS_IP>            # on VN providers: the emailed root password, then change it
```

```bash
# 2.1 update + base packages
apt update && apt upgrade -y
apt install -y curl ca-certificates git ufw rsync sqlite3 build-essential unzip

# 2.2 timezone (logs + the VN autoscan window are easier to read)
timedatectl set-timezone Asia/Ho_Chi_Minh

# 2.3 swap — mandatory on a 1 GB box, harmless on 2 GB
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -w vm.swappiness=10 && echo 'vm.swappiness=10' >> /etc/sysctl.conf
free -h

# 2.4 add your SSH key (skip if the panel injected it)
mkdir -p /root/.ssh && chmod 700 /root/.ssh
echo '<paste-your-public-key-here>' >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
```

Harden sshd once key login works (this is `ops/99-teopard-sshd-hardening.conf`):

```bash
install -m 644 /root/teopard_bot/ops/99-teopard-sshd-hardening.conf \
  /etc/ssh/sshd_config.d/99-teopard-sshd-hardening.conf    # after the repo is on the box
sshd -t && systemctl reload ssh
```

It keeps **root key-based** deploys working (`PermitRootLogin prohibit-password`) and turns
password login off.

---

## 3. Firewall — 22/80/443 only

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp     # do this FIRST or you lock yourself out
ufw allow 80/tcp     # ACME + http→https redirect
ufw allow 443/tcp
ufw enable
ufw status verbose
```

**DigitalOcean:** mirror the same rules in *Networking → Firewalls* (the cloud firewall is
applied before the OS). **VN providers:** there is usually no cloud firewall — `ufw` is the
only layer, so it matters more.

3000 and 8787 are **never** opened: nginx reaches them over loopback.

---

## 4. Users

Two options; production today uses **A**.

**A. Deploy as root (current setup).** `scripts/deploy.sh` defaults to `VPS_USER=root` with
an SSH key. Simplest, and what the sshd hardening above is written for.

**B. Non-root (recommended if you can).**

```bash
adduser --disabled-password --gecos "" deploy
mkdir -p /home/deploy/.ssh && cp /root/.ssh/authorized_keys /home/deploy/.ssh/
chown -R deploy:deploy /home/deploy/.ssh && chmod 700 /home/deploy/.ssh && chmod 600 /home/deploy/.ssh/authorized_keys
echo 'deploy ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/deploy && chmod 440 /etc/sudoers.d/deploy
# then use VPS_USER=deploy in .deploy.env
```

Either way, the **service account** must exist and own the app trees:

```bash
adduser --disabled-password --gecos "" teopard     # no login shell needed in practice
```

---

## 5. Python 3.12 + venv

The app targets **Python 3.12** (see `requirements.txt`, `bot.py`).

```bash
# Ubuntu 24.04 — python3.12 is the system python
apt install -y python3.12 python3.12-venv python3-dev

# Ubuntu 22.04 — system python is 3.10, get 3.12 from deadsnakes
apt install -y software-properties-common
add-apt-repository -y ppa:deadsnakes/ppa
apt update
apt install -y python3.12 python3.12-venv python3.12-dev

python3.12 -V     # 3.12.x
```

The venv is created at `/opt/teopard_bot/.venv` in step 9 (after the code is on the box).

---

## 6. bun (runs the UI)

```bash
# system-wide, so systemd can exec it (unit uses /usr/local/bin/bun)
curl -fsSL https://bun.sh/install > /tmp/bun-install.sh
env BUN_INSTALL=/usr/local bash /tmp/bun-install.sh
/usr/local/bin/bun --version
```

If you install per-user instead (`~/.bun/bin/bun`), edit `ExecStart` in
`systemd/teopard-bot-ui.service` to that absolute path — systemd does not read shell profiles.

---

## 7. nginx + certbot

```bash
apt install -y nginx certbot
systemctl enable --now nginx
nginx -v
```

(certbot's nginx plugin is *not* required — see step 12, which uses the webroot flow.)

---

## 8. Directories for state and keys

```bash
# SQLite lives outside the app dir so code deploys never touch it
mkdir -p /data
chown teopard:teopard /data && chmod 750 /data

# encryption key directory (root-owned, group-readable by the service user)
install -d -o root -g teopard -m 750 /etc/teopard_bot

# UI root
install -d -o teopard -g teopard -m 750 /opt/teopard-bot-ui

# ACME webroot (nginx serves the challenge from here)
mkdir -p /var/www/html
```

---

## 9. Code, venv, secrets, first start

**9.1 Get the code onto the box** (one-time; afterwards `./scripts/deploy.sh be` from your
laptop is the normal path).

```bash
git clone <your-repo-url> /opt/teopard_bot      # or: rsync -az --exclude .env --exclude .git ./ root@<IP>:/opt/teopard_bot/
chown -R teopard:teopard /opt/teopard_bot
```

**9.2 venv + dependencies**

```bash
sudo -u teopard /usr/bin/python3.12 -m venv /opt/teopard_bot/.venv
sudo -u teopard /opt/teopard_bot/.venv/bin/pip install --upgrade pip
sudo -u teopard /opt/teopard_bot/.venv/bin/pip install -r /opt/teopard_bot/requirements.txt
/opt/teopard_bot/.venv/bin/python -V          # 3.12.x
```

**9.3 Encryption key** — generate it ON the box, never in a chat, never in git:

```bash
KEY=$(/opt/teopard_bot/.venv/bin/python -c \
  'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')
printf '%s' "$KEY" | install -o root -g teopard -m 640 /dev/stdin \
  /etc/teopard_bot/data_encryption_key
ls -l /etc/teopard_bot/data_encryption_key     # -rw-r----- root teopard
```

This key encrypts every user's Binance API key in the DB. **Losing it = those keys are gone.**
Back it up offline (password manager / offline copy), separately from the DB.

**9.4 `.env`** — start from the committed template and fill in the blanks:

```bash
sudo -u teopard cp /opt/teopard_bot/.env.example /opt/teopard_bot/.env
sudo -u teopard chmod 600 /opt/teopard_bot/.env
sudo -u teopard nano /opt/teopard_bot/.env
```

Which keys must be filled (names only — values never belong in a document):

| Key | Required | On the VPS |
|---|---|---|
| `BOT_TOKEN` | **yes** | from @BotFather |
| `OPENROUTER_API_KEY` | **yes** (any analysis) | OpenRouter dashboard |
| `MINI_APP_URL` | **yes** | `https://<DOMAIN>` (Telegram needs HTTPS) |
| `ADMIN_USER_IDS` | yes in practice | Telegram numeric user ids, comma-separated |
| `DB_PATH` | **yes** | `/data/bot.db` |
| `DATA_ENCRYPTION_KEY_FILE` | **yes** | `/etc/teopard_bot/data_encryption_key` |
| `MINIAPP_HOST` / `MINIAPP_PORT` | default ok | `127.0.0.1` / `8787` |
| `MINIAPP_ALLOWED_ORIGINS` | optional | only if you need extra origins |
| `BOT_STATIC_IP` | optional | the box's public IP |
| everything else | optional | code defaults in `.env.example` |

```bash
ls -l /opt/teopard_bot/.env      # -rw------- teopard teopard
grep -c . /opt/teopard_bot/.env  # sanity: not empty (never cat it on a shared terminal)
```

**9.5 Install and start the units**

```bash
install -m 644 /opt/teopard_bot/systemd/teopard-bot.service    /etc/systemd/system/teopard-bot.service
install -m 644 /opt/teopard_bot/systemd/teopard-bot-ui.service /etc/systemd/system/teopard-bot-ui.service
systemctl daemon-reload
systemctl enable --now teopard-bot teopard-bot-ui

systemctl is-active teopard-bot teopard-bot-ui       # active active
journalctl -u teopard-bot -n 50 --no-pager           # must show no traceback
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/api/market?market=futures  # 401
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/                           # 200
```

The backend unit is hardened (`ProtectSystem=strict`, `ReadWritePaths=/opt/teopard_bot /data`,
`UMask=0077`, no capabilities). If you add a state directory, add it to `ReadWritePaths` too.

Note: at this point `teopard-bot` needs the UI `.output` only for nginx's `/` route — the API
itself does not depend on it. If `/` is not up yet, `./scripts/deploy.sh fe` from your laptop
finishes the job.

---

## 10. nginx site

The site file lives in the repo as `ops/teopard-miniapp.nginx` (**source of truth**) and has
the hostname hard-coded — substitute yours:

```bash
sed 's/174-138-24-111\.nip\.io/<your.domain>/g' \
  /opt/teopard_bot/ops/teopard-miniapp.nginx > /tmp/teopard-miniapp.nginx
install -m 644 /tmp/teopard-miniapp.nginx /etc/nginx/sites-available/teopard-miniapp
ln -sf /etc/nginx/sites-available/teopard-miniapp /etc/nginx/sites-enabled/teopard-miniapp
rm -f /etc/nginx/sites-enabled/default
```

**Do not run `nginx -t` yet** — the 443 block references
`/etc/letsencrypt/live/<DOMAIN>/fullchain.pem`, which does not exist until step 12. Issue the
certificate first with a temporary HTTP-only block:

```bash
cat > /etc/nginx/sites-enabled/teopard-acme-bootstrap <<'EOF'
server {
    listen 80;
    server_name <your.domain>;
    location ^~ /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}
EOF
nginx -t && systemctl reload nginx
```

After step 12, delete the bootstrap file, install the real site config, then:

```bash
nginx -t                        # must be syntax-ok AND certificate-ok
systemctl reload nginx
nginx -T | grep -n -A6 'location /api/'    # confirm /api/ → 127.0.0.1:8787
```

---

## 11. DNS A record

Point a hostname at the box:

* **Registrar / DNS host** (Matbao, Tenten, Cloudflare, Namecheap, …): add
  `A  @  <VPS_IP>` for an apex domain, or `A  teopard  <VPS_IP>` for a subdomain.
  TTL 300 while you set up.
* **DigitalOcean**: either use DO's nameservers (Networking → Domains → add the domain, then
  an `A` record with `@` → droplet), or your own DNS with an `A` record.
* **Vietnamese registrars**: many still require a Vietnamese ID/company for the domain;
  if DNS is managed there, the change can take minutes to a few hours to propagate.

Verify before touching TLS:

```bash
dig +short <your.domain>       # must print the VPS IP
```

**No domain at all?** `nip.io` maps any `<ip-with-dashes>.nip.io` to that IP
(production uses `174-138-24-111.nip.io`). It gives you a real hostname and a valid
Let's Encrypt certificate without owning a domain — fine for a Mini App.

---

## 12. TLS with certbot (required — Telegram Mini Apps are HTTPS-only)

```bash
certbot certonly --webroot -w /var/www/html -d <your.domain> \
  --agree-tos -m <your-email> --no-eff-email
# → /etc/letsencrypt/live/<your.domain>/{fullchain,privkey}.pem
```

Then finish the site config (step 10), `nginx -t`, `systemctl reload nginx`, and confirm
renewal works without downtime:

```bash
rm -f /etc/nginx/sites-enabled/teopard-acme-bootstrap
systemctl reload nginx
certbot renew --dry-run          # must succeed; the webroot location ^~ keeps it reachable
systemctl list-timers | grep certbot
```

Why it matters: **Telegram refuses to open a Mini App over http.** After the certificate is
live, set the bot side:

* `MINI_APP_URL=https://<your.domain>` in `.env`, then `systemctl restart teopard-bot`
  (this also installs the "Open Teopard Agent" menu button).
* In @BotFather: `/setdomain` → `<your.domain>` (required for `initData` to carry a valid
  Telegram session), and optionally `/setmenubutton` → the same URL.
* CSP already allows framing from `https://*.telegram.org` / `*.t.me` (see the nginx file);
  never add `X-Frame-Options` — it breaks the Mini App.

---

## 13. Verify (same checks as `deploy.sh check`)

From your laptop, with `DOMAIN` set:

```bash
for p in / /spot "/api/market?market=futures" /.env; do
  printf '%-35s %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code}' "https://$DOMAIN$p")"
done
```

| Check | Expected | If not |
|---|---|---|
| `GET /` | `200` | `teopard-bot-ui` down / nitro failed → `journalctl -u teopard-bot-ui -n 50` |
| `GET /spot` | `200` | same as above (SPA route) |
| `GET /api/market?market=futures` | `401` | `404` → nginx `/api/` on :3000 instead of :8787; `502` → `teopard-bot` down |
| `GET /.env` | `403` | `200` → stop and fix the deny rule immediately |
| entry bundle from `/` | `200` | `404` → asset-hash mismatch, re-run `./scripts/deploy.sh fe` |
| `systemctl is-active teopard-bot teopard-bot-ui nginx` | `active active active` | see the unit's journal |
| `certbot renew --dry-run` | success | ACME webroot / port 80 blocked |

Then run the whole thing end-to-end:

```bash
VPS_HOST=<ip> DOMAIN=<domain> ./scripts/deploy.sh check
```

---

## 14. Backups and snapshots

| What | How | How often |
|---|---|---|
| Whole droplet | DO weekly snapshots ($ extra) or manual snapshot before upgrades; VN providers: provider backup add-on or `snapshot` in the panel | weekly + before upgrades |
| SQLite DB | `sqlite3 /data/bot.db ".backup '/root/backups/bot-$(date +%F).db'"` (safe on a live DB, no locking) | daily cron |
| `.env` + encryption key | offline copy in a password manager / encrypted archive — **never** in the repo or in the same backup as the DB if you can avoid it | on change |
| Certificates | nothing to do (certbot timer renews; recreate from scratch in minutes) | — |

Suggested daily cron (as root):

```cron
15 3 * * * mkdir -p /root/backups && sqlite3 /data/bot.db ".backup '/root/backups/bot-$(date +\%F).db'" && find /root/backups -name 'bot-*.db' -mtime +14 -delete
```

Restore: `systemctl stop teopard-bot`, copy the file back to `/data/bot.db` (owner
`teopard:teopard`, mode 600), delete stale `bot.db-wal`/`bot.db-shm`, `systemctl start teopard-bot`.

Also worth having off the box: the DB backup copied out (`scp`/`rclone`) — a provider-side
snapshot dies with the account, and a VN provider's snapshot retention can be short.

---

## 15. Post-provisioning checklist

- [ ] SSH key login works; password login disabled (`sshd -t`, `PasswordAuthentication no`)
- [ ] `ufw status` shows only 22/80/443
- [ ] `python3.12 -V` → 3.12.x, `/opt/teopard_bot/.venv/bin/python -V` → 3.12.x
- [ ] `/usr/local/bin/bun --version` works
- [ ] `/data` owned by `teopard:teopard` 750, `bot.db` 600
- [ ] `/etc/teopard_bot/data_encryption_key` root:teopard 640, backed up offline
- [ ] `/opt/teopard_bot/.env` 600, contains no placeholder values
- [ ] `systemctl is-active teopard-bot teopard-bot-ui nginx` → `active` × 3
- [ ] `nginx -T` shows `/api/` → `127.0.0.1:8787` and `/` → `127.0.0.1:3000`
- [ ] `https://<DOMAIN>/` 200, `/api/market` 401, `/.env` 403
- [ ] `certbot renew --dry-run` passes
- [ ] Telegram `MINI_APP_URL` / `/setdomain` set to the HTTPS host; the Mini App opens in the client
- [ ] `./scripts/deploy.sh check` all PASS
- [ ] Weekly snapshot + daily DB backup scheduled

---

## Related documents

* [`deployment.md`](./deployment.md) — deploy verbs, smoke checklist, failure modes, rollback, secrets.
* [`bot_entrypoint.md`](./bot_entrypoint.md) — boot order of `bot.py`.
* `.env.example` — every variable the bot reads, with comments.
