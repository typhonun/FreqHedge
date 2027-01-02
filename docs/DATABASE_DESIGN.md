# Database Design

This document describes every data store used by FreqHedge. The project uses **SQLite**, split across four storage classes with distinct responsibilities — do not mix connections when changing code.

| Store | Location | Access path | Contents |
|---|---|---|---|
| Main DB `dcatp.db` | `backend/data/dcatp.db` | `app/database.py` (SQLAlchemy) + `app/services/bot_manager.py` (raw sqlite3) | `bots`, `users`, `trade_events`, `profit_history`, `equity_history`, `archived_profit`, `archived_bots`, `archived_trades` |
| Legacy DB `strategy.db` | `backend/data/strategy.db` | `app/db.py` `get_conn()` | `strategy_config` (legacy), `bot_kv` (runtime key-value state) |
| Instance DBs `tradesv3_*.sqlite` | `<FREQTRADE_DIR>/user_data/bots/{bot_id}/` | freqtrade's own ORM | Per bot × direction trade DB + `trade_custom_data` |
| File storage | `config/combo_profit.json`, `config/risk_config.json`, `<FREQTRADE_DIR>/user_data/bots/{bot_id}/config_*.json` | Direct read/write | Joint take-profit groups, risk defaults, generated freqtrade configs |

> ⚠️ Note: `bot_kv` lives in **`strategy.db`** (`app/db.py`), while the `bots` table lives in **`dcatp.db`** (`app/database.py` / `settings.DCATP_DB`). They are two different files.
>
> The database filenames (`dcatp.db`, `strategy.db`) are kept for backward compatibility after the project was renamed to FreqHedge.

### Paths and deployment

- `FREQHEDGE_DATA_DIR` overrides the data directory (default `backend/data`). In Docker, `docker-compose.yml` mounts the named volume `backend-data` at `/app/backend/data`, so `dcatp.db` and `strategy.db` persist across image rebuilds and container recreations.
- `FREQHEDGE_FREQTRADE_DIR` overrides `<FREQTRADE_DIR>` (default `freqtrade`; `freqtrade-src` after running the install scripts; `/opt/freqtrade-src` in Docker). The named volume `freqtrade-user-data` is mounted at `/opt/freqtrade-src/user_data` in Docker.
- `FREQHEDGE_STRATEGIES_DIR` points to the strategy source-of-truth directory (default `strategies/`).
- The SQLAlchemy engine in `app/database.py` sets `PRAGMA busy_timeout=30000` and `PRAGMA journal_mode=WAL` on connect, matching `bot_manager._conn` so raw `sqlite3` and ORM connections can coexist without `database is locked` errors.

---

## 1. Main DB `dcatp.db`

### 1.1 `bots` table — single source of truth for bots

Table creation and migrations live in `backend/app/services/bot_manager.py` (`_ensure_table` + `_migrate`, an idempotent list of `ALTER TABLE` statements).

| Group | Columns | Notes |
|---|---|---|
| Basics | `id` `name` `pair` `capital` `stakeAmount` `leverage` `dryRun` `maxOpenTrades` `status` `port` | `pair` / `longConfig` and similar TEXT columns hold JSON strings; `status` ∈ `draft` / `running` / `stopped`; `port` is the long port, short = port + 1 |
| Direction | `enableLong` `enableShort` `hedgeMode` | Whether the long/short process is enabled; `hedgeMode` is recomputed by `_normalize` (futures + both directions → True) |
| Strategy type | `strategyType` | `dca` / `grid`; decides which config column is used and which freqtrade strategy class is generated |
| Strategy config (JSON TEXT) | `longConfig` `shortConfig` `gridConfig` `extraConfig` | dca → `longConfig`/`shortConfig`; grid → `gridConfig`; other types → `extraConfig` (keyed by `config_key`). Reads use `_pick_first_not_none`: legacy columns first, `extraConfig` as fallback |
| Trading mode | `tradingMode` `marginMode` | `spot` / `futures`, `cross` / `isolated` |
| Account | `exchangeAccountId` `exchangeAccountJson` | Linked exchange account JSON (`exchange` / `apiKey` / `apiSecret` / `passphrase`). `apiSecret` and `passphrase` are encrypted with Fernet before writing and stored as `enc:v1:<ciphertext>` (see `backend/app/core/crypto.py`; key comes from `FREQHEDGE_ENCRYPTION_KEY`). `BotManager._normalize` decrypts on read; API responses go through `mask_bot_account()` and never return plaintext. Legacy plaintext rows can be migrated once with `backend/scripts/migrate_encrypt_secrets.py` |
| Instance risk | `tp_*` `sl_*` `trail_*` `auto_stop_*` | Amount/ratio modes plus an auto-stop-after-trigger switch |
| Audit | `createdAt` `updatedAt` | |

