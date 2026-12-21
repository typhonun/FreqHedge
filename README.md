<div align="center">

# FreqHedge

Manage multiple trading bots from a single web UI: configure dynamic grid (manual single-pair / multi-factor multi-pair / long-short hedge) or DCA strategies, run backtests and download reports, monitor positions, track trade events, and enforce unified risk control with cross-bot take-profit.

[Overview](#what-is-freqhedge) · [Preview](#-features) · [Core Capabilities](#core-capabilities) · [Get Started](#quick-start) · [Database Design](./DATABASE_DESIGN.md) · [Core Workflows](./CORE_WORKFLOWS.md)

</div>

---

### What is FreqHedge

Freqtrade executes the trading strategies; FreqHedge orchestrates multiple Freqtrade instances into a complete, easy-to-use workflow:

```text
Configure strategy → Prepare data → Backtest → Start bot → Monitor live → Review & adjust
```

It is designed for individual users and small teams who want to manage quant trading through a web interface — especially when running multiple strategies, trading pairs, or directions at the same time. Independent bots across coins, directions, and strategies spread capital and strategy exposure across different markets, while global risk controls manage portfolio-level risk.


### Problems FreqHedge solves


- No more manually maintaining config files, ports, and launch commands for every bot;

- No more switching between terminals and log files to check positions;

- No more looking only at final returns — replay every add, reduce, and exit on the K-line chart;

- No more separating backtest parameters from runtime parameters — saved configs can be used directly for backtests and live runs;

- No more digging through terminal output — download a detailed report with summary metrics and per-trade order details right from the results page;

- No more relying only on per-trade stop loss — take profit, stop loss, and trailing stop can be enforced on overall bot returns;
- No more managing each bot in isolation — joint take-profit, stop loss, and trailing stop can be applied to the combined returns of all bots.


> FreqHedge is a trading management tool. It does not promise returns and is not investment advice. Before connecting a real account, run in `dry_run` first and verify your strategy, fees, slippage, and exchange settings yourself.

## Features


[//]: # (### 📹 Demo Video)


[//]: # ([![Demo Video]&#40;https://img.shields.io/badge/▶_Watch_Demo-3min-red?style=for-the-badge&#41;]&#40;https://www.bilibili.com/video/xxxxx&#41;)


[//]: # (> Demo flow: Login → Select strategy → View live K-line → Replay trade events → Adjust parameters → Start backtest.)


[//]: # (### 📸 Screenshots)


#### Live K-line & trade events


[//]: # (![Chart]&#40;./screenshots/chart.png&#41;)


The K-line chart consolidates signal entries, DCA adds, grid buys/sells, take-profit, stop-loss, and global close events. Each bot type uses its own event types, so you can see exactly why the strategy adjusted a position at a given moment — no need to reconstruct the process from long logs.


#### Strategy configuration panel


[//]: # (![Strategy Config]&#40;./screenshots/strategy-config.png&#41;)


Depending on the bot type, configure DCA parameters or grid ranges, pair-selection mode, launch mode, stop loss, indicators, ROI rules, and candle timeframe through forms. Grid supports manual, multi-factor, and hedge modes, each with its own scan range, concurrency, dynamic whitelist, and take-profit/risk settings in the same panel. FreqHedge then generates the corresponding Freqtrade configs automatically — no manual editing of complex JSON.


#### Real-time position monitoring


[//]: # (![Dashboard]&#40;./screenshots/dashboard.png&#41;)


View positions, direction, PnL, leverage, margin, and "target take-profit %" for multiple bots on a single dashboard, with filtering by bot, direction, or trading pair. For DCA bots the target take-profit shows the current ROI tier; for grid bots it shows the return rate at the expected next reduce price.


#### Backtest results


[//]: # (![Backtest]&#40;./screenshots/backtest.png&#41;)


Run backtests with the current strategy config and review starting/final balance, returns, CAGR, drawdown, win rate, Sharpe/Sortino, profit factor, and exit reasons before deciding whether to start a dry-run or live instance. The results page supports one-click download of a detailed TXT report; grid hedge groups can also run dual-leg long/short backtests and replay/simulate joint take-profit triggers when joint take-profit switching is enabled.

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
- The Freqtrade RPC endpoint is checked automatically after startup;
- Supports background start, status queries, per-direction restarts, and health monitoring;
- Bots can be created per exchange account, trading pair, capital, and leverage;
- The strategy type (DCA / grid) acts as a unified identifier across the stack: frontend forms, backend storage, Freqtrade config generation, and position reporting all stay consistent.

Independent bot combinations can span multiple coins, strategies, and directions: when one coin trends one way, other coins or directions keep running independently, reducing reliance on any single market at the portfolio level. Global take-profit, stop-loss, trailing-stop, and long/short exposure-difference risk controls constrain the whole bot portfolio so a single bot's risk cannot grow unbounded.

> **Exchange position mode**: when a futures bot enables both Long and Short, the config enables Hedge Mode, and the exchange account must already be in dual-side position mode.

### Configurable parameters

Strategy parameters are managed through web forms and saved as reusable bot configs:

| Scope | Configurable content |
| --- |----------------------|
| Trading basics | Pairs, capital, stake amount, leverage, max open trades, candle timeframe, trading mode (spot/futures) |
| DCA bot | Entry indicators, layered adds, per-layer add amount, amount/percent mode, cooldown |
| Exit rules | ROI ladder, stop loss, DCA take-profit, TP/KDJ partial exits, time stop |
| Market protection | Higher-timeframe trend filter, pump protection, per-pair position cap |
| Grid bot | Price bounds, grid count, max open grids, arithmetic/geometric spacing, per-grid buy/reduce amount, launch mode, dynamic bounds, up/down trailing |
| Multi-factor mode | Volume/market-cap TopN, target count per direction, range strategy (7/30/90 days), concurrency and capital split, dynamic whitelist and refresh interval, per-pair take-profit |
| Grid hedge | Hedge scan range, same-group long/short legs, 50/50 capital split, joint take-profit switching, group-level joint risk control |
| Add pacing | Dynamic add step, add-size decay (anti-martingale), add cooldown, grid trend filter |
| Margin usage | Per-pair margin ratio and total-position margin ratio (auto-derived from per-pair ratio × max positions by default) |
| Pair selection | Manual pair selection, or multi-factor scanning for automatic pair selection (supported by both grid and DCA) |
| Instance risk | Per-bot take-profit, stop-loss, trailing stop, and auto-stop after trigger |
| Portfolio risk | Bot-level take/stop/trailing, joint take-profit, and long/short exposure difference limits |

Configuration flow:

```text
Web form → Save params → Generate bot/direction configs → Backtest → Start instance
```

### DCA bot

The DCA bot suits scenarios where you want to add in layers on price drawdowns and exit on a rebound:

- **Layered adds**: each next layer triggers on a price offset; supports automatic or manual levels;
- **Per-layer sizing**: every add layer can independently use a fixed amount or a percentage of the account, with different scales per level;
- **Flexible exits**: on take-profit, KDJ exit, or risk triggers, positions can be partially reduced by fixed amount, ratio, or target size — or fully closed;
- **Position control**: supports fixed amount or account percentage, with base amount, multiplier, max count, and cooldown;
- **Entry filters**: RSI, KDJ, MACD, EMA, and Bollinger Bands combinations;
- **Multi-level take-profit**: ROI ladder, floating-loss rebound take-profit, staged partial exits, and time stop;
- **Higher-timeframe protection**: 4h, 12h, 1d trend filters reduce counter-trend entries and adds;
- **Multi-factor pair selection**: can switch to scanner mode, where a multi-factor selector picks pairs automatically and dynamically replaces the whitelist on position rotation.

DCA uses limit-order logic; dry-run and backtests assume maker fees, while live trading follows actual exchange fills. The Long and Short directions share a single strategy config and run in separate Freqtrade processes.

### Grid bot

The grid bot supports three modes — manual single-pair, multi-factor multi-pair, and long/short hedge. Manual mode automatically buys low and sells high within a configured absolute price range, suited to ranges you are confident about; multi-factor mode lets the selector pick pairs dynamically, compute grid ranges automatically, and split capital across a max concurrency count; hedge mode creates long and short legs that trade the same pair in opposite directions.

- **Price range**: manual mode sets lower/upper bounds; multi-factor mode derives the range from scan results and offers aggressive (7d) / moderate (30d) / conservative (90d) range strategies computed independently from each pair's historical extremes;
- **Grid spacing**: arithmetic and geometric spacing algorithms, configurable grid count, and selectable candle timeframe (1m / 3m / 5m / 15m / 30m);
- **Dynamic grid**: anchored on current positions and executed grids rather than pre-placing all orders; as price runs toward the range edge, adjacent grids keep being generated and grid state updates on fills;
- **Grid trading**: longs add when price drops and reduce at the next grid level on the way up; shorts work in reverse;
- **Launch modes**: grid-triggered, trigger-price, and immediate start;
- **Position limits**: caps the number of simultaneously held grids and sizes each grid from capital and grid count; multi-factor mode splits capital by concurrency;
- **Range stop-loss & trailing**: clear positions when price breaks the lower/upper bound, or enable up/down trailing to shift the whole range one grid at a time;
- **Add pacing**: dynamic add step (widens spacing after consecutive adds), add-size decay (anti-martingale: smaller adds as depth grows), add cooldown (prevents immediate re-adds on a breakout), and a trend filter (avoids catching a falling knife in one-way moves);
- **Margin usage**: cap per-pair margin usage; multi-factor mode can also cap total-position margin usage (auto = per-pair ratio × max positions by default);
- **Grid preview**: the config page shows grid lines, spacing, expected per-grid profit, and estimated investment, with a warning when per-grid profit cannot cover fees.

#### Multi-factor mode parameters

Multi-factor mode manages scanning and runtime parameters in one panel:

- **Scan scope**: 24h volume TopN, market-cap TopN (0 disables the filter), result count, and per-direction target count;
- **Concurrency and capital**: max open trades equals the number of concurrent pairs; bot capital is split evenly across them, while per-pair take-profit and stop-loss stay independent;
- **Dynamic whitelist**: switch pairs on close or on a timer (refresh interval in hours; 0 means close-triggered only); entries are locked during a scan to avoid duplicate orders, and the whitelist updates automatically after a position closes;
- **Per-pair take-profit**: set a threshold by return rate or amount for each pair's cumulative round profit, then market-close that pair when reached; with the dynamic whitelist enabled, a new pair is scanned automatically;
- **Fair backtesting**: backtests prepare full-market scan data first, then select actually tradeable pairs at each historical timestamp instead of replaying today's ranking.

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

### Backtesting & data preparation

Backtests and historical data downloads are managed centrally by FreqHedge:

- Checks whether local candles cover the pair, timeframe, and timerange, and triggers downloads when data is missing;
- **Download preflight**: filters unsupported pairs (missing/delisted markets, non-USDT linear perpetuals, etc.) and shows the exclusion reasons in the UI;
- **Multi-factor backtests**: prepares full-market 4h scan data (historical selection snapshots) first, then downloads the backtest period for historically selected pairs; strict historical backtests require market-cap TopN to be disabled so current rankings are not substituted for historical ones;
- **Progress and logs**: counts download progress by data file, shows live logs, and supports cancellation;
- **Report download**: one-click TXT report from the results page, including summary metrics, wallet/strategy stats, per-pair and exit-reason tables, and per-trade order details (open/close price, fees, funding, stop-loss/take-profit, order fills);
- **Dual-leg hedge backtests**: hedge groups can backtest both long and short legs; with "joint take-profit switching" enabled, the run simulates historical pair switching and replays joint take-profit triggers, otherwise it backtests fixed single-pair long/short positions;
- Runs Freqtrade in the background without blocking web requests, with clear errors for config issues, missing data, process failures, and missing reports;
- Uses the same config as the bot, reducing divergence between backtest and live.

### Real-time monitoring & trade review

- Aggregates account, positions, realized PnL, and floating PnL across bots;
- Shows equity curve, return curve, margin, and risk exposure;
- Filter positions by bot, direction, and trading pair;
- The position table shows current return rate and target take-profit rate (ROI tier for DCA, estimated next reduce price for grid);
- Supports manual open/close and bot start/stop;
- Trade events are saved and mapped onto the K-line chart for locating each strategy action;
- Clicking a position jumps to the corresponding K-line chart with grid or DCA events rendered per strategy type.

### Unified risk control

Risk control computes "round returns" per bot, including both realized and floating PnL:

- Trigger take-profit or stop-loss by amount or return rate;
- Supports profit-drawdown and loss-direction trailing stops;
- Executes a full close on trigger and waits until positions are confirmed flat;
- Can auto-stop the bot after triggering, per config;
- Prevents the same risk condition from triggering repeatedly.

Beyond per-bot risk control, FreqHedge also supports **cross-bot joint take-profit**: realized and floating PnL of multiple independent bots are aggregated into a portfolio return, and all positions are closed uniformly once a target amount is reached. A grid hedge group can additionally enable "joint take-profit switching" to rescan and switch both legs to a new pair in sync after the joint close.

### Security & secrets

- **Authentication**: every API route except `/auth/*` and the `/` health check requires a valid JWT; strategy callbacks (dynamic whitelist scan, direction status, event reporting, range prefetch) are additionally allowed via the `X-Service-Token` header.
- **Exchange credentials at rest**: `apiSecret` and `passphrase` are encrypted with Fernet before being stored (`enc:v1:<ciphertext>`, key from `FREQHEDGE_ENCRYPTION_KEY`) and are masked in API responses — plaintext never leaves the backend.
- **Environment-driven configuration**: all secrets live in environment variables / `backend/.env` (see `.env.example`), never in source. `FREQHEDGE_SECRET_KEY` is mandatory; `FREQHEDGE_SERVICE_TOKEN`, `FREQHEDGE_RPC_JWT_SECRET`, and `FREQHEDGE_RPC_WS_TOKEN` fall back to random values for local dev but should be fixed in production so instance configs remain valid across restarts.
- **Login protection**: failed logins are rate-limited per IP + email.
- **Deployment hardening**: see [`docker/DEPLOY.md`](./docker/DEPLOY.md) for reverse proxy + HTTPS, bind-to-intranet/VPN-only guidance, port range avoidance, and running `dry_run` before connecting a live account.

## How it works

```text
┌────────────────────┐
│  Vue Web Console    │  Config / Dashboard / K-line / Backtest
└─────────┬──────────┘
          │ REST API
┌─────────▼──────────┐
│  FastAPI Service    │  bot / config / backtest / risk / monitoring
└────┬──────────┬────┘
     │          │
┌────▼─────┐ ┌──▼──────────────────┐
│ Local    │  │ Freqtrade Pool      │
│ data     │  │ one process per     │
│ (users/  │  │ bot × direction     │
│  events) │  │                     │
└──────────┘ └────────────────────┘
```

FreqHedge is built with Vue 3, FastAPI, SQLite, SQLAlchemy, APScheduler, and Freqtrade. It does not replace Freqtrade's trade execution — it provides the configuration, orchestration, observability, and risk-control layer. Strategy types are defined in a unified registry (`backend/app/core/strategy_registry.py`); adding a new bot type only requires registering its metadata, without touching the config generation or position reporting pipeline.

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
# Edit backend/.env: set at least FREQHEDGE_SECRET_KEY (openssl rand -hex 32)
# For production, also fix FREQHEDGE_SERVICE_TOKEN / FREQHEDGE_RPC_JWT_SECRET / FREQHEDGE_RPC_WS_TOKEN (>=32 chars)

docker compose up -d --build
```

Then open `http://<server-ip>:8080` (override with `WEB_PORT` in `.env`).

- The build shallow-clones the pinned upstream Freqtrade (see `freqtrade_version.txt`), applies `patches/freqtrade-core.patch`, then installs `backend/requirements.txt -c backend/constraints.txt` before the editable Freqtrade install — the same isolation as `install.ps1`, inside the image.
- Runtime data lives in named volumes (`backend-data`, `freqtrade-user-data`), so image rebuilds and container recreations do not lose saved bot configs or history.
- Code updates are **not** automatic: after `git pull`, run `docker compose up -d --build` again (the frontend is rebuilt as well).
- Only the web port is exposed; the backend (9000) and per-bot RPC ports (8100–8900) stay inside the Compose network.
- Full notes (reverse proxy + HTTPS, binding to VPN/intranet only, port-range conflicts, dry-run first): [`docker/DEPLOY.md`](./docker/DEPLOY.md).

### Windows local development

Install the following software:

- [Python 3.12.x](https://www.python.org/downloads/) (3.11 - 3.12 supported; check `Add Python to PATH` during install)
- [Node.js 20 LTS](https://nodejs.org/) (18+ supported) and [pnpm 10](https://pnpm.io/installation)
- [Git](https://git-scm.com/)

### Install dependencies

FreqHedge runs on a locally patched Freqtrade (hedge-mode position limits, backtest logging/progress, config encoding fixes). The upstream source is **not** vendored in this repo — clone it separately, check out the pinned version, apply `patches/`, then install editable:

```powershell
git clone --depth 1 https://github.com/typhonun/FreqHedge
cd FreqHedge

# One-command install: shallow-clone upstream freqtrade -> apply patches -> venv + deps -> backend/.env
powershell -ExecutionPolicy Bypass -File .\install.ps1

# Then fill at least these two values in the generated backend/.env (the script prints this too):
#   FREQHEDGE_SECRET_KEY=<random string, at least 32 chars>
#   FREQHEDGE_FREQTRADE_DIR=<absolute path to .\freqtrade-src>
notepad backend\.env
```

> **Notes**
> - `install.ps1` handles every failure-prone step: the pinned upstream version `2026.5.1` (see `freqtrade_version.txt`), already-applied-patch detection, venv + editable install, and frontend `pnpm install`. Re-running is safe (existing pieces are skipped).
> - Do NOT create a junction/symlink named `freqtrade` in this repo — that directory already exists (it holds the tracked `requirements.txt`) and the shortcut fails with “DirectoryNotEmpty”. Point the backend at the separate `freqtrade-src` checkout via `FREQHEDGE_FREQTRADE_DIR` (must be an **absolute** path).
> - A full `git clone` of this repo is ~170 MiB because its git history still contains the pre-de-vendoring snapshots; `--depth 1` above avoids downloading that history. A full freqtrade clone is ~800 MiB; the script uses `--depth 1 --branch 2026.5.1` to fetch only the pinned version.
> - Manual equivalent without the script: `git clone --depth 1 --branch 2026.5.1 https://github.com/freqtrade/freqtrade.git freqtrade-src` → inside the checkout `git apply patches\freqtrade-core.patch` → `py -3.12 -m venv venv` and activate → `pip install -r backend\requirements.txt -c backend\constraints.txt && pip install -e .\freqtrade-src` → copy `.env.example` to `backend/.env` and fill the two values above → `cd frontend; pnpm install`.

> Strategies live in `strategies/` at the repo root (single source of truth). The backend copies them into `<FREQTRADE_DIR>/user_data/strategies/` on startup, before generating configs, and before launching bots — no manual linking step needed. If you fork and modify strategies, edit files under `strategies/` only. The same pure grid/ROI math is shared with backend `position_grid` and frontend `gridMath.js` and pinned by `tests/golden/grid_math_cases.json`.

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

Open http://localhost:5173 in your browser to enter the FreqHedge console. When creating a bot, choose the DCA or grid strategy, then configure pairs, direction, capital, and strategy parameters; grid strategies can run in manual, multi-factor, or hedge mode.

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

### Testing & CI

The test suite pins shared math and key invariants; both jobs run on every push/PR via [`.github/workflows/ci.yml`](./.github/workflows/ci.yml):

```bash
# Backend + strategy golden tests (shared cases in tests/golden/grid_math_cases.json)
python -m pip install -r backend/requirements-dev.txt
python -m pytest tests/ -q

# Frontend: lint (zero-error gate), vitest golden alignment, production build
cd frontend
pnpm lint
pnpm test
pnpm build
```

- `tests/test_grid_golden_backend.py` and `tests/test_grid_golden_strategy.py` validate backend `position_grid` helpers and strategy `pure_*` functions against the shared golden JSON; `frontend/src/config/__tests__/gridMath.spec.js` validates the frontend `gridMath.js` triple against the same file, keeping the three implementations in lockstep.
- `tests/test_hedge_backtest_smoke.py` checks that the shallow-copy dual-leg signal frames used by `HedgeGridBacktest` produce identical results to full deep copies.
- CI backend job runs `pip check` against `backend/requirements.txt -c backend/constraints.txt` and then pytest; frontend job installs with `pnpm install --frozen-lockfile`, then runs lint, test, and build. Backend dependencies are pinned by `backend/requirements.txt` (direct deps) + `backend/constraints.txt` (exact transitive versions); test-only deps live in `backend/requirements-dev.txt`.

## Project Structure

```text
FreqHedge/
├── backend/
│   ├── app/api/                 # bot, backtest, chart, position, risk, combo, scanner, log, exchange, auth endpoints
│   ├── app/services/            # bot/config/process/risk/RPC services; backtest_* split; position_* split
│   │   ├── backtest_job.py      # backtest job lifecycle and progress
│   │   ├── backtest_data.py     # local data checks and download helpers
│   │   ├── backtest_config.py   # config interpretation, preflight, hedge plan
│   │   ├── backtest_scanner.py  # historical scanner snapshots
│   │   ├── backtest_report.py   # report parsing and generation
│   │   ├── position_account.py  # account aggregation, equity/profit metrics
│   │   ├── position_profit.py   # closed/archived profit summaries
│   │   ├── position_grid.py     # grid TP ROI and shared grid math helpers
│   │   ├── bot_validation.py    # payload validation and normalization
│   │   └── bot_hedge.py         # hedge group helpers
│   ├── app/core/                # strategy registry, defaults, config management, crypto, strategy sync
│   ├── app/models/              # users, trade events, profit/equity snapshots, archived bot/trade/profit
│   ├── app/scheduler/           # APScheduler equity/profit history jobs
│   ├── config/settings.py       # env-driven paths and runtime config (no hardcoded secrets)
│   ├── scripts/                 # one-off scripts (e.g. migrate_encrypt_secrets.py)
│   ├── requirements.txt         # direct backend dependencies (ranges)
│   ├── constraints.txt          # exact transitive dependency versions
│   └── requirements-dev.txt     # test-only dependencies (pytest)
├── frontend/
│   ├── src/
│   │   ├── features/            # dashboard, strategy config, multi-factor/hedge scanner and other feature modules
│   │   ├── views/               # dashboard, positions, charts, bot and settings pages
│   │   ├── config/              # frontend strategy registry, defaults, gridMath.js, golden vitest specs
│   │   ├── api/                 # backend API wrappers (relative paths in production)
│   │   └── stores/              # Pinia state management
│   ├── vitest.config.js
│   └── pnpm-workspace.yaml      # pnpm build-script approvals
├── strategies/                  # DCA/grid strategy bases, direction strategies, event recorder (source of truth)
│   ├── DcaTpBotBase.py          # DCA bot base strategy (+ pure_* math helpers)
│   ├── GridBotBase.py           # grid bot base strategy (+ pure_* math helpers)
│   ├── HedgeGridBacktest.py     # dual-leg hedge backtest strategy
│   ├── core/config_manager.py   # shared strategy DB/KV access
│   └── config_template.json     # Freqtrade config template
├── patches/                     # Local patches applied to upstream freqtrade (see patches/README.md)
├── tests/                       # pytest suite + shared golden cases (tests/golden/grid_math_cases.json)
├── pytest.ini                   # pytest config (pythonpath=backend)
├── docker/
│   ├── Dockerfile               # Multi-stage image build (frontend + backend + patched Freqtrade)
│   ├── nginx.conf               # Static hosting + API reverse proxy (route-prefix regex)
│   └── DEPLOY.md                # Server deployment guide (Docker & bare metal)
├── docker-compose.yml           # One-command Docker deployment (named data volumes)
├── install.ps1                  # Windows local-development installer
├── install.sh                   # Linux bare-metal installer (install.ps1 equivalent)
├── freqtrade_version.txt        # Pinned upstream freqtrade version
├── freqtrade/                   # tracked upstream requirements reference only (see Quick Start)
├── freqtrade-src/               # pinned upstream checkout (created by installers, not tracked)
│   └── user_data/bots/{bot_id}/ # per-instance configs, logs and trade databases (runtime-generated)
├── DATABASE_DESIGN.md           # Storage layout, tables, JSON columns and file stores
├── CORE_WORKFLOWS.md            # End-to-end flows with file/function pointers
└── .github/workflows/ci.yml     # CI: backend (pip check + pytest) and frontend (lint + test + build)
```

## Disclaimer

FreqHedge is intended for software engineering practice, quantitative research, and learning exchange. It does not guarantee any returns and is not investment advice. Cryptocurrency trading carries high risk; users bear full responsibility for their API keys, funds, strategies, and trading outcomes.

If FreqHedge helps you, a Star is appreciated.
