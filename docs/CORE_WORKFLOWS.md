# Core Workflows

This document maps the key business flows in FreqHedge: the files and functions each step passes through, and the branching points driven by `strategyType` (`dca` / `grid`). Use it as a reference when reading code or troubleshooting.

## 0. Overall architecture

```text
Vue frontend (BotConfig.vue / Dashboard / Charts)
        │ REST API (same-origin relative paths in production; Vite proxy in dev)
        ▼
FastAPI (backend/app/api/*)          ← bots / backtest / exchange / scanner / risk / combo / position / chart ...
        │   route-level auth: JWT (or X-Service-Token on callback whitelist endpoints)
        │
        ├── BotManager       bots table CRUD + port allocation + draft lifecycle
        ├── ConfigService    bots table → <FREQTRADE_DIR>/user_data/bots/{id}/config_*.json
        ├── ProcessService   launches freqtrade trade processes (one per bot × direction)
        ├── PositionService  aggregates instance RPC + instance SQLite → positions / PnL / target TP
        │     ├── position_account.py   account aggregation, equity/profit metrics
        │     ├── position_profit.py    closed/archived profit summaries
        │     └── position_grid.py      grid TP ROI + pure grid math helpers
        ├── RiskService      round-return risk control + cross-bot joint take-profit
        ├── GridScanner      multi-factor pair selection + grid range calculation
        └── strategy_sync    copies root strategies/ → <FREQTRADE_DIR>/user_data/strategies/
        │
        ▼ one independent process per instance
Freqtrade + strategy classes (DcaTpLong/Short, GridBotLong/Short, HedgeGridBacktest)
        │ reads/writes: instance SQLite, trade_custom_data, bot_kv (strategy.db)
        │ callbacks: POST /bots/{id}/dynamic-whitelist-scan, GET /api/risk/direction, event reporting
```

Key runtime settings come from environment variables loaded in `backend/config/settings.py` (process env > `backend/.env` > defaults). `FREQHEDGE_SECRET_KEY` is mandatory at import time. Production mode is the default (`FREQHEDGE_ENV=production`, or unset with `FREQHEDGE_DEMO_MODE` false): `FREQHEDGE_RPC_PASSWORD`, `FREQHEDGE_RPC_JWT_SECRET`, `FREQHEDGE_RPC_WS_TOKEN`, `FREQHEDGE_SERVICE_TOKEN`, and `FREQHEDGE_ENCRYPTION_KEY` must be present and valid or the backend refuses to start. Local dev may set `FREQHEDGE_ENV=development` (or `FREQHEDGE_DEMO_MODE=true`) to allow random fallbacks. `backend/scripts/ensure_env_secrets.py` fills missing/empty secrets in `backend/.env`. On HTTP 401 from a bot RPC endpoint (config/credential drift after a restart), the health monitor regenerates that bot's instance config from the DB record with current runtime secrets and restarts the side. `FREQHEDGE_FREQTRADE_DIR`, `FREQHEDGE_DATA_DIR`, and `FREQHEDGE_STRATEGIES_DIR` control filesystem layout and are overridden to container paths in `docker-compose.yml`.

Exchange API accounts live in the `exchange_accounts` table (dcatp.db) via `ExchangeAccountService`; `apiSecret`/`passphrase` are Fernet-encrypted at rest (`app/core/crypto.py`, key = `FREQHEDGE_ENCRYPTION_KEY`). The frontend only ever receives masked values (`apiSecret="***"`, `apiKey="****last4"`); credential-needing operations (`test`, `balance`, `refresh`, bot save) resolve secrets server-side by `exchangeAccountId`. Saving a bot makes `BotManager._resolve_exchange_account` snapshot the account into `bots.exchangeAccountJson`, so deleting an account does not break existing bots. Legacy localStorage accounts (`exchange_api_accounts_v1`) are migrated once on first load.

---

## 1. Strategy type routing (`strategyType` is the only branching field)

```text
Frontend route.query.strategyType / BotList entry
   → BotConfig.buildPayload(): base.strategyType + {[configKey]: strategyConfig}
        dca → longConfig；grid → gridConfig
   → POST/PUT /bots → BotPayload (pydantic validation)
   → BotManager._split_payload_config(payload, strategy_type)
        dca  → longConfig/shortConfig columns
        grid → gridConfig column
        other → extraConfig[config_key]
   → ConfigService.generate_configs → strategy_registry.get_strategy(type)
        class_map: dca→DcaTpLong/Short，grid→GridBotLong/Short
        inject_mode: dca="side" (custom_params[side]=cfg), grid="single" (custom_params.config=cfg)
   → freqtrade config_bot{id}_{side}.json (strategy class name, custom_params, order_types, timeframe)
```

