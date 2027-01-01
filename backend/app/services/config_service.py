# backend/app/services/config_service.py
import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from config.settings import (
    FREQTRADE_DIR,
    AUTH_USER,
    AUTH_PASSWORD,
    RPC_JWT_SECRET,
    RPC_WS_TOKEN,
    CONFIG_TEMPLATE,
)
from app.core.defaults import (
    BOT_DEFAULTS,
    RISK_DEFAULTS,
    normalize_grid_trend_filter,
    normalize_hedge_tp_config,
)
from app.core.crypto import decrypt_account
from app.core.strategy_registry import get_strategy, strategy_class

FREQTRADE_ROOT = Path(FREQTRADE_DIR)
USER_DATA = FREQTRADE_ROOT / "user_data"
BOTS_DIR = USER_DATA / "bots"
# 模板唯一事实来源在 strategies/config_template.json（见 settings.CONFIG_TEMPLATE）
BASE_TEMPLATE = Path(CONFIG_TEMPLATE)
BASE_LONG = BASE_TEMPLATE
BASE_SHORT = BASE_TEMPLATE


class ConfigService:

    # ================== 多实例配置生成 ==================
    @staticmethod
    def _restrict_file_permissions(path: Path):
        """实例 config 含明文 exchange secret：尽力设为仅当前用户可读写（Windows 上为 best-effort）。"""
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass

    @staticmethod
    def _write_json_atomic(path: Path, data: dict):
        """写唯一临时文件后原子替换，避免进程中断留下半截 JSON 导致实例无法启动。"""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=True)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def sync_rpc_auth_config(bot_id: int, side: str) -> bool:
        """把当前运行期 RPC 凭据同步进已生成的实例配置（保留其它字段）。

        用于后端重启/密钥轮换后，在拉起或重启实例前修正 api_server 口令漂移；
        配置文件不存在时返回 False，由调用方按原逻辑处理缺失配置。
        """
        path = ConfigService.config_path(bot_id, side)
        if not path.exists():
            return False
        cfg = ConfigService.read_json(path)
        if not isinstance(cfg, dict):
            return False
        api = cfg.setdefault("api_server", {})
        if not isinstance(api, dict):
            return False
        updates = {
            "username": AUTH_USER,
            "password": AUTH_PASSWORD,
            "jwt_secret_key": RPC_JWT_SECRET,
            "ws_token": RPC_WS_TOKEN,
        }
        changed = False
        for key, value in updates.items():
            if api.get(key) != value:
                api[key] = value
                changed = True
        if changed:
            ConfigService._write_json_atomic(path, cfg)
            ConfigService._restrict_file_permissions(path)
        return True

    @staticmethod
    def derive_pair_selection_mode(
        strategy_type: str,
        grid_config=None,
        pairs=None,
        long_config=None,
        short_config=None,
    ) -> str:
        """由策略参数推导选币模式（manual / scanner / hedge）。

        实盘（build_payload_from_bot）与回测（backtest_config._build_config_for_backtest）
        共用本函数，避免回测 payload 漏传 pairSelectionMode 导致弹性仓位被误关。
        """
        strategy_type = strategy_type or "dca"
        pairs = pairs or []
        if strategy_type == "grid":
            grid = (
                grid_config.get("grid")
                if isinstance(grid_config, dict) and isinstance(grid_config.get("grid"), dict)
                else grid_config
            )
            if not isinstance(grid, dict):
                return "manual"
            if grid.get("hedge_mode"):
                return "hedge"
            if (
                grid.get("smart_range_mode")
                or grid.get("dynamic_whitelist")
                or grid.get("scanner_accumulate")
                or len(pairs) > 1
            ):
                return "scanner"
            return "manual"
        for cfg in (long_config, short_config):
            if (
                isinstance(cfg, dict)
                and str((cfg.get("pair_switch") or {}).get("mode", "")).lower() == "scanner"
            ):
                return "scanner"
        return "manual"

    @staticmethod
    def build_payload_from_bot(bot: dict) -> dict:
        """由 bots 表记录重建 generate_configs 所需 payload。

        包含解密后的账户快照与策略参数，避免重建配置时丢字段或回退默认值。
        """
        strategy_type = bot.get("strategyType") or "dca"
        grid_config = bot.get("gridConfig") or {}

        pair_selection = ConfigService.derive_pair_selection_mode(
            strategy_type,
            grid_config,
            bot.get("pair") or [],
            bot.get("longConfig"),
            bot.get("shortConfig"),
        )

        risk = {
            key: (RISK_DEFAULTS[key] if bot.get(key) is None else bot.get(key))
            for key in RISK_DEFAULTS
        }
        payload = {
            "base": {
                "name": bot.get("name") or f"bot{bot.get('id')}",
                "pair": bot.get("pair") or [],
                "capital": bot.get("capital", BOT_DEFAULTS["capital"]),
                "stakeAmount": bot.get("stakeAmount", BOT_DEFAULTS["stakeAmount"]),
                "leverage": bot.get("leverage", BOT_DEFAULTS["leverage"]),
                "maxOpenTrades": bot.get("maxOpenTrades", BOT_DEFAULTS["maxOpenTrades"]),
                "dryRun": bot.get("dryRun", BOT_DEFAULTS["dryRun"]),
                "enableLong": bot.get("enableLong", BOT_DEFAULTS["enableLong"]),
                "enableShort": bot.get("enableShort", BOT_DEFAULTS["enableShort"]),
                "hedgeMode": bot.get("hedgeMode", BOT_DEFAULTS["hedgeMode"]),
                "exchangeAccountId": bot.get("exchangeAccountId"),
                "exchangeAccount": bot.get("exchangeAccountJson") or {},
                "tradingMode": bot.get("tradingMode", BOT_DEFAULTS["tradingMode"]),
                "marginMode": bot.get("marginMode", BOT_DEFAULTS["marginMode"]),
                "strategyType": strategy_type,
                "pairSelectionMode": pair_selection,
            },
            "risk": risk,
            "longConfig": bot.get("longConfig") or {},
            "shortConfig": bot.get("shortConfig") or {},
            "gridConfig": bot.get("gridConfig") or {},
        }
        # 兼容未来新策略类型：把 extraConfig 中的策略字段一并带回
        extra = bot.get("extraConfig")
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except Exception:
                extra = {}
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key not in payload:
                    payload[key] = value
        meta = get_strategy(strategy_type)
        for key in (meta.get("config_key"), meta.get("extra_config_key")):
            if key and key not in payload:
                payload[key] = bot.get(key) or {}
        return payload

    @staticmethod
    def regenerate_bot_configs(bot_id: int) -> bool:
        """按数据库当前记录与运行期密钥重新生成实例配置（401 自动恢复用）。"""
        from app.services.bot_manager import BotManager

        bot = BotManager.get(bot_id)
        if not bot:
            return False
        payload = ConfigService.build_payload_from_bot(bot)
        ConfigService.generate_configs(bot_id, payload)
        return True

    @staticmethod
    def generate_configs(bot_id: int, payload: dict):
        # 生成实例配置前先把根目录 strategies/ 同步进 freqtrade，保证策略文件为最新
        try:
            from app.core.strategy_sync import sync_strategies
            sync_strategies()
        except Exception as e:
            print(f"[config] 策略同步失败（非致命）: {e}")
        bot_dir = BOTS_DIR / str(bot_id)
        bot_dir.mkdir(parents=True, exist_ok=True)
        (bot_dir / "logs").mkdir(exist_ok=True)

        base = payload["base"]
        enable_long = bool(base.get("enableLong", True))
        enable_short = bool(base.get("enableShort", False))
        strategy_type = base.get("strategyType") or "dca"

        # ★ 从注册表拿元信息
        meta = get_strategy(strategy_type)

        long_path = bot_dir / f"config_bot{bot_id}_long.json"
        short_path = bot_dir / f"config_bot{bot_id}_short.json"

        # ---------- 1. 写需要的 ----------
        if enable_long:
            sp = (
                payload.get(meta["config_key"])
                or (payload.get(meta["extra_config_key"]) if meta.get("extra_config_key") else None)
                or {}
            )
            cfg = ConfigService._build_config(
                bot_id=bot_id,
                side="long",
                base=base,
                strategy_params=sp,
                strategy_type=strategy_type,
                template=BASE_TEMPLATE,
            )
            ConfigService._write_json_atomic(long_path, cfg)
            ConfigService._restrict_file_permissions(long_path)

        if enable_short:
            sp = (
                (payload.get(meta["extra_config_key"]) if meta.get("extra_config_key") else None)
                or payload.get(meta["config_key"])
                or {}
            )
            cfg = ConfigService._build_config(
                bot_id=bot_id,
                side="short",
                base=base,
                strategy_params=sp,
                strategy_type=strategy_type,
                template=BASE_TEMPLATE,
            )
            ConfigService._write_json_atomic(short_path, cfg)
            ConfigService._restrict_file_permissions(short_path)

        # ---------- 2. 删多余的 ----------
        if not enable_long and long_path.exists():
            try:
                long_path.unlink()
                print(f"[config] 删除多余文件: {long_path.name}")
            except Exception as e:
                print(f"[config] 删除失败 {long_path}: {e}")

        if not enable_short and short_path.exists():
            try:
                short_path.unlink()
                print(f"[config] 删除多余文件: {short_path.name}")
            except Exception as e:
                print(f"[config] 删除失败 {short_path}: {e}")

        print(f"[config] 最终生成结果: enable_long={enable_long}, enable_short={enable_short}")
        print(f"[config] long文件: {long_path.exists()}, short文件: {short_path.exists()}")

    @staticmethod
    def resolve_config_path(bot_id: int, side: str) -> Optional[Path]:
        p = BOTS_DIR / str(bot_id) / f"config_bot{bot_id}_{side}.json"
        return p if p.exists() else None

    @staticmethod
    def _build_config(bot_id, side, base, strategy_params, strategy_type, template,
                      port=None, db_file=None):
        cfg = ConfigService.read_json(template)
        if port is None:
            port = ConfigService._get_port(bot_id, side)
        if db_file is None:
            db_file = (
                Path(FREQTRADE_DIR)
                / f"user_data/bots/{bot_id}/tradesv3_bot{bot_id}_{side}.sqlite"
            )
        db_file = Path(db_file).as_posix()

        cfg["db_url"] = f"sqlite:///{db_file}"
        cfg["api_server"]["listen_port"] = port
        cfg["api_server"]["CORS_origins"] = ["*"]
        # RPC 账号/密钥与后端 FreqtradeClient 保持一致（来自环境变量，见 settings.py）
        # 注意：模板内的占位符（REPLACE_WITH_*）长度不足 32 会被 freqtrade schema
        # 以 minLength 拒绝并使进程无法启动，这里必须无条件覆盖为真实值。
        cfg["api_server"]["username"] = AUTH_USER
        cfg["api_server"]["password"] = AUTH_PASSWORD
        cfg["api_server"]["jwt_secret_key"] = RPC_JWT_SECRET
        cfg["api_server"]["ws_token"] = RPC_WS_TOKEN

        cfg["bot_id"] = bot_id
        cfg["side"] = side

        if strategy_type == "grid":
            # 网格策略：追求极速成交，必须市价单
            cfg["order_types"] = {
                "entry": "market",
                "exit": "market",
                "stoploss": "market",
                "position_adjustment": "market",
                "stoploss_on_exchange": False
            }
            # 市价单不需要超时撤单机制
            cfg.pop("unfilledtimeout", None)
        else:
            # DCA / 趋势等其它策略：默认限价单，降低滑点
            cfg["order_types"] = {
                "entry": "limit",
                "exit": "limit",
                "stoploss": "limit",
                "position_adjustment": "limit",
                "stoploss_on_exchange": False
            }
            cfg["unfilledtimeout"] = {
                "entry": 10,
                "exit": 10,
                "exit_timeout_count": 0,
                "unit": "minutes"
            }

        strategy_cls = strategy_class(strategy_type, side)
        if strategy_cls is None:
            raise ValueError(f"未知策略类型: {strategy_type}/{side}")
        cfg["strategy"] = strategy_cls

        cfg["dry_run"] = bool(base.get("dryRun", BOT_DEFAULTS["dryRun"]))
        cfg["dry_run_wallet"] = base["capital"]

        # ★★★ stake_amount 计算（策略相关）★★★
        capital = float(base.get("capital", BOT_DEFAULTS["capital"]) or BOT_DEFAULTS["capital"])
        if strategy_type == "grid":
            grid_cfg = (strategy_params or {}).get("grid") or {}
            grid_count = int(grid_cfg.get("grid_count", 20) or 20)
            max_open = int(base.get("maxOpenTrades", 1) or 1)  # ★ 新增读取并发数

            # 多因子模式下，按交易对总数或并发数均摊
            is_scanner = bool(grid_cfg.get("smart_range_mode")) or len(base.get("pair") or []) > 1
            actual_capital = capital / max_open if is_scanner else capital

            amount_per_grid = float(grid_cfg.get("amount_per_grid", 0) or 0)
            if amount_per_grid > 0:
                stake_amount = amount_per_grid
            else:
                stake_amount = actual_capital / max(1, grid_count)

            cfg["stake_amount"] = round(stake_amount, 8)
            print(f"[config] grid stake_amount = {cfg['stake_amount']} "
                  f"(capital={capital}, grid_count={grid_count})")
        else:
            cfg["stake_amount"] = base.get("stakeAmount", BOT_DEFAULTS["stakeAmount"])

        trading_mode = str(base.get("tradingMode", BOT_DEFAULTS["tradingMode"])).lower()
        if trading_mode in ("future", "contract", "swap"):
            trading_mode = "futures"
        elif trading_mode != "futures":
            trading_mode = "spot"
        margin_mode = base.get("marginMode", BOT_DEFAULTS["marginMode"])

        cfg["trading_mode"] = trading_mode

        if trading_mode == "futures":
            cfg["margin_mode"] = margin_mode
            leverage = float(base.get("leverage", BOT_DEFAULTS["leverage"]) or BOT_DEFAULTS["leverage"])
            cfg["leverage"] = min(100.0, max(1.0, leverage))
            # Hedge mode is mandatory: the Binance futures account runs
            # dual-side position mode, where every order must carry
            # positionSide. Forcing it unconditionally prevents stale UI
            # payloads (hedgeMode=false) or whitelist hot-reloads from
            # regenerating configs that crash freqtrade at startup.
            cfg["hedge_mode"] = True
            if base.get("hedgeMode") is False:
                print("[config] hedgeMode=false ignored: account uses dual-side position mode, forcing hedge_mode=true")
        else:
            cfg.pop("margin_mode", None)
            cfg["leverage"] = 1
            cfg.pop("hedge_mode", None)
        max_open_trades = int(base.get("maxOpenTrades", BOT_DEFAULTS["maxOpenTrades"]))
        pair_sel = str(base.get("pairSelectionMode", "") or "").lower()
        if not pair_sel:
            # 兜底：调用方未显式传 pairSelectionMode 时按策略参数推导（与实盘同口径）
            if strategy_type == "grid":
                pair_sel = ConfigService.derive_pair_selection_mode(
                    strategy_type, strategy_params, base.get("pair") or []
                )
            else:
                pair_sel = ConfigService.derive_pair_selection_mode(
                    strategy_type,
                    None,
                    base.get("pair") or [],
                    long_config=strategy_params,
                    short_config=strategy_params,
                )
        if strategy_type == "grid":
            # 趋势过滤完全耦合：生成配置时归一化，保证经 API/回测/重启生成的
            # freqtrade 配置中动量层与 EMA 结构层子开关始终与总开关同值。
            grid_params = (strategy_params or {}).get("grid") if isinstance(strategy_params, dict) else None
            if isinstance(grid_params, dict):
                normalize_grid_trend_filter(grid_params)
                normalize_hedge_tp_config(grid_params)
            # 弹性仓位仅对多因子（扫描）模式开放；手动/对冲模式强制关闭（前端也会隐藏）
            elastic = grid_params.get("elastic_slots") if isinstance(grid_params, dict) else None
            if isinstance(elastic, dict) and elastic.get("enable") and pair_sel != "scanner":
                print(f"[config] 弹性仓位仅支持多因子(scanner)模式，pairSelectionMode={pair_sel}，已强制关闭")
                elastic = dict(elastic)
                elastic["enable"] = False
                grid_params["elastic_slots"] = elastic
            if isinstance(elastic, dict) and bool(elastic.get("enable")):
                try:
                    expand = max(0, int(float(elastic.get("max_expand", 2) or 0)))
                except (TypeError, ValueError):
                    expand = 0
                base_max = max(1, max_open_trades)
                elastic["base_max_open"] = base_max
                grid_params["elastic_slots"] = elastic
                max_open_trades = base_max + expand
                print(
                    f"[config] 弹性仓位启用：max_open_trades={max_open_trades} "
                    f"(基数={base_max} + 扩张上限={expand})"
                )
        cfg["max_open_trades"] = max_open_trades
        cfg["tradable_balance_ratio"] = 0.99
        cfg["reduce_df_footprint"] = True
        cfg["bot_name"] = f"{base['name']}-{side}"

        meta = get_strategy(strategy_type)
        # 优先使用策略参数里用户配置的 K 线周期（如 gridConfig.timeframe），
        # 其次才用注册表元信息；freqtrade StrategyResolver 最终会以
        # strategy.timeframe（property/类属性）回写 config["timeframe"]。
        cfg_tf = (strategy_params or {}).get("timeframe")
        if cfg_tf:
            cfg["timeframe"] = cfg_tf
        elif meta.get("timeframe"):
            cfg["timeframe"] = meta["timeframe"]

        cfg.setdefault("exchange", {})
        # 多因子选择结果在前端可能带有方向等展示字段，配置文件只需要交易对名称。
        pairs = [
            item.get("name") if isinstance(item, dict) else item
            for item in (base.get("pair") or [])
        ]
        pairs = [
            pair for pair in pairs if isinstance(pair, str) and pair
        ]
        # 多因子手选常驻白名单（非对冲网格按方向）：始终并入 pair_whitelist，
        # 保证 freqtrade 订阅并分析这些交易对（否则策略收不到其行情）。
        if strategy_type == "grid" and pair_sel == "scanner":
            grid_params = (
                (strategy_params or {}).get("grid")
                if isinstance(strategy_params, dict)
                else None
            )
            if not isinstance(grid_params, dict):
                grid_params = strategy_params if isinstance(strategy_params, dict) else {}
            if not bool((grid_params or {}).get("hedge_mode")):
                pinned_key = "pinned_pairs_short" if side == "short" else "pinned_pairs"
                raw_pinned = (grid_params or {}).get(pinned_key)
                if isinstance(raw_pinned, (list, tuple)):
                    for item in raw_pinned:
                        name = item.get("name") if isinstance(item, dict) else item
                        if isinstance(name, str) and name and name not in pairs:
                            pairs.append(name)
        if not pairs and pair_sel == "hedge":
            # 对冲模式白名单由 hedge_group_whitelist_{组} 快照动态下发，但
            # freqtrade StaticPairList 仍需至少一个交易对才能启动。优先用组
            # 快照做启动白名单：dp 只分析该列表内的 pair，而两腿成对开仓的
            # 就绪探测依赖 dp 数据，空列表会导致永远无法发布就绪记录。
            hedge_grid = (
                (strategy_params or {}).get("grid")
                if isinstance(strategy_params, dict)
                else None
            )
            grp = str((hedge_grid or {}).get("hedge_group") or "")
            if grp:
                try:
                    from app.db import get_conn as _get_kv_conn
                    conn = _get_kv_conn()
                    try:
                        row = conn.execute(
                            "SELECT value FROM bot_kv WHERE key=?",
                            (f"hedge_group_whitelist_{grp}",),
                        ).fetchone()
                    finally:
                        conn.close()
                    if row is not None:
                        snap_raw = row["value"] if hasattr(row, "keys") else row[0]
                        snap = json.loads(snap_raw) if snap_raw else None
                        wl = snap.get("whitelist") if isinstance(snap, dict) else None
                        if isinstance(wl, list):
                            pairs = [p for p in wl if isinstance(p, str) and p]
                except Exception as e:
                    print(f"[config] 读取对冲组白名单快照失败 group={grp}: {e}")
        if not pairs and pair_sel in ("scanner", "hedge"):
            # Freqtrade's StaticPairList requires at least one configured symbol.
            # The strategy-side empty whitelist state blocks this bootstrap pair
            # until the dynamic scanner publishes real candidates.
            trading_mode = str(base.get("tradingMode", "futures")).lower()
            pairs = ["BTC/USDT" if trading_mode == "spot" else "BTC/USDT:USDT"]
        cfg["exchange"]["pair_whitelist"] = pairs

        # exchangeAccount 可能来自 DB 读取（已解密）或前端直传（明文/脱敏值）。
        # 若为脱敏占位 "***"，说明前端未回填密钥，改用库中记录解密后注入全新配置。
        acct = decrypt_account(base.get("exchangeAccount") or {})
        if (acct.get("apiSecret") in (None, "", "***")) and bot_id:
            try:
                from app.services.bot_manager import BotManager as _BM
                stored = (_BM.get(bot_id) or {}).get("exchangeAccountJson") or {}
                if stored.get("apiSecret") and stored.get("apiSecret") != "***":
                    acct = decrypt_account(stored)
            except Exception as e:
                print(f"[config] 读取库中交易所账户失败 bot={bot_id}: {e}")
        if acct.get("exchange"):
            cfg["exchange"]["name"] = acct["exchange"]
            cfg["exchange"]["key"] = acct.get("apiKey", "") or ""
            cfg["exchange"]["secret"] = acct.get("apiSecret", "") or ""
            if acct.get("passphrase"):
                cfg["exchange"]["password"] = acct["passphrase"]
            cfg["exchange"].setdefault("ccxt_config", {})
            cfg["exchange"].setdefault("ccxt_async_config", {})
            # 修复：setdefault({}) 后必须补齐限速键，否则 ccxt 用默认
            # rateLimit(~50ms) 在全市场下载时瞬间打满 IP 2400次/分钟，
            # 多进程再叠加即 429。统一 200ms(5次/秒/进程) 保守值。
            cfg["exchange"]["ccxt_config"].setdefault("enableRateLimit", True)
            cfg["exchange"]["ccxt_async_config"].setdefault("enableRateLimit", True)
            cfg["exchange"]["ccxt_async_config"].setdefault("rateLimit", 200)

        if not cfg["exchange"].get("name"):
            cfg["exchange"]["name"] = "binance"
            cfg["exchange"].setdefault("key", "")
            cfg["exchange"].setdefault("secret", "")
            cfg["exchange"].setdefault("ccxt_config", {"enableRateLimit": True})
            cfg["exchange"].setdefault("ccxt_async_config", {"enableRateLimit": True, "rateLimit": 200})
            print("[config] exchange.name 为空，回退到 binance")

        if meta["inject_mode"] == "single":
            cfg["custom_params"] = {
                "bot_id": bot_id,
                "strategyType": strategy_type,
                "config": strategy_params,
            }
        else:
            cfg["custom_params"] = {
                "bot_id": bot_id,
                "strategyType": strategy_type,
                side: strategy_params,
            }

        print(f"[config] custom_params = {json.dumps(cfg['custom_params'], ensure_ascii=False)[:500]}")

        return cfg

    # ────────────── 路径 helper（保持原样）──────────────
    @staticmethod
    def config_path(bot_id: int, side: str) -> Path:
        return BOTS_DIR / str(bot_id) / f"config_bot{bot_id}_{side}.json"

    @staticmethod
    def log_path(bot_id: int, side: str | None = None) -> Path:
        """
        bot 策略日志路径。

        规则：
          - 只跑一个 side 时 → bots/{bot_id}/logs/strategy.log
          - 同时跑两个 side → bots/{bot_id}/logs/strategy_long.log / strategy_short.log
                              （避免两个进程写同一文件导致锁冲突）
        """
        log_dir = BOTS_DIR / str(bot_id) / "logs"

        # 读该 bot 的 enableLong / enableShort，决定文件名
        try:
            from app.services.bot_manager import BotManager
            bot = BotManager.get(bot_id) or {}
            enable_long = bool(bot.get("enableLong"))
            enable_short = bool(bot.get("enableShort"))
        except Exception:
            enable_long, enable_short = True, False

        # 双方向 → 带 side 后缀；单方向 → 统一 strategy.log
        if enable_long and enable_short and side:
            return log_dir / f"strategy_{side}.log"
        return log_dir / "strategy.log"

    @staticmethod
    def db_path(bot_id: int, side: str) -> Path:
        return BOTS_DIR / str(bot_id) / f"tradesv3_bot{bot_id}_{side}.sqlite"

    @staticmethod
    def _get_port(bot_id, side):
        from app.services.bot_manager import BotManager
        bot = BotManager.get(bot_id)
        if not bot or not bot.get("port"):
            raise ValueError(f"bot {bot_id} 没有分配端口，请检查 DB 完整性")
        base = int(bot["port"])
        return base if side == "long" else base + 1

    @staticmethod
    def remove_bot_dir(bot_id: int, retries: int = 5, retry_delay: float = 0.5):
        import shutil
        import time
        bot_dir = BOTS_DIR / str(bot_id)
        if not bot_dir.exists():
            return

        for attempt in range(1, retries + 1):
            try:
                shutil.rmtree(bot_dir)
                print(f"[config] 已删除 bot 目录: {bot_dir}")
                return
            except PermissionError as e:
                print(f"[config] 删除失败（{attempt}/{retries}）: {e}")
                time.sleep(retry_delay * attempt)

        print(f"[config] 重试失败，降级忽略错误删除: {bot_dir}")
        shutil.rmtree(bot_dir, ignore_errors=True)
        if bot_dir.exists():
            print(f"[config] 警告：目录残留，请手动清理 {bot_dir}")

    @staticmethod
    def read_json(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def write_json(path, data):
        ConfigService._write_json_atomic(Path(path), data)

    @staticmethod
    def update_whitelist(bot_id: int, side: str, new_pairs: list, strict_reload: bool = False):
        """
        动态更新白名单并热更新配置
        用于动态白名单模式：平仓后自动替换为新的交易对

        strict_reload=True 时返回 freqtrade 热重载是否成功（失败由上层决定是否重启兜底）；
        默认仍返回 True（配置已落盘，兼容旧调用方）。
        """
        from app.services.bot_manager import BotManager
        from app.services.freqtrade_client import FreqtradeClient
        from app.services.process_service import ProcessService

        # 1. 获取 bot 信息
        bot = BotManager.get(bot_id)
        if not bot:
            raise ValueError(f"Bot {bot_id} not found")

        # 2. 由 DB 记录重建完整 payload（保留选币模式/风控/账户/extraConfig 等字段）
        # 手选常驻白名单（非对冲网格按方向）永不因换币被移出配置白名单
        bot_grid = ((bot.get("gridConfig") or {}).get("grid") or {})
        if not bool(bot_grid.get("hedge_mode")):
            raw_pinned = bot_grid.get(
                "pinned_pairs_short" if side == "short" else "pinned_pairs"
            )
            if isinstance(raw_pinned, (list, tuple)):
                merged = list(new_pairs or [])
                for item in raw_pinned:
                    name = item.get("name") if isinstance(item, dict) else item
                    if isinstance(name, str) and name and name not in merged:
                        merged.append(name)
                new_pairs = merged
        bot_for_payload = dict(bot)
        bot_for_payload["pair"] = new_pairs
        bot_data = ConfigService.build_payload_from_bot(bot_for_payload)

        # 3. 更新数据库中的 pair 列表并生成配置；生成失败时回滚 DB 与原配置
        from app.services.bot_manager import _conn
        old_row = BotManager.snapshot_bot_row(bot_id)
        try:
            with _conn() as c:
                c.execute(
                    "UPDATE bots SET pair=?, updatedAt=datetime('now') WHERE id=?",
                    (json.dumps(new_pairs), bot_id)
                )
                c.commit()
            ConfigService.generate_configs(bot_id, bot_data)
        except Exception:
            if old_row:
                try:
                    BotManager.restore_bot_row(bot_id, old_row)
                except Exception as e:
                    print(f"[config] 白名单更新失败后回滚 DB 失败 bot={bot_id}: {e}")
                try:
                    ConfigService.regenerate_bot_configs(bot_id)
                except Exception as e:
                    print(f"[config] 白名单更新失败后恢复旧配置失败 bot={bot_id}: {e}")
            raise

        # 4. 热更新 freqtrade 配置
        reload_ok = True
        try:
            freqtrade_url = ProcessService.get_freqtrade_url(bot_id, side)
            if freqtrade_url:
                FreqtradeClient.reload_config(freqtrade_url)
                print(f"[config] 热更新白名单成功: bot_id={bot_id}, side={side}, pairs={new_pairs}")
        except Exception as e:
            # 数据库和 json 配置文件已经落盘，热重载失败交给上层 restart 兜底
            reload_ok = False
            print(f"[config] 热更新白名单失败（将由重启生效）: {e}")
        return reload_ok if strict_reload else True