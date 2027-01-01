# ShoppingLog

**Current version: v0.7.2**

One site, two tabs: **shopping log** (`/`) and **utilities** (`/utility/`). Two backends, two databases,
one **shared user base and a single login session** — log in once with the same username and password,
both tabs work.

There is exactly **one global top bar** (`site/uni-nav.js`, loaded as `/uni-nav.js`): site name plus both
tabs on the left, current user plus "设置" / "退出登录" on the right (only a "登录" button when signed out).
No page duplicates that user area any more, so logging out has exactly one entry point — the top bar.

中文: [README.md](README.md)

![Architecture](docs/images/architecture.svg)

## Repository layout (monorepo since 0.7.0)

| Path | Contents |
|---|---|
| `scripts/` `site/` | DailyLog shopping backend (8787) and static pages |
| `utility/` | The utilities subsystem, the former UtilityLog repo merged in (with its own `scripts/` `site/` `db/` `docs/`) |
| `docs/` | Main-site docs; `docs/nginx.single-entry.conf.example` and `docs/supervisor.dailylog-util.ini.example` are the single-entry templates |
| `utility/docs/` | Utilities subsystem docs |

`utility/` keeps the full UtilityLog history (`git log -- utility/` shows 40 commits), so old blame
and release notes still work.

## Single-domain entry point

Only one port is exposed (8088 in the examples); nginx routes by prefix:

- `/utility/` → utilities backend (8099 in the examples), prefix stripped on proxy;
- `/api/` → shopping-log backend (8787);
- everything else → shopping-log static files (main-site root).

See [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example), plus
[docs/supervisor.dailylog-auth.ini.example](docs/supervisor.dailylog-auth.ini.example),
[docs/supervisor.dailylog-shop.ini.example](docs/supervisor.dailylog-shop.ini.example) and
[docs/supervisor.dailylog-util.ini.example](docs/supervisor.dailylog-util.ini.example) for process supervision.

## Unified users

- **`dailylog.user_users` is the only user source.** The utilities backend does not join across prefixes
  (its MySQL account `dailylog_util` only holds `util_*` grants); it calls the main site over loopback
  (`/api/me`, `/api/auth/verify-password`) with a shared `X-Internal-Token`.
- **The cookie is `shopping_token`** (`Path=/`) and both tabs accept it. The legacy `ul_token` is only
  cleared on logout and is no longer accepted.
- The utilities database keeps a `unified_users` mirror table (`id` / `username` / `display_name` /
  `is_active` / `synced_at`), upserted by main-site id on every successful login. Existing business rows
  are realigned by the migration script below.
- Both password formats verify: main-site 3-part `pbkdf2_sha256$salt$hash` and legacy UtilityLog 4-part
  `pbkdf2_sha256$iters$salt$hash`.
- **Long-lived credentials (MCP / CLI API keys) are also single-source**: since 0.7.1
  `dailylog.user_mcp_apikeys` is the only truth. The UtilityLog backend sends every `Bearer` token to
  `/api/auth/verify-apikey` on the main site; its local `mcp_apikeys` / `api_tokens` are kept for the
  record only and no longer authenticate anything. Both `/api/apikeys*` endpoints are the same API
  (UtilityLog proxies to the main site), so creating or revoking a key in either tab takes effect on
  both immediately.

## Migrating existing data (old UtilityLog ids → unified ids)

Before 0.7.0 the utilities tables (`families`, `bills_*`, `api_tokens`, `user_settings`, ...) stored the
**old `utilitylog.users.id`**; from 0.7.0 on they must equal the **main-site user id**, which since 0.8 is
`dailylog.user_users.id`.
A mismatch shows up as "logged in but my families and bills are gone".

```bash
# dry run: print the mapping and affected row counts; writes nothing, backs up nothing
python3 utility/scripts/migrate_unified_users.py --dry-run

# real run: backs up to backups/migrate_unified_users_<timestamp>.json first, then migrates
python3 utility/scripts/migrate_unified_users.py
```

- The mapping is built **by username**, never by hard-coded ids; legacy accounts with no main-site
  counterpart are preserved untouched.
- Idempotent: already aligned rows are skipped, and the `unified_user_migrations` ledger records every
  mapping so the script can be re-run safely.
- If a legacy placeholder account happens to occupy a target id, its rows move to a negative-id reserve
  area (kept, never deleted) and the script prints the details.
- If the main site is down, pass `--users-json <file>` with an offline user list (same shape as
  `/api/auth/users`).