Registries: `backend/app/core/strategy_registry.py` (backend) and `frontend/src/config/strategyRegistry.js` (frontend). Adding a new strategy type only requires registering it in both places.

Shared pure math: grid math functions (`pure_grid_levels`, `pure_grid_step`, `pure_grid_step_at_price`, `pure_effective_tp_pct`, `pure_grid_reduce_distance`, `pure_grid_next_reduce`, `pure_grid_add_size_mult`, `pure_grid_add_step_mult`, `pure_unrealized_usdt`, `pure_roi_target` in `strategies/GridBotBase.py` / `DcaTpBotBase.py`) are mirrored by backend `position_grid._grid_*` helpers and frontend `src/config/gridMath.js`. All three are pinned by the same golden cases in `tests/golden/grid_math_cases.json` (see `tests/test_grid_golden_*.py` and `frontend/src/config/__tests__/gridMath.spec.js`). Any formula change must update all three implementations and the golden cases together.

---

## 2. Bot lifecycle

### 2.1 Create / edit save

```text
BotConfig.vue buildPayload()   (orchestration split into useBotSaveFlow / useBacktestJobs)
  ├─ base: name/pair(object→name)/capital/stakeAmount/leverage/maxOpenTrades/
  │        dryRun/enableLong/enableShort/hedgeMode/tradingMode/marginMode/
  │        strategyType/pairSelectionMode
  ├─ risk:  tp_*/sl_*/trail_*/auto_stop_*
  └─ [configKey]: strategyConfig
        │
        ▼ POST /bots or PUT /bots/{id}
BotPayload._check_direction()       # direction/leverage/mode validation, both sides → hedgeMode=True
BotPayload._check_grid_pair_mode()  # grid manual mode is single-pair; scanner mode maxOpenTrades ≤ pair count
bot_validation._validate_grid_capital()   # grid capital / min-notional checks
bot_validation._validate_pair_direction_unique()  # same pair + same side occupancy guard
bot_validation._initialize_empty_scanner_whitelist()  # keep bot_kv whitelist state aligned for empty scanner configs
        │
        ▼
BotManager.create / .update         # _split_payload_config writes columns; update overwrites the whole row
ConfigService.generate_configs      # generate/clean config_bot{id}_{long,short}.json
```

Note: `update` is a full-row overwrite — any side path that rebuilds a payload (e.g. exchange sync) must include `strategyType` and all config columns, otherwise configuration is lost.

### 2.2 Draft and start

```text
POST /bots/draft?strategyType=…   → BotManager.create_draft (status='draft', reserves a port)
Save edit → BotManager.promote (draft → regular)
POST /bots/{id}/start
  → ProcessService.start_bot
       sync_strategies()   # copy root strategies/ → user_data/strategies before launch
       for side in (long, short): if enableLong/Short
         port = bots.port (+1 for short); terminate any PID already listening on that port
         freqtrade trade --config config_bot{id}_{side}.json --strategy <class>
         --strategy-path user_data/strategies --logfile logs/{side}.log
       wait_until_alive polls RPC /api/v1/ping
  → status='running'
```

- Ports: `BotManager._alloc_port` finds a pair of consecutive free ports inside `FREQHEDGE_PORT_START`–`FREQHEDGE_PORT_END` (default 8100–8900; long = base, short = base + 1).
- Process management is cross-platform (`ProcessService`): on POSIX children are started with `start_new_session=True`, port owners are found with `ss` (fallback `lsof`), and termination uses `os.killpg(SIGTERM)` with a single-PID fallback; on Windows it uses `CREATE_NEW_PROCESS_GROUP`, `netstat`, and `taskkill /F /T`.
- Stop: `ProcessService.stop_bot` looks up the PID by port and terminates it.
- Restart: `BotManager.restart` = stop → wait for port release → start (dynamic whitelist hot updates use this path).
- `ProcessService.restart_bot_side` restarts a single direction.

### 2.3 Delete