**Read path**: `BotManager._normalize()` performs type coercion (bool/int/JSON parsing), recomputes `hedgeMode`, and flattens `extraConfig`. All business code must go through `BotManager.get` / `list_all`; do not query the table directly.

### 1.2 `users` table (SQLAlchemy `app/models/user.py`)

`id` `email` (unique index) `nickname` `password_hash` `is_active` `is_verified` `verify_token` `reset_token` `reset_token_expire` `created_at` `last_login`. Email verification and password reset tokens are stored as plain random strings.

### 1.3 `trade_events` table (`app/models/trade_event.py`)

Strategy event stream used for K-line replay: `bot_id` (indexed) `strategy` `pair` `trade_id` `event_type` `side` `price` `amount` `time` `candle_time` `message`. Written by the strategy-side `event_logger.py` and persisted by `event_service.py`.

### 1.4 `profit_history` / `equity_history` (`app/models/`)

Time series written every 5 seconds by APScheduler (`scheduler/equity_scheduler.py` → `PositionService.record_metrics()`):

- `profit_history`: `bot_id` (NULL = global aggregate), `timestamp` (indexed), `total_profit` `long_profit` `short_profit`
- `equity_history`: `bot_id`, `timestamp`, `equity` `wallet` `profit`

Rows with `bot_id = NULL` represent the whole-portfolio view; the frontend curve charts distinguish them on this basis.

### 1.5 `archived_profit` (`app/models/archived_profit.py`)

Profit archive written before a bot is deleted: `bot_id` (unique) `account_id` `dry_run` `total_profit` `long_profit` `short_profit` `timestamp`. On delete, `PositionService.archive_bot_profit()` writes the archive before removing the instance DB so historical profit is not lost.

### 1.6 `archived_bots` / `archived_trades` (`app/models/archived_bot.py`, `archived_trade.py`)

Archived snapshots of a deleted bot and its trades, used to keep historical PnL and closed-position views available after deletion:

- `archived_bots`: `bot_id` (PK) `name` `dry_run` (indexed)
- `archived_trades`: `id` (PK, autoincrement) `bot_id` (indexed) `side` `trade_id` `dry_run` (indexed) `trade_data` (JSON text), unique constraint on `(bot_id, side, trade_id)`

Written by `position_profit.archive_bot_trades()` / `archive_bot_profit()` during bot deletion.

---

## 2. Legacy DB `strategy.db` (`app/db.py`)

### 2.1 `bot_kv` table — runtime key-value state ⭐

```sql
CREATE TABLE IF NOT EXISTS bot_kv (
    key   TEXT PRIMARY KEY,
    value TEXT          -- JSON string
)
```

Read and written through `ConfigManager.get_bot_kv` / `set_bot_kv`, with a 3-second-to-permanent in-memory cache (`_bot_kv_cache`, cleared by `force_reload`). **The backend API and freqtrade strategy processes read and write the same table** — this is the core coordination channel for grid runtime state and whitelist updates.

Known key conventions (ending with `{bot_id}` + `{side}`):

