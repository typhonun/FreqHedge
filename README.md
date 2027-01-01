<div align="center">

# FreqHedge

Manage multiple trading bots from a single web UI: DCA and dynamic grid (manual single-pair / multi-factor multi-pair / long-short hedge) with elastic slots, timeout release, optimal pair selection, unified backtesting, monitoring, trade review, and portfolio-level risk control.

[Overview](#what-is-freqhedge) · [Features](#features) · [Core Capabilities](#core-capabilities) · [Backtest Realism](#backtest-realism) · [Security & Auth](#security--auth) · [Engineering Quality](#engineering-quality--testing) · [Quick Start](#quick-start) · [Database Design](./DATABASE_DESIGN.md) · [Core Workflows](./CORE_WORKFLOWS.md)

</div>

---

### What is FreqHedge

Freqtrade executes the trading strategies; FreqHedge orchestrates multiple Freqtrade instances into a complete workflow:

```text
Configure strategy → Prepare data → Backtest → Start bot → Monitor live → Review & adjust
```

It is designed for individual users and small teams who want to manage quant trading through a web interface — especially when running multiple strategies, trading pairs, or directions at the same time. Independent bots across coins, directions, and strategies spread capital and strategy exposure across markets, while global risk controls constrain portfolio-level risk.

### Problems FreqHedge solves

- No more manually maintaining config files, ports, and launch commands for every bot;
- No more switching between terminals and log files to check positions;
- No more looking only at final returns — replay every add, reduce, take-profit, stop-loss, and exit on the K-line chart;
- Backtests and live runs share the same strategy parameters — saved configs can be used directly for both;
- No more digging through terminal output — download a detailed report with summary metrics and per-order details;
- No more relying only on per-trade stop loss — take-profit, stop-loss, and trailing stop can be enforced on a single bot or the combined returns of all bots.

> FreqHedge is a trading management tool. It does not promise returns and is not investment advice. Before connecting a real account, run in `dry_run` first and verify your strategy, fees, slippage, and exchange settings yourself.

## Features

#### Live K-line & trade events

The K-line chart consolidates signal entries, DCA adds, trend adds, grid buys/sells, take-profit, stop-loss, timeout releases, and global close events, so you can see exactly why the strategy adjusted a position at a given moment — no need to reconstruct the process from long logs.

#### Strategy configuration panel

Depending on the bot type, configure DCA parameters or grid ranges, pair-selection mode, launch mode, stop loss, indicators, ROI rules, and candle timeframe through forms. Grid supports manual, multi-factor, and hedge modes, each with its own scan range, concurrency, dynamic whitelist, elastic slots, and risk settings in the same panel. FreqHedge then generates the corresponding Freqtrade configs automatically — no manual editing of complex JSON.

#### Real-time position monitoring

View positions, direction, PnL, leverage, margin, and "target take-profit %" for multiple bots on a single dashboard, with filtering by bot, direction, or trading pair. For DCA bots the target take-profit shows the current ROI tier; for grid bots it shows the return rate at the expected next reduce price.

#### Backtest results

Run backtests with the current strategy config and review starting/final balance, returns, CAGR, drawdown, win rate, Sharpe/Sortino, profit factor, and exit reasons before deciding whether to start a dry-run or live instance. The results page supports one-click download of a detailed TXT report; grid hedge groups can also run dual-leg long/short backtests and replay joint take-profit triggers when joint take-profit switching is enabled.

## Core Capabilities

### Multi-instance management

Every bot is an independent runtime unit that can be configured, started, stopped, restarted, and monitored separately. A bot can enable Long and/or Short on demand, and each direction runs as an independent Freqtrade process:

```text
Bot #N
├── Long  → dedicated port → dedicated config → dedicated DB & logs
└── Short → dedicated port → dedicated config → dedicated DB & logs
```

- Instances do not interfere with each other — ideal for running multiple strategies and parameter sets;
- Configs, logs, and trade records are isolated per bot;
- The Freqtrade RPC endpoint is checked automatically after startup; supports background start, per-direction restart, and health monitoring;
- Bots can be created per exchange account, trading pair, capital, and leverage;
- The strategy type (DCA / grid) acts as a unified identifier across frontend forms, backend storage, config generation, and position reporting.

Independent bot combinations can span multiple coins, strategies, and directions, reducing reliance on any single market at the portfolio level. Global take-profit, stop-loss, trailing-stop, long/short exposure-difference, and margin-usage controls constrain overall risk.

> **Exchange position mode**: when a futures bot enables both Long and Short, the config enables Hedge Mode, and the exchange account must already be in dual-side position mode.

### Configurable parameters

Strategy parameters are managed through web forms and saved as reusable bot configs:

| Scope | Configurable content |
| --- | --- |
| Trading basics | Pairs, capital, stake amount, leverage, max open trades, candle timeframe, trading mode (spot/futures) |
| DCA bot | Entry indicators, layered adds, per-layer add amount/percent, add multiplier, cooldown, trend add, profit rebuy, time stop |
| DCA exits | ROI ladder, stop loss, DCA take-profit, partial reduce amount/ratio, time stop |
| Grid basics | Price bounds, grid count, max open grids, arithmetic/geometric spacing, classic/scalping/follow mode, per-grid TP %, launch mode, dynamic bounds, up/down trailing |
| Smart sizing | Dynamic per-grid amount, add-size decay, dynamic add step, adaptive range, add cooldown, elastic slots, one-slot timeout release |
| Trend & protection | 4h multi-window momentum/Z-Score, 4h EMA structure, daily EMA structure, Pump protection, per-pair position cap |
| Multi-factor / optimal selection | Volume/market-cap TopN, target count per direction, 7/30/90-day range strategy, concurrency and capital split, cumulative-optimal mode, dynamic whitelist and refresh interval, per-pair take-profit |
| Grid hedge | Hedge scan range, same-group long/short legs, 50/50 capital split, joint take-profit switching, group-level joint risk control |
| Margin usage | Per-pair margin ratio and total-position margin ratio (auto-derived from per-pair ratio × max positions by default) |
| Instance risk | Per-bot take-profit, stop-loss, trailing stop, and auto-stop after trigger |
| Portfolio risk | Bot-level take/stop/trailing, joint take-profit, and long/short exposure difference limits |

Configuration flow:

```text
Web form → Save params → Generate bot/direction configs → Backtest → Start instance
```

### DCA bot

The DCA bot suits scenarios where you want to add in layers on price drawdowns and exit on a rebound:

- **Layered adds**: the next layer triggers at `base offset × multiplier^level`, filtered by RSI / KDJ conditions (`or` / `and` / single indicator);
- **Per-layer sizing**: auto mode scales a base amount/percent by a multiplier; manual mode lets every layer use its own fixed amount or account percentage;
- **Trend add & KDJ reduce**: MACD, KDJ, and EMA alignment combinations add with the trend; reverse KDJ signals reduce by amount or ratio;
- **Profit reduce & rebuy**: after an ROI-tier take-profit, reduce by fixed amount, ratio, or target size, then rebuy back to the target size on a pullback;
- **DCA take-profit**: after DCA adds, close fully or reduce to a target size once the configured return threshold is reached;
- **Time stop**: exit when time since the last fill exceeds a configured number of hours and cumulative profit (realized + floating) is below a threshold — by percentage or amount;
- **Market protection**: 4h / 12h / 1d higher-timeframe trend filters, Pump protection, per-pair position cap;
- **Multi-factor pair selection**: can switch to scanner mode, where a multi-factor selector picks pairs automatically and dynamically replaces the whitelist on position rotation.

DCA uses limit-order logic; dry-run and backtests assume maker fees, while live trading follows actual exchange fills. The Long and Short directions share a single strategy config and run in separate Freqtrade processes.

### Grid bot

The grid bot supports three modes — manual single-pair, multi-factor multi-pair, and long/short hedge. Manual mode buys low and sells high within a configured absolute range; multi-factor mode lets the selector pick pairs dynamically, compute grid ranges automatically, and split capital across a max concurrency count; hedge mode creates long and short legs that trade the same pair in opposite directions.

- **Price range**: manual mode sets lower/upper bounds; multi-factor mode derives the range from scan results and offers aggressive (7d) / moderate (30d) / conservative (90d) range strategies computed independently from each pair's historical extremes;
- **Grid spacing**: arithmetic and geometric spacing algorithms, configurable grid count, and selectable candle timeframe (1m / 3m / 5m / 15m / 30m);
- **Grid fill modes**: `classic` (reduce distance = grid step), `scalping` (take-profit at a percentage of entry price, refill after reduce fills), and `follow` (after a reduce fill, the add anchor follows the next remaining slot);
- **Dynamic grid**: anchored on current positions and executed grids rather than pre-placing all orders; as price runs toward the range edge, adjacent grids keep being generated and grid state updates on fills;
- **Grid trading**: longs add on drops and reduce at the next grid level on rallies; shorts work in reverse; each held slot computes its own take-profit price;
- **Launch modes**: grid-triggered, trigger-price, and immediate start;
- **Position limits**: caps the number of simultaneously held grids and sizes each grid from capital and grid count; multi-factor mode splits capital by concurrency;
- **Range stop-loss & trailing**: clear positions when price breaks the lower/upper bound, or enable up/down trailing to shift the whole range one grid at a time;
- **Margin usage**: cap per-pair margin usage; multi-factor mode can also cap total-position margin usage (auto = per-pair ratio × max positions by default);
- **Grid preview**: the config page shows grid lines, spacing, expected per-grid profit, and estimated investment, with a warning when per-grid profit cannot cover fees.

#### Smart sizing & pacing controls

- **Dynamic per-grid amount**: each grid size = `(dry_run_wallet + bot cumulative PnL) / (grid count × max open trades)`. Cumulative PnL uses per-slot realized and floating PnL and only counts trades in this process, never the total account equity or other bots. It scales up while profitable and down while losing; falls back to static `stake_amount` when the anchor is invalid;
- **Add-size decay (anti-martingale)**: grid amount is multiplied by `factor^consecutive adds`, so deeper adds are smaller. Decay is applied before the minimum-margin clamp to stay above the exchange's minimum notional;
- **Dynamic add step**: widens add spacing after consecutive adds with `mult = (1 + factor × streak^1.5) × volatility factor`; only affects adds, never reduce steps;
- **Adaptive range (volatility scaling)**: does not redraw grid bounds. It derives ATR-implied range width from 4h ATR(14) as a percentage of price (clamped to 2%–30%, configurable multiplier), divides by the base range width to get an add-step factor, and clamps it around 1.0–1.8 (by default it only widens, never narrows). The factor is smoothed with a 15-minute bucket EMA (default 0.7) and only affects add steps; backtests and live use the same formula and time granularity;
- **Add cooldown**: when the add line is crossed but not enough minutes have passed since the last entry/add, ignore it and add after the cooldown ends;
- **Trend filter**: one master switch enables multiple layers — 4h fast/slow momentum (single 4h bar, 12h, 5-day, 7-day adverse moves), dynamic Z-Score thresholds, 4h EMA20/50/100 alignment, and daily EMA20/50 alignment. Both entering and clearing a block require consecutive closed-bar confirmation, with an ATR-buffer reset and a maximum-block timeout, to avoid catching a falling knife in one-way markets;
- **Elastic slots (zombie-derived expansion slots)**: effective max positions = `base limit + min(zombie count, max expansion)`, while the hard cap is written by the backend as `max_open_trades = base limit + max expansion`. A zombie position is one idle longer than `zombie_idle_hours` and either in unrealized loss or blocked by trend/EMA/daily filters. Expansion slots only relax new entries and never force-close existing positions; the effective limit falls back naturally after exits. Available only in multi-factor (scanner) mode; expansion candidates need a scan score of at least 60 and are still gated by total-position margin usage;
- **One-slot timeout release**: when time since the last fill exceeds `timeout_hours` and no slot has reached its take-profit price, select one losing slot by `oldest` or `max_loss` (deepest loss) and feed it into the normal reduce pipeline. A release fill refreshes `last_fill_time`, so the strategy naturally releases one slot per timeout instead of closing the whole position at once; slots that cannot currently execute are excluded to avoid spinning.

#### Multi-factor mode & optimal selection

- **Scan scope**: 24h volume TopN, market-cap TopN (0 disables the filter), per-direction target count (max new pairs per scan); whitelist capacity is unified to max open trades (fixed 1 in hedge mode);
- **Scoring factors**: ATR volatility, Hurst (lower = more mean-reverting), ADX (lower = less trending), Z-Score / RSI tiers, EMA20/50/100 alignment bonus/penalty, 4h deviation from EMA20 normalized by ATR (soft penalty and hard veto), funding-rate crowding (short/long squeeze risk) veto and linear penalty, and trend/range regime classification; after hard risk filters, candidates are ranked by score, and scores are only used for ranking and display tiers (preferred/fallback/low-score fallback) rather than a fixed cutoff;
- **Optimal selection mode**: each scan adds only the single highest-scoring pair that meets the optimal threshold (default 55, configurable via `scanner_optimal_min_score`); if none qualifies, nothing is added and no low-score fallback is used. Held pairs stay pinned, non-held whitelist members can be replaced by better candidates, and the whitelist gradually accumulates up to max open trades;
- **Regular rotation mode**: each scan adds up to `min(target_count, capacity - retained)` top-scoring candidates that passed hard filters, with no score floor (low-score fallback allowed); held pairs stay pinned, non-held whitelist members can be replaced by better candidates, and multiple scans gradually accumulate the whitelist up to max open trades;
- **Concurrency and capital**: max open trades is both the whitelist capacity and the concurrency limit; bot capital is split evenly across them, while per-pair take-profit and stop-loss stay independent;
- **Dynamic whitelist**: switch pairs on close or on a timer (refresh interval in hours; 0 means close-triggered only; set > 0 to accumulate whitelist entries over time); entries are locked during a scan to avoid duplicate orders, and the whitelist updates automatically after a position closes;
- **Per-pair take-profit**: set a threshold by return rate or amount for each pair's cumulative round profit, then market-close that pair when reached; with the dynamic whitelist enabled, a new pair is scanned automatically;
- **Fair backtesting**: backtests prepare full-market scan data first, then select the pairs actually tradeable at each historical timestamp instead of replaying today's ranking.

#### Grid hedge mode

Hedge mode is a "same-group long/short legs" way of running grids:

- Saving the config automatically creates two independent bots — "<name>-long" and "<name>-short" — in the same hedge group on the same pair, with capital split 50/50 and direction fixed to long/short dual-side;
- The hedge scanner looks for "high volatility + low directionality" coins: higher ATR, lower ADX, more entangled EMAs, and lower Hurst (more mean-reverting) yield a higher hedge score;
- Both legs share the same hedge scoreboard for dynamic whitelist rotation, switching pairs in sync so one leg never rotates away from the other;
- **Joint take-profit switching**: when enabled, once the group's joint take-profit target is hit and all positions are closed, the system rescans and switches both legs to the new hedge pair in sync; when disabled, it only closes without switching;
- In hedge mode, single-leg risk items such as per-pair take-profit and total-position margin usage are hidden in favor of group-level joint risk control; both legs must exist in the same group for it to take effect.

Grid bots use market-order logic; dry-run and backtests assume taker fees, while live trading follows actual exchange fills.

Typical grid workflow:

```text
Choose mode (manual / multi-factor / hedge) → Set range or scan params → Preview grid → Backtest → Start bot
```

## Backtest Realism

Backtesting is not a separate "demo mode"; it reuses the same strategies, parameters, and indicator conventions as live trading:

- **Same strategy & config**: backtests load `GridBotBase` / `DcaTpBotBase` with the saved bot config, so grid slots, ROI ladder, add step/decay, adaptive volatility factor, trend filters, and stop rules match live behavior. Core grid math is extracted into pure functions and aligned across backend `position_grid`, strategy `pure_*` functions, and frontend `gridMath.js` using one set of golden cases;
- **Causal historical selection**: multi-factor backtests generate a selection snapshot for each cutoff using only candles closed at that time. Volume ranking uses trailing 24h quote-volume estimates; market-cap ranking uses a "historical price × circulating supply" proxy with supplies frozen in the manifest. Both regular and optimal modes store full-pool score tables, and the strategy evolves the whitelist gradually per cutoff using the same rules as live (held pairs pinned, limited additions/replacements), so replay never uses current tickers or current rankings;
- **Causal indicators & ranges**: historical grid bounds are computed only from completed candles preceding each row (rolling `shift(1)`), and multi-factor 1d extreme ranges are lagged the same way. Adaptive-range 4h ATR is aligned to become available after the 4h candle closes (`merge_asof` backward), with the same 15-minute smoothing buckets as live; trend filters only read closed 4h / 1d candles — no look-ahead;
- **Data completeness**: preflight filters out missing, delisted, or non-USDT linear perpetual markets before downloading. Multi-factor backtests prepare full-market 4h scan data; grid trend filters, adaptive range, and daily filters download 4h / 1d data as needed. Futures backtests also download `funding_rate` and `mark` prices — without mark data, Freqtrade funding fees stay at zero;
- **Costs & execution assumptions**: DCA assumes maker fees on limit orders, grid assumes taker fees on market orders; futures funding fees use historical funding and mark prices. Reports recompute per-order fees (`cost - qty × fill price`), funding, initial margin, and peak margin from order details, and list every open/close, exit reason, and fill;
- **Dual-leg hedge backtests**: hedge groups can backtest both long and short legs; with "joint take-profit switching" enabled, the run simulates historical pair switching and replays joint take-profit triggers, otherwise it backtests fixed single-pair long/short positions;
- **Honest limits**: market-cap TopN uses current circulating supply as a historical supply proxy (it changes daily, cached for 24h), so strict historical backtests should disable market-cap TopN. Backtests also cannot fully model real slippage, order-book depth, or failed fills in extreme conditions — verify in `dry_run` before going live;
- **Job management**: Freqtrade runs in the background without blocking web requests; download progress is counted by data file, live logs and cancellation are supported, and clear errors are shown for config issues, missing data, process failures, and missing reports.

## Security & Auth

### User authentication

- **JWT Bearer auth**: login issues an HS256 JWT containing user `sub`, email, and `exp` (7 days by default); the backend validates signature, expiry, and active-user status and returns 401 on failure;
- **Frontend token handling**: an Axios interceptor injects `Authorization: Bearer <token>` automatically and clears the local token / redirects to login on 401;
- **Password storage**: passwords are hashed with Passlib's PBKDF2-SHA256, never stored in plaintext;
- **Login rate limiting**: failed attempts are counted per `IP + email`; by default 5 failures lock the pair for 5 minutes, and a successful login resets the counter;
- **Reset & verification**: the forgot-password endpoint does not reveal whether an email exists; reset tokens are random, expire in 30 minutes, and are single-use; email verification and resend are supported (falls back to local echo in dev mode when SMTP is not configured);
- **Fail-fast secrets**: `FREQHEDGE_SECRET_KEY` must come from the environment or `backend/.env`; the backend refuses to start without it. Production mode (the default) also refuses to start when `FREQHEDGE_RPC_PASSWORD` / `FREQHEDGE_RPC_JWT_SECRET` / `FREQHEDGE_RPC_WS_TOKEN` / `FREQHEDGE_SERVICE_TOKEN` / `FREQHEDGE_ENCRYPTION_KEY` are missing or invalid; local development can opt into random fallbacks with `FREQHEDGE_ENV=development` (or `FREQHEDGE_DEMO_MODE=true`). `python backend/scripts/ensure_env_secrets.py backend/.env` fills missing/empty fixed secrets. CORS uses an explicit allowlist rather than a wildcard.

### Service-to-service auth & secret protection

- **Strategy callback allowlist**: strategy processes have no user session and call back with `X-Service-Token`, compared in constant time. The token is accepted only on whitelisted endpoints (scanner range prefetch, direction risk, chart events, dynamic whitelist scan); all other endpoints still require a user JWT;
- **Freqtrade RPC secrets**: each instance's `jwt_secret_key`, `ws_token`, and RPC password come from fixed environment variables in production (at least 32 characters for JWT/WS); if an existing instance config drifts (HTTP 401), the health monitor rebuilds the config from the bot record and restarts that side, with a cooldown to avoid restart loops;
- **Exchange key encryption**: `apiSecret` / `passphrase` are encrypted with Fernet and stored with an `enc:v1:` prefix, then decrypted only when generating configs; API responses are always masked (`***` for secrets, last 4 chars for `apiKey`). `FREQHEDGE_ENCRYPTION_KEY` is mandatory in production; running without it is for local development only;
- **Deployment isolation**: Docker deployment exposes only the web port; backend port 9000 and per-bot RPC ports 8100–8900 are reachable only inside the Compose network. Use a reverse proxy with HTTPS in production.

## Engineering Quality & Testing

- **Unified strategy registry**: strategy types are defined in `backend/app/core/strategy_registry.py`; adding a new bot type only requires registering metadata, without touching config generation or position reporting;
- **Three-way golden alignment**: core grid and ROI math is extracted into pure functions (grid levels/step, add-step multiplier, add-size decay, ROI target, unrealized PnL, etc.) shared by backend `position_grid`, strategy `pure_*` functions, and frontend `gridMath.js`, pinned by `tests/golden/grid_math_cases.json` so backtest, live, and UI calculations cannot drift;
- **CI gates**: GitHub Actions runs backend pytest (golden alignment and hedge backtest smoke tests), frontend lint, frontend unit tests, and a production build; dependencies are locked with `requirements.txt` + `constraints.txt` and verified with `pip check`;
- **Upstream maintainability**: local changes to Freqtrade live in `patches/freqtrade-core.patch`, with the upstream version pinned in `freqtrade_version.txt`; installer scripts are idempotent;
- **Config/secret separation**: paths, defaults, and environment settings live in `backend/config/settings.py`; all secrets come from environment variables.

## How it works

```text
┌────────────────────┐
│  Vue Web Console    │  Config / Dashboard / K-line / Backtest
└─────────┬──────────┘
          │ REST API (JWT / Service Token)
┌─────────▼──────────┐
│  FastAPI Service    │  bot / config / backtest / risk / monitoring / auth
└────┬──────────┬────┘
     │          │
┌────▼─────┐ ┌──▼──────────────────┐
│ Local    │  │ Freqtrade Pool      │
│ data     │  │ one process per     │
│ (users/  │  │ bot × direction     │
│  events) │  │                     │
└──────────┘ └────────────────────┘
```

FreqHedge is built with Vue 3, FastAPI, SQLite, SQLAlchemy, APScheduler, and Freqtrade. It does not replace Freqtrade's trade execution — it provides the configuration, orchestration, observability, authentication, and risk-control layer.

## Quick Start

FreqHedge can run locally for development or be deployed on a Linux server. **Docker is the recommended server deployment method**; bare-metal Linux is an alternative when you already manage Python environments yourself.

| Method | Best for | Entry point |
| --- | --- | --- |
| **Docker (recommended)** | Long-running server deployment | `docker compose up -d --build` |
| Windows local development | Development and debugging | `install.ps1` + `pnpm dev` |
| Linux bare metal | Existing venv / direct debugging on the host | `install.sh` |

### Docker deployment (recommended)

Prerequisites: Docker Engine + Docker Compose v2 on a Linux host.

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge

cp .env.example backend/.env
# Fill all fixed runtime secrets (or run the helper below to generate missing ones)
python backend/scripts/ensure_env_secrets.py backend/.env
# Required in production: FREQHEDGE_SECRET_KEY / FREQHEDGE_ENCRYPTION_KEY /
# FREQHEDGE_SERVICE_TOKEN / FREQHEDGE_RPC_PASSWORD /
# FREQHEDGE_RPC_JWT_SECRET / FREQHEDGE_RPC_WS_TOKEN (JWT/WS/service >=32 chars)

docker compose up -d --build
```

Then open `http://<server-ip>:8080` (override with `WEB_PORT` in `.env`).

- The build shallow-clones the pinned upstream Freqtrade (see `freqtrade_version.txt`), applies `patches/freqtrade-core.patch`, installs `backend/requirements.txt -c backend/constraints.txt`, then installs Freqtrade editable;
- Runtime data lives in named volumes (`backend-data`, `freqtrade-user-data`), so image rebuilds do not lose saved configs or history;
- Code updates are not automatic: after `git pull`, run `docker compose up -d --build` again;
- Only the web port is exposed; full notes (reverse proxy + HTTPS, binding to VPN/intranet only, port-range conflicts, dry-run first): [`docker/DEPLOY.md`](./docker/DEPLOY.md).

### Windows local development

Install the following software:

- [Python 3.12.x](https://www.python.org/downloads/) (3.11–3.12 supported; check `Add Python to PATH` during install)
- [Node.js 20 LTS](https://nodejs.org/) (18+ supported) and [pnpm 10](https://pnpm.io/installation)
- [Git](https://git-scm.com/)

### Install dependencies

FreqHedge runs on a locally patched Freqtrade (hedge-mode position limits, backtest logging/progress, config encoding fixes). The upstream source is not vendored in this repo — clone it separately, check out the pinned version, apply `patches/`, then install editable:

```powershell
git clone --depth 1 https://github.com/typhonun/FreqHedge
cd FreqHedge

# One-command install: shallow-clone upstream freqtrade -> apply patches -> venv + deps -> backend/.env
powershell -ExecutionPolicy Bypass -File .\install.ps1

# The installer generates fixed runtime secrets automatically; confirm in backend/.env:
#   FREQHEDGE_FREQTRADE_DIR=<absolute path to .\freqtrade-src>
# (for local dev without fixed secrets you may also set FREQHEDGE_ENV=development)
notepad backend\.env
```

> **Notes**
> - The script handles the pinned version `2026.5.1`, already-applied-patch detection, venv + editable install, and frontend `pnpm install`; re-running is safe.
> - Do NOT create a junction/symlink named `freqtrade` in this repo — that directory already exists (it holds the tracked `requirements.txt`). Point `FREQHEDGE_FREQTRADE_DIR` at the separate `freqtrade-src` checkout with an absolute path.
> - Manual equivalent: `git clone --depth 1 --branch 2026.5.1 https://github.com/freqtrade/freqtrade.git freqtrade-src` → inside the checkout `git apply patches\freqtrade-core.patch` → `py -3.12 -m venv venv` and activate → `pip install -r backend\requirements.txt -c backend\constraints.txt && pip install -e .\freqtrade-src` → copy `.env.example` to `backend/.env`, run `python backend/scripts/ensure_env_secrets.py backend/.env`, and set `FREQHEDGE_FREQTRADE_DIR` → `cd frontend; pnpm install`.

> Strategies live in `strategies/` at the repo root (single source of truth). The backend copies them into `<FREQTRADE_DIR>/user_data/strategies/` on startup, before generating configs, and before launching bots; edit only files under `strategies/`.

### Start the services

Run the backend and frontend in two separate terminal windows.

#### Start the backend

```powershell
# From the repository root
venv\Scripts\activate
cd backend
python -m uvicorn app.main:app --reload --port 9000
```

#### Start the frontend

```powershell
# In a new PowerShell window from the repository root
cd frontend
pnpm dev
```

Open http://localhost:5173 in your browser to enter the FreqHedge console.

### Linux bare-metal deployment (alternative)

No Docker required; the flow mirrors `install.ps1`:

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge
bash install.sh        # shallow-clone pinned Freqtrade -> apply patches -> venv + deps -> backend/.env
# Edit backend/.env: set FREQHEDGE_SECRET_KEY and an absolute FREQHEDGE_FREQTRADE_DIR (freqtrade-src)
cd backend && ../venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9000
cd ../frontend && pnpm build   # serve dist/ via your own nginx and reverse-proxy the backend route prefixes (see docker/nginx.conf)
```

Prefer Docker unless you specifically need host-level Python control.

## Project Structure

```text
FreqHedge/
├── backend/
│   ├── app/api/                 # bot, backtest, chart, position, risk, log, exchange, auth endpoints
│   ├── app/services/            # instance, process, config, backtest, RPC, risk, scanner, auth services
│   ├── app/core/                # strategy registry, defaults, config management, secret crypto
│   ├── app/models/              # users, trade events, profit and balance snapshots
│   └── config/settings.py       # project paths, environment variables and runtime config
├── frontend/src/
│   ├── features/                # dashboard, strategy config, multi-factor/hedge scanner modules
│   ├── views/                   # dashboard, positions, charts, bot and settings pages
│   ├── config/                  # frontend strategy registry, default configs, grid pure math
│   ├── api/                     # backend API wrappers and token injection
│   └── stores/                  # Pinia state management
├── strategies/                  # DCA/grid strategy bases, direction strategies, event recorder (source of truth)
│   ├── DcaTpBotBase.py          # DCA bot base strategy
│   ├── GridBotBase.py           # grid bot base strategy
│   ├── GridScanner.py           # live multi-factor/hedge scanner and scoring
│   ├── HistoricalScanner.py     # backtest historical selection and whitelist evolution snapshots
│   ├── HedgeGridBacktest.py     # dual-leg hedge group backtest
│   └── config_template.json     # Freqtrade config template
├── patches/                     # Local patches applied to upstream freqtrade (see patches/README.md)
├── tests/                       # three-way golden alignment tests and hedge backtest smoke tests
├── docker/
│   ├── Dockerfile               # Multi-stage image build (frontend + backend + patched Freqtrade)
│   ├── nginx.conf               # Static hosting + /api reverse proxy
│   └── DEPLOY.md                # Server deployment guide (Docker & bare metal)
├── docker-compose.yml           # One-command Docker deployment (data volumes)
├── install.ps1                  # Windows local-development installer
├── install.sh                   # Linux bare-metal installer (install.ps1 equivalent)
├── freqtrade_version.txt        # Pinned upstream freqtrade version
└── freqtrade/                   # Upstream freqtrade checkout (not tracked; see Quick Start)
    └── user_data/bots/{bot_id}/ # per-instance configs, logs and trade databases (runtime-generated)
```

## License, provenance & trademark

- **Software**: GNU GPL v3.0 (see `LICENSE`). Anyone may use, modify and redistribute under GPLv3.
- **Provenance / third-party inventory**: see `NOTICE.md` (own code, upstream Freqtrade, dependencies, assets).
- **Contributions**: see `CONTRIBUTING.md` — inbound = outbound under GPLv3, DCO sign-off (`git commit -s`).
- **Name & logo**: "FreqHedge" and the project logo are **not** covered by GPLv3; see `TRADEMARK.md`.

### Subscription / license gating (optional, off by default)

The project contains an **optional** subscription/licensing layer (`license-server/` + `LicenseService`) kept as a
skeleton for a possible future hosted (cloud) edition. **In self-hosted mode it is disabled by default**
(`FREQHEDGE_LICENSE_ENFORCE=false`): all features are available, and no subscription UI is shown. The layer is
honor-based and cannot be enforced against GPLv3 users who modify the source — it is not a DRM system.

## Disclaimer

FreqHedge is intended for software engineering practice, quantitative research, and learning exchange. It does not guarantee any returns and is not investment advice. Cryptocurrency trading carries high risk; users bear full responsibility for their API keys, funds, strategies, and trading outcomes.

If FreqHedge helps you, a Star is appreciated.