`position_profit.archive_bot_trades` + `archive_bot_profit` (write `archived_bots` / `archived_trades` / `archived_profit`) → stop processes → clear `position_service` / runtime caches → release port → delete `bots` row → `ConfigService.remove_bot_dir`.

---

## 3. Config generation (`ConfigService._build_config`)

Input `payload` → output freqtrade config JSON. Key injection points:

| Field | Rule |
|---|---|
| `strategy` | `strategy_class(type, side)` → `GridBotLong/Short` or `DcaTpLong/Short` |
| `custom_params` | grid: `{bot_id, strategyType, config: gridConfig}`; dca: `{bot_id, strategyType, long/short: cfg}` |
| `order_types` | grid all `market` (taker fees); dca all `limit` (maker fees) + `unfilledtimeout` |
| `timeframe` | Prefer `strategy_params.timeframe` (user config), then registry meta; freqtrade `StrategyResolver` ultimately writes back `strategy.timeframe` |
| `stake_amount` | grid = capital / (concurrency × grid_count) or `amount_per_grid`; dca = user `stakeAmount` |
| `api_server` credentials | `username` / `password` from `FREQHEDGE_RPC_USER` / `FREQHEDGE_RPC_PASSWORD`; `jwt_secret_key` / `ws_token` from `FREQHEDGE_RPC_JWT_SECRET` / `FREQHEDGE_RPC_WS_TOKEN` (always overwritten over template placeholders) |
| `hedge_mode` | futures force `True` (account must be in dual-side position mode); spot removes margin/hedge/leverage |
| `exchange.pair_whitelist` | `base.pair` normalized to a list of names; if empty and `pairSelectionMode == "scanner"`, a bootstrap pair (`BTC/USDT` spot or `BTC/USDT:USDT` futures) is written because freqtrade's `StaticPairList` requires at least one symbol — the strategy-side empty-whitelist state blocks entries on this placeholder until the dynamic scanner publishes real candidates |

Backtests reuse the same `generate_configs` (`api/backtest.py` builds an equivalent payload via `backtest_config._build_config_for_backtest`).

---

## 4. Positions and status reporting (PositionService)

```text
GET /positions?bot_id=…  (or dashboard aggregation)
  → get_snapshot(bot_id, dry_run)         [position_account.py]
       each side's freqtrade RPC /status + /trades (cached)
  → _extract_trades → _load_custom_data (instance SQLite trade_custom_data)
  → _enrich each position:
       holding_minutes / round_minutes (last_tp_time preferred)
       tp_roi:
         grid → position_grid._grid_tp_roi: read grid_positions/grid_dyn_*/grid_pending_reduce
                + gridConfig grid params → expected next reduce price → (price diff/open_rate)×leverage×100
         dca  → position_grid._current_roi(round_minutes, roi_levels)
                roi_levels from longConfig/shortConfig.tp.roi_levels (fallback to longConfig when empty)
       strategy_type / bot_id
```

- `tp_roi` semantics match freqtrade `profit_pct`: price change × leverage.
- `position_service.py` is now a thin facade; account aggregation, profit summaries, and grid math live in `position_account.py`, `position_profit.py`, and `position_grid.py` (split during P1-2).
- `grid-runtime` endpoint: reads `bot_kv[grid_runtime_state_{id}_{side}]`; if the signature differs from the current `gridConfig` (`grid_count` + `spacing_algo`) it returns inactive.
- Snapshots / custom data are TTL-cached; caches are explicitly cleared when a bot is deleted.
- Profit summary falls back to archived records (`archived_profit` / `archived_bots` / `archived_trades`) after deletion.

---

## 5. Dynamic whitelist (multi-factor pair selection)

Strategy processes and the backend coordinate through `bot_kv` (`bots.py: dynamic-whitelist-scan`):