| Key pattern | Writer | Contents |
|---|---|---|
| `grid_runtime_signature_{bot}_{side}` | GridBotBase | Grid parameter signature (`grid_count` / `spacing_algo`); mismatch invalidates the state |
| `grid_runtime_lower_{bot}_{side}` / `grid_runtime_upper_{bot}_{side}` | GridBotBase | Dynamic grid bounds (written from RangeCalculator / scanner results) |
| `grid_runtime_state_{bot}_{side}` | GridBotBase | `{signature, lower, upper, ...}` runtime state; `/bots/{id}/grid-runtime` validates the signature before returning it |
| `grid_pending_level_{bot}_{side}` | GridBotBase | Pending grid level index |
| `grid_prefetch_range_{bot}_{side}` | scanner.py / bots.py | `{days, generated_at, pairs:{pair:range}}` per-pair grid ranges prefetched during pair selection |
| `grid_whitelist_scan_lock_{bot}_{side}` | bots.py / DcaTpBotBase | `{scanning, started_at, expire_at, closed_pair}` scan lock; auto-expires after 240–300 s |
| `grid_whitelist_state_{bot}_{side}` | bots.py | `{whitelist, new_pair, restarted, applied_at}` currently effective whitelist |
| `grid_whitelist_pending_{bot}_{side}` | bots.py | Pending whitelist switch state |

> Naming is legacy: DCA dynamic whitelists also reuse the `grid_` prefix. New keys should follow `{domain}_{purpose}_{bot_id}_{side}`.

### 2.2 `strategy_config` table — legacy

`side TEXT PRIMARY KEY, config_json TEXT, update_time`. `ConfigManager.get(side)` still reads it, but current bot configuration has moved to the JSON columns of the `bots` table; this table exists for backward compatibility and should not be written by new features.

---

## 3. Per-instance freqtrade SQLite

Path: `<FREQTRADE_DIR>/user_data/bots/{bot_id}/tradesv3_bot{bot_id}_{side}.sqlite` (`settings.bot_db_path`).

- `trades` table: standard freqtrade trade table (open/close, amount, price, profit, etc.), one per bot × direction.
- `trade_custom_data` table: strategy-defined KV, linked by `trade_id`. **Implicit protocol shared by backend and strategy**:

| Key | Strategy | Notes |
|---|---|---|
| `last_tp_time` | DCA | Last take-profit time, used for position "round" timing |
| `grid_positions` | Grid | `{idx: {entry, qty, ...}}` per-grid ledger |
| `grid_dyn_lower` / `grid_dyn_upper` | Grid | Dynamic grid bounds for that trade |
| `grid_pending_reduce` | Grid | Pending reduce grid indices |
| `grid_next_add_price` | Grid | Next add price |

Values may be JSON strings or Python reprs; readers parse them with `position_grid._stored_json()`. **`position_service`'s `tp_roi` and dashboard grid state depend on these fields — renaming them requires synchronized changes on both sides.**

---

## 4. File storage

- `config/combo_profit.json` (normally `backend/config/combo_profit.json`, relative to the backend working directory): cross-bot joint take-profit groups `{groups:[{id,name,bot_ids,target_profit,auto_stop,enabled}]}`, read/written by `combo.py` and consumed by `risk_service`.
- `config/risk_config.json` (normally `backend/config/risk_config.json`): default risk-control parameters. Gitignored; auto-created with defaults on first startup by `RiskConfigService.load()` → `save()`, which creates the parent directory when missing (important on fresh hosts and containers).
- `<FREQTRADE_DIR>/user_data/bots/{bot_id}/config_bot{id}_{long|short}.json`: full freqtrade config generated by `ConfigService.generate_configs` (template `config_template.json` + injected strategy / stake / hedge_mode / custom_params / RPC credentials). **Generated artifact — do not edit by hand**, it is overwritten on the next save.

---

## Design notes

1. The `bots` table is the config SSOT; freqtrade config JSON is a generated artifact; `bot_kv` is the runtime coordination layer; instance SQLite is the trading source of truth. The four layers have distinct roles.
2. `strategyType` is the only branching field: it decides which config columns are written, which strategy class is generated, and which algorithm `tp_roi` uses.
3. All cross-process state (backend ↔ freqtrade strategy processes) goes through `bot_kv` — never files or in-memory state, because strategy processes are independent.
4. JSON TEXT columns are read/written through `_parse_json_field` / `_pick_first_not_none`; new config columns must be added to `_split_payload_config` and `_normalize` in sync.
5. Exchange secrets are never stored or returned in plaintext; keep `FREQHEDGE_ENCRYPTION_KEY` stable when migrating hosts, otherwise stored `enc:v1:` values cannot be decrypted.
6. For end-to-end flows and file/function pointers, see [`CORE_WORKFLOWS.md`](./CORE_WORKFLOWS.md).