Deployment and verification details: see the 0.7.0 entry in [docs/CHANGELOG.md](docs/CHANGELOG.md).

## Features

**Recording**
- Add / edit / delete from the browser; card and table views, search, filters, category and monthly charts
- **Photo entry**: drop order screenshots, packaging or nutrition labels → local OCR fills the fields →
  review and complete → save
- **Food health score**: rule-based 0–100 score (sugar / sodium / fat / fibre / additives) with a short reason
- Images are archived on selection and can be deleted one by one

**Products & purchases**
- Products and purchases are stored separately: buy the same thing N times and you still have one product
  record plus N purchase rows
- Repurchase count, total spent, average / min / max price, first and last purchase date are computed for you
- **Buy it again**: search an existing product in the dialog (or hit 🛒 on a card) and only fill in
  this purchase's price / date / quantity / channel

**Sharing**
- Every record is public or private; the public feed (`/public.html`) needs no login and groups reviews
  by product
- Only product info, images, ingredients and reviews are public — **prices, dates and channels never are**

**Accounts & integrations**
- Per-user data isolation; password policy, password change, self-service token reset; admin back office
  and user recycle bin
- MCP server runs inside the service (`POST /api/mcp`, 9 tools); AI clients authenticate with an API token
  and never touch the database
- `scripts/shop.py` CLI uses the same token

## Install

```bash
# 1. clone
git clone <repo-url> ShoppingLog && cd ShoppingLog

# 2. create the database (SQLite by default; users/settings/items/purchases/category tables + admin)
python3 -m venv .venv && source .venv/bin/activate
python3 scripts/migrate.py

# 3. start the API service (127.0.0.1:8787 only)
mkdir -p logs
nohup python3 scripts/server.py --port 8787 >> logs/server.log 2>&1 &

# 4. expose it with nginx (see docs/nginx.shopping.conf.example)
#    listening on 8088: static pages + /api/* proxy; /api/mcp passes Authorization through

# 5. keep it running (recommended: supervisord - autostart + crash recovery)
cp docs/supervisor.dailylog-shop.ini.example ~/myapp/supervisor/conf.d/dailylog-shop.ini  # adjust paths
supervisorctl -c ~/myapp/supervisor/supervisord.conf reread && update
supervisorctl -c ~/myapp/supervisor/supervisord.conf status dailylog-shop  # should be RUNNING

# 5b. health check / status / restart (all three programs)
bash scripts/status.sh                      # version, supervisord, ports, both tabs, MCP smoke
bash scripts/restart.sh                     # restart dailylog-auth -> dailylog-shop -> dailylog-util in order
```

Once supervised it restarts after crashes and comes back after login/reboot.
Upgrades are just `bash scripts/deploy_all.sh` (both subsystems) or `bash scripts/deploy.sh` (main site
only) - both are thin wrappers over `shared/deploy_common.sh` and restart through supervisord instead of
leaving an unmanaged process behind.

Open `http://localhost:8088`. On first deploy an admin account is created and written to
`data/INITIAL_ADMIN.txt` — change the password and delete that file right after login.
The public feed needs no login: `http://localhost:8088/public.html`.

For MySQL set `db.engine = "mysql"` in `config.local.json`; see [docs/MYSQL.md](docs/MYSQL.md).

## Photo entry flow

![Photo entry flow](docs/images/upload-flow.svg)

1. Hit **＋ New record** → pick or drop images (multi-select). They are archived and recognised locally at once
2. The form opens with recognised fields highlighted; fill in what's missing (name and price are required)
3. Save. Buying something you already own? Search it above the form and use **Buy again** instead

## Documentation

| Doc | Contents |
|---|---|
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | Release notes |
| [docs/api.md](docs/api.md) | HTTP API & MCP reference |
| [docs/TESTING.md](docs/TESTING.md) | Tests and deployment acceptance |
| [docs/DESIGN.md](docs/DESIGN.md) | Architecture & program design |
| [docs/schema.md](docs/schema.md) · [docs/schema.sql](docs/schema.sql) | Schema design & DDL |
| [docs/MYSQL.md](docs/MYSQL.md) | MySQL deployment & migration |
| [docs/ROADMAP.md](docs/ROADMAP.md) | What's next |
| [docs/nginx.shopping.conf.example](docs/nginx.shopping.conf.example) | nginx example config (per-domain two-entry, up to 0.6.x) |
| [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example) | nginx example config (0.7.0 single-domain entry) |