```text
1. Strategy side (DcaTpBotBase._trigger_dynamic_whitelist_scan / overridden in GridBotBase)
     close-triggered → write scan lock grid_whitelist_scan_lock_{id}_{side}
       {scanning:true, expire_at:+240~300s, closed_pair}   ← blocks new entries
     POST /bots/{id}/dynamic-whitelist-scan
       {direction, exclude_pairs, closed_pair}
2. Backend
     verify dynamic whitelist switch (grid: gridConfig.grid.dynamic_whitelist;
                                      dca: longConfig/shortConfig.pair_switch.mode=='scanner')
     GridScanner.scan() → scores dict (hard-filtered, ranked by score)
     evolve_whitelist: held pinned, non-held replaceable, cap=maxOpenTrades (hedge=1)
       normal: add top min(target_count, cap-retained), no score floor
       accumulate: add top 1 with score >= scanner_optimal_min_score (default 55)
     grid only: scanner.get_range(pair, days)                 # days ∈ {7,30,90} ← smart_range_mode
     ConfigService.update_whitelist → regenerate config + FreqtradeClient.reload_config
     write grid_prefetch_range_{id}_{side} (grid prefetch ranges)
     clear old grid_runtime_* kv (avoid falling back to historical ranges after restart)
     if running → BotManager.restart so the new whitelist takes effect
     write grid_whitelist_state_{id}_{side} (effective whitelist) + release scan lock
3. Strategy side
     _get_effective_whitelist reads state kv first, then config.pair_whitelist
     _is_whitelist_scanning() blocks entries while a scan is in progress
```

- Empty-whitelist startup is allowed when: `pairSelectionMode == "scanner"`, a target count is set for every enabled direction, `dynamic_whitelist` is enabled, and the refresh interval is > 0 (`BotPayload._check_scanner` in `api/bots.py`). `bot_validation._initialize_empty_scanner_whitelist` resets `grid_whitelist_state_*` to `{"whitelist": []}` so the bootstrap pair cannot trade until the scanner publishes real pairs.
- DCA and grid share the same endpoint and lock mechanism; only the config switch location and range calculation differ.
- Hedge groups share one hedge scoreboard and rotate both legs in sync; with joint take-profit switching enabled, both legs switch pairs together after a joint close.
- **Multi-factor pinned whitelist (`gridConfig.grid.pinned_pairs` / `pinned_pairs_short`, non-hedge grid, per direction)**: user-selected pairs always occupy `maxOpenTrades` slots (`scan capacity = maxOpenTrades - len(pinned)`), are merged into generated `exchange.pair_whitelist` and prefetched ranges, and are passed as `pinned` to `evolve_whitelist` (both live and backtest mirror) so they are never evicted/replaced. In `GridBotBase` they bypass score admission, entry trend/EMA/daily veto, close-swap removal and scan lock; risk gates and add-position trend gates still apply. On flat close they stay in the whitelist; with `restart_after_all_tp` enabled they get a reentry marker that bypasses range and first-entry position filters (same as hedge reentry). `restart_after_all_tp` restart in `adjust_trade_position` is gated by `_restart_reentry_allowed(pair)`: non-multi-factor modes and hedge keep the switch, multi-factor only allows pinned pairs — non-pinned pairs re-enter solely through the signal-driven chain (close → remove from whitelist → swap scan → new signal admission).

---

## 6. Grid runtime state

`GridBotBase` writes dynamic bounds and related state to `bot_kv` (keys documented in [`DATABASE_DESIGN.md`](./DATABASE_DESIGN.md)):

- `grid_runtime_{signature,lower,upper,state}`: in multi-factor mode written by backend prefetch/scan; on startup `_get_bot_grid_runtime` validates the signature before adopting it; manual mode uses fixed `gridConfig` bounds.
- `grid_pending_level`: records the pending activation level to avoid duplicate orders across restarts.
- Per-grid ledger (`grid_positions`, etc.) lives in the **instance SQLite `trade_custom_data`**, persisted with the trade lifecycle.

---

## 7. Backtesting

```text
Frontend request → api/backtest.py (route layer)
  → backtest_config._build_config_for_backtest(bot)   # rebuild equivalent payload from bots table
  → backtest_data / backtest_config preflight         # local data check, pair filtering, downloads
  → ConfigService.generate_configs                    # temp/reused bot directory
  → backtest_job.run_job_async / run_pipeline_async   # background freqtrade backtesting subprocess
  → backtest_job progress parsing + backtest_report   # parse report (returns/drawdown/win rate/exit reasons)
```

The former monolithic `backtest.py` was split into: `api/backtest.py` (route layer), `services/backtest_job.py` (job lifecycle/progress), `services/backtest_data.py` (data tools and local-data checks), `services/backtest_config.py` (config interpretation, preflight, downloads, hedge plan), `services/backtest_scanner.py` (historical scanner snapshots), and `services/backtest_report.py` (report parsing and generation).

- Backtests share `generate_configs` and the same strategy classes as live bots, so parameters stay consistent; missing data triggers the historical data download flow first.
- Multi-factor backtests prepare full-market scan data and select historically tradeable pairs at each timestamp instead of replaying today's ranking.
- Dual-leg hedge backtests use `strategies/HedgeGridBacktest.py`: one strategy instance routes callbacks to `GridBotLong` / `GridBotShort` engine instances by trade side and simulates joint take-profit closes/switches. Its entry/exit frames use shallow copies with per-column isolation for signal columns (`enter_long` / `enter_short` / `enter_tag` / grid bound columns and `exit_*`) to keep memory near 1.2× the frame instead of 3–4× on long timeranges with fine timeframes.
- Backtest results are stored under `<FREQTRADE_DIR>/user_data/backtest_results/`; a retention cleanup runs after startup.

---

## 8. Risk control and joint take-profit

### 8.1 Per-bot round risk (`RiskService`)

- `runtime.ROUND_INFO_BY_BOT[bot_id]` in-memory state: records round-start realized/floating profit, peak/trough, and trailing state.
- `calc_round_profit` = current snapshot floating profit + realized − round start → `round_profit` / `round_ratio`.
- Per `tp` / `sl` / `trail` config (amount or ratio mode) triggers a full close; `auto_stop_on_*` controls whether the bot is stopped; cooldown and an `exiting` guard prevent re-entry.
- Strategy side calls `GET /api/risk/direction` for long/short position counts used in direction-side decisions.
- Risk defaults live in `config/risk_config.json` (auto-created on first startup by `RiskConfigService`).

### 8.2 Cross-bot joint take-profit (`combo`)

`config/combo_profit.json` defines groups `{bot_ids, target_profit, auto_stop, enabled}`; `risk_service` aggregates realized + floating profit of the bots in a group and closes all positions together once the amount target is reached. **Note: currently the target is amount-based only** (the README reflects this simplification).

---

## 9. Scheduled tasks and data persistence

`APScheduler` (`equity_scheduler.py`, every 5 s, `coalesce` + `misfire_grace_time=15`):

```text
record_history_job → PositionService.record_metrics()
  → profit_history / equity_history (per-bot rows + NULL global aggregate)
```

- Trade events: strategy `event_logger.py` → `event_service` → `trade_events` table → K-line event markers.
- Other background threads started in `main.py` lifespan: `RiskService.monitor`, `chart.cache_refresh_loop`, `health_monitor` (RPC health checks), and the backtest retention cleanup scheduler.
- Startup sequence: `Base.metadata.create_all` → `RiskConfigService.load()` → scheduler → stale draft cleanup → `sync_strategies()` → retention cleanup → background threads.

---

## 10. Key invariants (read before changing code)

1. `strategyType` is the only branching field; every payload-rebuilding path must pass it through together with the corresponding config column (historical bug: exchange sync dropped it and a grid bot degraded to dca).
2. `update()` overwrites the whole `bots` row — use dedicated endpoints (e.g. `update_whitelist`) for partial updates instead of `BotManager.update`.
3. Cross-process state goes through `bot_kv` only; generated freqtrade config JSON must not be edited by hand.
4. Grid `timeframe` is governed by `gridConfig.timeframe` (`GridBotBase` property); the `timeframe` field in the generated config is transitional and ultimately rewritten by `StrategyResolver`.
5. `tp_roi` semantics: grid = expected next-reduce-price return, dca = current ROI tier; the frontend only renders backend fields and never computes them itself.
6. `strategies/` at the repo root is the single source of truth; `strategy_sync.sync_strategies()` copies it into `<FREQTRADE_DIR>/user_data/strategies/` on startup, before config generation, and before process launch. Edit strategy files only under `strategies/`.
7. Shared grid/ROI math must stay aligned across strategy pure functions, backend `position_grid`, and frontend `gridMath.js`, pinned by `tests/golden/grid_math_cases.json`.
8. All endpoints except `/auth/*` and the `/` health check require a valid JWT or, on the strategy callback whitelist, `X-Service-Token`; exchange secrets are encrypted at rest and masked in API responses.
9. Code changes require a rebuild to take effect in Docker (`docker compose up -d --build`); editing files on the host does not update a running image.
