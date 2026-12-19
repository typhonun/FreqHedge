# backend/app/api/bots.py
from fastapi import APIRouter, Depends, HTTPException, Query
from app.api.auth import get_service_or_current_user
from pydantic import BaseModel
from typing import Optional
from concurrent.futures import ThreadPoolExecutor
from pydantic import model_validator, Field

from app.services.bot_manager import BotManager
from app.services.position_service import PositionService
from app.database import SessionLocal
from app.models.archived_bot import ArchivedBot
from app.models.archived_profit import ArchivedProfit
from app.services.config_service import ConfigService
from app.core.defaults import BOT_DEFAULTS, RISK_DEFAULTS, normalize_grid_trend_filter
from app.core.strategy_registry import get_strategy
from app.services.exchange_service import ExchangeService
from app.core.config_manager import ConfigManager

router = APIRouter()


class BotBaseInfo(BaseModel):
    name: str
    pair: list[str]
    capital: float
    stakeAmount: float = BOT_DEFAULTS["stakeAmount"]
    leverage: int = Field(default=BOT_DEFAULTS["leverage"], ge=1, le=100)
    maxOpenTrades: int = BOT_DEFAULTS["maxOpenTrades"]
    dryRun: bool = BOT_DEFAULTS["dryRun"]
    enableLong: bool = BOT_DEFAULTS["enableLong"]
    enableShort: bool = BOT_DEFAULTS["enableShort"]
    hedgeMode: bool = BOT_DEFAULTS["hedgeMode"]
    exchangeAccountId: Optional[str] = None
    exchangeAccount: Optional[dict] = None
    tradingMode: str = BOT_DEFAULTS["tradingMode"]
    marginMode: str = BOT_DEFAULTS["marginMode"]
    strategyType: str = "dca"
    pairSelectionMode: str = "manual"

    @model_validator(mode="after")
    def _check_direction(self):
        # ▼▼▼ 加上这行 ▼▼▼
        print(f"\n🚨🚨🚨 [API DEBUG] 收到请求！strategyType={self.strategyType!r}, pairCount={len(self.pair)} 🚨🚨🚨\n", flush=True)

        if not self.enableLong and not self.enableShort:
            raise ValueError("必须启用一个方向（多头或空头）")
        if self.enableLong and self.enableShort:
            if self.tradingMode != "futures":
                raise ValueError("双向持仓模式只支持合约")
            self.hedgeMode = True
        if self.tradingMode not in ("spot", "futures"):
            raise ValueError("tradingMode 必须是 spot 或 futures")
        if self.tradingMode == "futures" and self.marginMode not in ("cross", "isolated"):
            raise ValueError("marginMode 必须是 cross 或 isolated")
        if self.tradingMode == "spot" and self.enableShort:
            raise ValueError("现货模式不支持做空")

        meta = get_strategy(self.strategyType)

        if self.strategyType == "grid":
            print(f"✅ [API DEBUG] 命中 grid 分支，跳过单币校验！", flush=True)
            return self

        print(f"❌ [API DEBUG] 走到单币校验了，single_pair={meta.get('single_pair')}", flush=True)
        if (
            meta.get("single_pair")
            and len(self.pair) != 1
            and not (self.pairSelectionMode == "scanner" and not self.pair)
        ):
            raise ValueError(f"{meta['label']} 只支持单个交易对")
        return self


class BotRiskConfig(BaseModel):
    tp_enabled: bool = RISK_DEFAULTS["tp_enabled"]
    tp_mode: str = RISK_DEFAULTS["tp_mode"]
    tp_amount: float = RISK_DEFAULTS["tp_amount"]
    tp_ratio: float = RISK_DEFAULTS["tp_ratio"]
    sl_enabled: bool = RISK_DEFAULTS["sl_enabled"]
    sl_mode: str = RISK_DEFAULTS["sl_mode"]
    sl_amount: float = RISK_DEFAULTS["sl_amount"]
    sl_ratio: float = RISK_DEFAULTS["sl_ratio"]
    trail_enabled: bool = RISK_DEFAULTS["trail_enabled"]
    trail_mode: str = RISK_DEFAULTS["trail_mode"]
    trail_activate_amount: float = RISK_DEFAULTS["trail_activate_amount"]
    trail_activate_ratio: float = RISK_DEFAULTS["trail_activate_ratio"]
    trail_drawdown_amount: float = RISK_DEFAULTS["trail_drawdown_amount"]
    trail_drawdown_ratio: float = RISK_DEFAULTS["trail_drawdown_ratio"]
    auto_stop_on_tp: bool = RISK_DEFAULTS["auto_stop_on_tp"]
    auto_stop_on_sl: bool = RISK_DEFAULTS["auto_stop_on_sl"]
    auto_stop_on_trail: bool = RISK_DEFAULTS["auto_stop_on_trail"]


class BotPayload(BaseModel):
    base: BotBaseInfo
    risk: Optional[BotRiskConfig] = None
    longConfig: Optional[dict] = None
    shortConfig: Optional[dict] = None
    gridConfig: Optional[dict] = None

    @model_validator(mode="after")
    def _check_grid_pair_mode(self):
        if self.base.strategyType != "grid":
            return self

        grid = (self.gridConfig or {}).get("grid") or {}

        # 判定是否为多因子模式（满足任一即可）
        is_scanner = (
            self.base.pairSelectionMode == "scanner"
            or bool(grid.get("smart_range_mode"))
            or len(self.base.pair) > 1   # ★ 兜底：多币必定是多因子
        )

        if not is_scanner and len(self.base.pair) != 1:
            raise ValueError("手动网格模式只支持单个交易对")

        # 多因子模式允许空白名单启动，后续由动态扫描填充。
        if is_scanner:
            if self.base.maxOpenTrades < 1:
                raise ValueError("多因子网格 maxOpenTrades 必须 >= 1")

        return self

    @model_validator(mode="after")
    def _check_scanner_targets(self):
        base = self.base
        grid = (self.gridConfig or {}).get("grid") or {}
        if base.pairSelectionMode == "hedge" or bool(grid.get("hedge_mode")):
            return self

        is_scanner = (
            base.pairSelectionMode == "scanner"
            or (base.strategyType == "grid" and bool(grid.get("smart_range_mode")))
        )
        if not is_scanner:
            return self

        if base.strategyType == "grid":
            configs = [grid]
        else:
            configs = [
                (cfg or {}).get("pair_switch") or {}
                for cfg in (self.longConfig, self.shortConfig)
            ]

        def target_count(direction):
            key = f"scanner_target_{direction}"
            for cfg in configs:
                try:
                    value = int(cfg.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if value > 0:
                    return value
            return 0

        if base.enableLong and target_count("long") < 1:
            raise ValueError("多因子做多方向需要设置目标做多数量")
        if base.enableShort and target_count("short") < 1:
            raise ValueError("多因子做空方向需要设置目标做空数量")
        if not base.pair:
            if base.pairSelectionMode != "scanner":
                raise ValueError("空白名单只能在多因子模式下启动")
            if not any(bool(cfg.get("dynamic_whitelist")) for cfg in configs):
                raise ValueError("空白名单启动必须启用动态白名单")
            try:
                interval = max(
                    float(cfg.get("dynamic_whitelist_interval_hours") or 0)
                    for cfg in configs
                )
            except (TypeError, ValueError):
                interval = 0
            if interval <= 0:
                raise ValueError("空白名单启动需要设置大于 0 的动态刷新间隔")
        return self


# =========================================================
# ★ 给单个 bot 补上收益字段（累计 / 多头 / 空头）
# =========================================================
def _attach_profit(bot: dict) -> dict:
    # 对外返回前先脱敏：apiSecret/passphrase 绝不下发（见 core/crypto.mask_account）
    bot = BotManager.mask_bot_account(bot)
    bot_id = bot.get("id")
    try:
        summary = PositionService.get_total_profit_summary(bot_id=bot_id)
        bot["total_profit"] = round(float(summary.get("total_profit", 0.0) or 0.0), 2)
        bot["long_profit"] = round(float(summary.get("long_total_profit", 0.0) or 0.0), 2)
        bot["short_profit"] = round(float(summary.get("short_total_profit", 0.0) or 0.0), 2)
    except Exception as e:
        print(f"[bots] attach profit failed bot={bot_id}: {e}")
        bot["total_profit"] = 0.0
        bot["long_profit"] = 0.0
        bot["short_profit"] = 0.0
    return bot


def _attach_profit_batch(bots: list[dict]) -> list[dict]:
    """并行给一批 bot 补收益，最多 8 个并发"""
    if not bots:
        return bots
    with ThreadPoolExecutor(max_workers=8) as executor:
        return list(executor.map(_attach_profit, bots))


def _scanner_target_count(bot: dict, direction: str) -> int:
    """读取持久化的多因子目标数量（scanner_target_long/short），未配置返回 0"""
    key = "scanner_target_long" if direction == "LONG" else "scanner_target_short"
    candidates = []
    grid_cfg = (bot.get("gridConfig") or {}).get("grid") or {}
    candidates.append(grid_cfg.get(key))
    for cfg_key in ("longConfig", "shortConfig"):
        ps = ((bot.get(cfg_key) or {}).get("pair_switch") or {})
        candidates.append(ps.get(key))
    for v in candidates:
        try:
            n = int(v)
            if n > 0:
                return n
        except (TypeError, ValueError):
            continue
    return 0


def _initialize_empty_scanner_whitelist(bot_id: int, data: dict):
    """Keep the runtime whitelist aligned with an empty/non-empty scanner configuration."""
    base = data.get("base") or {}
    if base.get("pairSelectionMode") != "scanner":
        return

    is_empty = not base.get("pair")
    for side, enabled in (
        ("long", base.get("enableLong")),
        ("short", base.get("enableShort")),
    ):
        if enabled:
            key = f"grid_whitelist_state_{bot_id}_{side}"
            if is_empty:
                ConfigManager.set_bot_kv(key, {"whitelist": []})
            else:
                state = ConfigManager.get_bot_kv(key)
                if isinstance(state, dict) and state.get("whitelist") == []:
                    ConfigManager.set_bot_kv(key, None)


def _is_manual_grid_payload(data: dict) -> bool:
    """判断本次保存是否手动网格：显式 manual，或没有 scanner/hedge 标记的普通网格。"""
    base = data.get("base") or {}
    if base.get("strategyType") != "grid":
        return False
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    mode = str(base.get("pairSelectionMode") or "").lower()
    if mode == "manual":
        return True
    if mode in ("scanner", "hedge"):
        return False
    return not (
        bool(grid.get("smart_range_mode"))
        or bool(grid.get("hedge_mode"))
        or bool(grid.get("scanner_enabled"))
    )


def _normalize_grid_trend_filter(data: dict) -> dict:
    """趋势过滤完全耦合落库：grid.trend_filter 的全部子开关同步为总开关状态。

    前端只有一个趋势过滤按钮；此处在创建/更新时归一化，保证 DB 中保存的
    enabled/fast/slow/ema/daily 五个 key 始终同值，实盘与回测读到同一口径。
    """
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    if isinstance(grid, dict):
        normalize_grid_trend_filter(grid)
    return data


def _normalize_scanner_direction_targets(data: dict) -> dict:
    """多因子目标数量按交易方向单选归一化落库。

    enableLong/enableShort 单选时，反方向 scanner_target_* 强制清零，
    与选币面板行为一致；双向（both/对冲）不处理。覆盖 grid 与 DCA
    pair_switch 两处配置，保证旧配置/API 客户端保存后实盘与回测一致。
    """
    base = data.get("base") or {}
    if not isinstance(base, dict):
        return data
    enable_long = bool(base.get("enableLong", True))
    enable_short = bool(base.get("enableShort", False))
    if enable_long and enable_short:
        return data
    zeroed_key = "scanner_target_short" if enable_long else "scanner_target_long"
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    if isinstance(grid, dict):
        grid[zeroed_key] = 0
    for cfg_key in ("longConfig", "shortConfig"):
        pair_switch = ((data.get(cfg_key) or {}).get("pair_switch") or {})
        if isinstance(pair_switch, dict):
            pair_switch[zeroed_key] = 0
    return data


def _normalize_manual_grid_config(data: dict) -> dict:
    """手动网格落库前强制清理动态白名单/扫描/对冲标记。

    这一步同时保证实盘与回测一致：
    - 实盘：GridBotBase 不再触发定时扫描、平仓换币或白名单门禁；
    - 回测：_historical_scanner_enabled()/_smart_range_days() 都返回关闭，
      使用配置里的 lower_price/upper_price，而不是历史滚动区间。
    """
    if not _is_manual_grid_payload(data):
        return data
    grid_config = data.get("gridConfig")
    if not isinstance(grid_config, dict):
        grid_config = {}
        data["gridConfig"] = grid_config
    grid = grid_config.get("grid")
    if not isinstance(grid, dict):
        # 兼容旧版扁平 grid 配置：保留原字段并镜像到 grid 子对象，避免 normalize 时丢参数。
        grid = dict(grid_config) if grid_config else {}
        grid_config["grid"] = grid
    grid["dynamic_whitelist"] = False
    grid["dynamic_whitelist_interval_hours"] = 0
    grid["scanner_enabled"] = False
    grid["pair_tp_enabled"] = False
    grid["total_margin_limit_enable"] = False
    grid["hedge_mode"] = False
    grid.pop("smart_range_mode", None)
    for key in ("hedge_side", "hedge_group", "hedge_peer_id", "hedge_joint_switch"):
        grid.pop(key, None)
    return data


def _clear_manual_grid_kv(bot_id: int, data: dict, previous_bot: dict | None = None):
    """清理该 bot/side 残留的动态白名单、扫描锁、换币挂起标记和旧网格运行态。"""
    if not _is_manual_grid_payload(data):
        return
    old_grid = ((previous_bot or {}).get("gridConfig") or {}).get("grid") or {}
    new_grid = ((data.get("gridConfig") or {}).get("grid") or {})
    group = str(old_grid.get("hedge_group") or new_grid.get("hedge_group") or "").strip()

    cleared = []
    for side in ("long", "short"):
        for key in (
            f"grid_whitelist_state_{bot_id}_{side}",
            f"grid_whitelist_scan_lock_{bot_id}_{side}",
            f"grid_whitelist_pending_{bot_id}_{side}",
            f"grid_prefetch_range_{bot_id}_{side}",
        ):
            ConfigManager.set_bot_kv(key, None)
            cleared.append(key)
        # 清理全局与逐币的历史运行区间，避免手动区间被旧 scanner 区间覆盖。
        cleared.append(
            f"grid_runtime_*_{bot_id}_{side}("
            f"{ConfigManager.delete_bot_kv_like(f'grid_runtime_%_{bot_id}_{side}')})"
        )

    if group:
        key = f"hedge_pending_switch_{group}"
        ConfigManager.set_bot_kv(key, None)
        cleared.append(key)

    print(f"[manual-grid] 已清理动态白名单/换币运行态 bot={bot_id}: {cleared}")


# =========================================================
# ★ 新增：网格资金校验工具函数
# =========================================================
def _validate_grid_capital(data: dict):
    base = data.get("base", {})
    if base.get("strategyType") != "grid":
        return

    grid_config = data.get("gridConfig") or {}
    grid = grid_config.get("grid", {})

    total_capital = float(base.get("capital", 0))
    leverage = float(base.get("leverage", 1))
    count = int(grid.get("grid_count", 20))
    max_open = int(base.get("maxOpenTrades", 1))

    # 识别是否是多因子模式
    is_scanner = bool(grid.get("smart_range_mode"))

    # ★ 计算实际用于单币的资金
    actual_capital = total_capital / max_open if is_scanner else total_capital

    min_notional = float(grid.get("min_notional_value", 10))
    pair = (base.get("pair") or [None])[0]
    if pair:
        pair_limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair)
        if pair_limits:
            min_notional = float(pair_limits["min_notional"])

    if count <= 0:
        raise HTTPException(400, "网格数量必须大于 0")

    # 单币最低总资金 = (最小名义价值 / 杠杆) * 网格数量
    min_total_capital = (min_notional / leverage) * count

    # ★★★ 新增：如果单币所需的最低资金 > 实际分配给单币的资金，直接报错，不允许保存
    if actual_capital < min_total_capital:
        mode_str = f"多因子并发 {max_open} 个币，分摊后单币" if is_scanner else "当前"
        raise HTTPException(
            400,
            f"资金不足：{mode_str}可用资金 {actual_capital:.2f} USDT，"
            f"而当前杠杆 {leverage}x 下 {count} 格网格最低需要 {min_total_capital:.2f} USDT。"
            f"【强烈建议】增加总资金，或减少【最大持仓数】，或增加【单格分配资金】！"
        )

    # ★★★ 新增：校验每格保证金是否满足最小下单名义价值 ★★★
    per_grid_capital = actual_capital / count
    per_grid_notional = per_grid_capital * leverage
    if per_grid_notional < min_notional:
        raise HTTPException(
            400,
            f"单格资金过低：每个网格分配 {per_grid_capital:.2f} USDT，乘以 {leverage}x 杠杆后为 {per_grid_notional:.2f} USDT，"
            f"低于该交易对的最低要求 {min_notional:.2f} USDT。请减少网格数量（count={count}）或增加资金！"
        )


# =========================================================
# ★ 新增：同方向同交易对防重校验
# 同一账户/模式下，已有非草稿机器人占用 (pair, 方向) 时，
# 不允许另一机器人（DCA/网格不区分）再以同方向占用该交易对。
# =========================================================
def _pair_side_occupancy(pairs, enable_long, enable_short):
    """返回 {pair: {long/short}}；dict 形式的扫描交易对按其自带 direction 占用。"""
    occ = {}
    for item in pairs or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("symbol")
            direction = str(item.get("direction") or "").upper()
            sides = set()
            if direction == "LONG":
                sides.add("long")
            elif direction == "SHORT":
                sides.add("short")
            else:
                if enable_long:
                    sides.add("long")
                if enable_short:
                    sides.add("short")
        else:
            name = item
            sides = set()
            if enable_long:
                sides.add("long")
            if enable_short:
                sides.add("short")
        if isinstance(name, str) and name and sides:
            occ.setdefault(name, set()).update(sides)
    return occ


def _bot_scope(bot: dict) -> tuple:
    dry_run = bool((bot or {}).get("dryRun"))
    account = "" if dry_run else str((bot or {}).get("exchangeAccountId") or "")
    return (dry_run, account, str((bot or {}).get("tradingMode") or "futures"))


def _validate_pair_direction_unique(data: dict, exclude_bot_id: int | None = None):
    base = data.get("base") or {}
    # 对冲模式成对创建：另一腿为对冲组内同币反方向，自然不冲突；
    # 同组同币同方向属组内复制异常，由下方 hedge_group 豁免跳过（不误报合法流程）。
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    new_group = str(grid.get("hedge_group") or "").strip()
    new_occ = _pair_side_occupancy(
        base.get("pair"), bool(base.get("enableLong")), bool(base.get("enableShort"))
    )
    if not new_occ:
        return
    new_bot = {
        "dryRun": base.get("dryRun"),
        "exchangeAccountId": base.get("exchangeAccountId"),
        "tradingMode": base.get("tradingMode"),
    }
    side_cn = {"long": "做多", "short": "做空"}
    for other in BotManager.list_all():
        if exclude_bot_id is not None and other.get("id") == exclude_bot_id:
            continue
        if other.get("status") == "draft":
            continue
        if _bot_scope(other) != _bot_scope(new_bot):
            continue
        other_grid = ((other.get("gridConfig") or {}).get("grid") or {})
        other_group = str(other_grid.get("hedge_group") or "").strip()
        if new_group and other_group and new_group == other_group:
            continue
        other_occ = _pair_side_occupancy(
            other.get("pair"), bool(other.get("enableLong")), bool(other.get("enableShort"))
        )
        for pair, sides in new_occ.items():
            clash = sides & other_occ.get(pair, set())
            if clash:
                side_txt = "/".join(side_cn[s] for s in sorted(clash))
                raise HTTPException(
                    409,
                    f"交易对 {pair} 已有同方向机器人占用：机器人 #{other.get('id')}「{other.get('name')}」"
                    f"（{other.get('strategyType')}·{side_txt}），同方向不能重复开仓，请更换交易对或方向。",
                )


# =========================================================
# 路由
# =========================================================

@router.get("")
async def list_bots(dry_run: bool | None = Query(None)):
    bots = BotManager.list_all()
    if dry_run is not None:
        bots = [bot for bot in bots if bool(bot.get("dryRun")) == dry_run]
    return _attach_profit_batch(bots)


@router.get("/archived")
async def list_archived_bots(dry_run: bool | None = Query(None)):
    db = SessionLocal()
    try:
        query = db.query(ArchivedProfit)
        if dry_run is not None:
            query = query.filter(ArchivedProfit.dry_run == dry_run)
        archived_profits = query.order_by(ArchivedProfit.bot_id.asc()).all()
        names = {
            bot.bot_id: bot.name
            for bot in db.query(ArchivedBot).filter(
                ArchivedBot.bot_id.in_([item.bot_id for item in archived_profits])
            ).all()
        } if archived_profits else {}
        return [
            {
                "id": item.bot_id,
                "name": names.get(item.bot_id, f"已删除机器人 #{item.bot_id}"),
                "dryRun": item.dry_run,
                "deleted": True,
            }
            for item in archived_profits
        ]
    finally:
        db.close()


@router.post("/draft")
async def create_draft_bot(
    strategyType: str = "dca",
    dry_run: bool | None = Query(None),
):
    """新建草稿 bot，模式由当前前端交易模式明确传入。"""
    bot = BotManager.create_draft(strategy_type=strategyType, dry_run=dry_run)
    try:
        ConfigService.generate_configs(bot["id"], {
            "base": {
                "name": bot["name"],
                "pair": bot["pair"],
                "capital": bot.get("capital", BOT_DEFAULTS["capital"]),
                "stakeAmount": bot.get("stakeAmount", BOT_DEFAULTS["stakeAmount"]),
                "leverage": bot.get("leverage", BOT_DEFAULTS["leverage"]),
                "maxOpenTrades": bot.get("maxOpenTrades", BOT_DEFAULTS["maxOpenTrades"]),
                "dryRun": bot.get("dryRun", BOT_DEFAULTS["dryRun"]),
                "enableLong": bot.get("enableLong", BOT_DEFAULTS["enableLong"]),
                "enableShort": bot.get("enableShort", BOT_DEFAULTS["enableShort"]),
                "tradingMode": bot.get("tradingMode", BOT_DEFAULTS["tradingMode"]),
                "marginMode": bot.get("marginMode", BOT_DEFAULTS["marginMode"]),
                "strategyType": bot.get("strategyType", strategyType),
            },
            "risk": {},
            "longConfig": bot.get("longConfig"),
            "shortConfig": bot.get("shortConfig"),
            "gridConfig": bot.get("gridConfig"),
        })
    except Exception as e:
        print(f"[draft] generate_configs failed (non-fatal): {e}")
    return _attach_profit(bot)


@router.get("/{bot_id}")
async def get_bot(bot_id: int):
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    return _attach_profit(bot)


@router.post("")
async def create_bot(payload: BotPayload):
    data = _normalize_scanner_direction_targets(_normalize_grid_trend_filter(_normalize_manual_grid_config(payload.model_dump())))

    # ★ 调用网格资金校验
    _validate_grid_capital(data)
    _validate_pair_direction_unique(data)

    bot = BotManager.create(data)
    ConfigService.generate_configs(bot["id"], data)
    _initialize_empty_scanner_whitelist(bot["id"], data)
    _clear_manual_grid_kv(bot["id"], data)
    return _attach_profit(bot)


@router.put("/{bot_id}")
async def update_bot(bot_id: int, payload: BotPayload):
    data = _normalize_scanner_direction_targets(_normalize_grid_trend_filter(_normalize_manual_grid_config(payload.model_dump())))
    previous_bot = BotManager.get(bot_id)

    # ★ 调用网格资金校验
    _validate_grid_capital(data)
    _validate_pair_direction_unique(data, exclude_bot_id=bot_id)

    bot = BotManager.update(bot_id, data)
    if not bot:
        raise HTTPException(404, "bot not found")
    ConfigService.generate_configs(bot_id, data)
    _initialize_empty_scanner_whitelist(bot_id, data)
    _clear_manual_grid_kv(bot_id, data, previous_bot)
    return _attach_profit(bot)


@router.delete("/{bot_id}")
async def delete_bot(bot_id: int):
    import time

    bot = BotManager.get(bot_id)
    if not bot:
        return {"ok": True, "deleted": False, "reason": "not found"}

    try:
        from app.services.position_service import PositionService
        PositionService.archive_bot_trades(bot)
        PositionService.archive_bot_profit(bot)
    except Exception as e:
        print(f"[delete_bot] archive trade history failed: {e}")
        raise HTTPException(500, f"归档机器人交易历史失败: {e}")

    if bot.get("status") == "running":
        try:
            BotManager.stop(bot_id)
        except Exception as e:
            print(f"[delete_bot] stop failed: {e}")

        for _ in range(20):
            try:
                cur = BotManager.get(bot_id)
                if not cur or cur.get("status") != "running":
                    break
            except Exception:
                break
            time.sleep(0.2)
        time.sleep(0.3)

    try:
        BotManager.delete(bot_id)
    except Exception as e:
        print(f"[delete_bot] delete db record failed: {e}")
        raise HTTPException(500, f"删除记录失败: {e}")

    try:
        ConfigService.remove_bot_dir(bot_id)
    except Exception as e:
        print(f"[delete_bot] remove dir failed: {e}")

    return {"ok": True, "deleted": True}


@router.delete("/{bot_id}/draft")
async def delete_draft_bot(bot_id: int):
    """只允许删除 status='draft' 的 bot；正式 bot 返回 400"""
    bot = BotManager.get(bot_id)
    if not bot:
        return {"success": True, "deleted": False, "reason": "not found"}

    if bot.get("status") != "draft":
        raise HTTPException(400, "只能删除草稿机器人")

    ok = BotManager.delete_draft(bot_id)
    return {"success": True, "deleted": ok}


@router.post("/{bot_id}/start")
async def start_bot(bot_id: int):
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    # 存量/草稿机器人启动前再兜底校验：防止绕过前端重复开仓（排除自身）
    is_hedge_leg = bool(((bot.get("gridConfig") or {}).get("grid") or {}).get("hedge_group"))
    if not is_hedge_leg:
        _validate_pair_direction_unique(
            {
                "base": {
                    "pair": _pair_names_from_bot(bot),
                    "enableLong": bot.get("enableLong"),
                    "enableShort": bot.get("enableShort"),
                    "dryRun": bot.get("dryRun"),
                    "exchangeAccountId": bot.get("exchangeAccountId"),
                    "tradingMode": bot.get("tradingMode"),
                },
                "gridConfig": bot.get("gridConfig") or {},
            },
            exclude_bot_id=bot_id,
        )
    if bot.get("status") == "draft":
        BotManager.promote(bot_id)
    return BotManager.start(bot_id)


@router.post("/{bot_id}/stop")
async def stop_bot(bot_id: int):
    return BotManager.stop(bot_id)


@router.get("/{bot_id}/status")
async def bot_status(bot_id: int):
    return BotManager.status(bot_id)


# 找到 bots.py 中的 grid_runtime 路由
@router.get("/{bot_id}/grid-runtime")
async def grid_runtime(bot_id: int, side: str = Query("long")):
    bot = BotManager.get(bot_id)
    if not bot:
        return {"active": False, "side": side, "error": "bot not found"}
    normalized = "short" if str(side).lower() == "short" else "long"

    # 尝试从数据库读取真实的运行状态
    state = ConfigManager.get_bot_kv(
        f"grid_runtime_state_{bot_id}_{normalized}"
    )
    if not isinstance(state, dict):
        return {"active": False, "side": normalized}

    grid_config = (bot.get("gridConfig") or {}).get("grid") or {}

    # ★ 核心修复：去掉 lower_price 和 upper_price，与 GridBotBase.py 保持绝对一致！
    signature = "|".join(
        str(grid_config.get(key, ""))
        for key in ("grid_count", "spacing_algo")
    )

    if state.get("signature") != signature:
        return {"active": False, "side": normalized}

    return {"active": True, **state}


# =========================================================
# 动态白名单相关 API
# =========================================================
class DynamicWhitelistRequest(BaseModel):
    bot_id: int
    side: str = "long"
    direction: str = "LONG"  # LONG 或 SHORT
    exclude_pairs: list[str] = []
    closed_pair: str = ""  # ★ 本次平仓触发替换的交易对

def _whitelist_lock_key(bot_id: int, side: str) -> str:
    return f"grid_whitelist_scan_lock_{bot_id}_{side}"


def _whitelist_state_key(bot_id: int, side: str) -> str:
    return f"grid_whitelist_state_{bot_id}_{side}"


def _hedge_group_name(grid_cfg: dict, bot_id: int) -> str:
    return str((grid_cfg or {}).get("hedge_group") or f"bot_{bot_id}")


def _clear_hedge_pending(hedge_group: str, reason: str = "") -> None:
    """显式解除对冲换币挂起锁，避免一次失败把两腿冻结到 expire_at。"""
    if not hedge_group:
        return
    try:
        import time as _time
        ConfigManager.set_bot_kv(
            f"hedge_pending_switch_{hedge_group}",
            {
                "pending": False,
                "cleared_at": _time.time(),
                "reason": reason,
            },
        )
    except Exception as e:
        print(f"[API] 清除对冲换币挂起标记失败 group={hedge_group}: {e}")


def _pair_names_from_bot(bot: dict) -> list[str]:
    pairs = [
        (item.get("name") if isinstance(item, dict) else item)
        for item in ((bot or {}).get("pair") or [])
    ]
    return [p for p in pairs if isinstance(p, str) and p]


def _rollback_hedge_switch(
    hedges: list[dict],
    reason: str = "",
) -> list[str]:
    """把对冲两腿白名单/运行状态回滚到切换前的快照。

    hedges 每项包含 bot_id/side/pairs/state/was_running。只回滚显式提供的腿，
    并在任何一步失败时继续处理另一条腿，尽量保证多空最终仍使用同一币。
    """
    errors = []
    for leg in hedges or []:
        bot_id = leg.get("bot_id")
        side = leg.get("side")
        if not bot_id or not side:
            continue
        # 1) 先恢复白名单状态 KV，避免重启时策略按新名单门禁旧配置。
        try:
            ConfigManager.set_bot_kv(
                _whitelist_state_key(int(bot_id), side),
                leg.get("state"),
            )
        except Exception as e:
            errors.append(f"state bot={bot_id}/{side}: {e}")
        # 2) 回滚数据库/配置文件中的 pair。
        pairs = leg.get("pairs") or []
        if pairs:
            try:
                ConfigService.update_whitelist(int(bot_id), side, pairs)
            except Exception as e:
                errors.append(f"whitelist bot={bot_id}/{side}: {e}")
        # 3) 仅对切换前正在运行的腿重启，避免把用户手动停止的 bot 拉起来。
        if leg.get("was_running"):
            try:
                BotManager.restart(int(bot_id), True)
            except Exception as e:
                errors.append(f"restart bot={bot_id}/{side}: {e}")
    if errors:
        print(f"[API] 对冲换币回滚存在失败({reason}): {errors}")
    else:
        print(f"[API] 对冲换币已回滚({reason})")
    return errors


def _find_hedge_peer(bot: dict, grid_cfg: dict, side: str):
    """
    对冲模式：查找同组对侧机器人（多空各一个）。
    优先按 grid.hedge_peer_id 精确匹配，兜底按 hedge_group + hedge_side 扫描。
    """
    want_side = "short" if side == "long" else "long"
    peer_id = grid_cfg.get("hedge_peer_id")
    try:
        if peer_id:
            peer = BotManager.get(int(peer_id))
            if peer and peer.get("id") != bot.get("id"):
                return peer
    except Exception:
        pass

    group = str(grid_cfg.get("hedge_group") or "")
    if not group:
        return None
    try:
        for b in BotManager.list_all():
            if b.get("id") == bot.get("id"):
                continue
            gc = ((b.get("gridConfig") or {}).get("grid") or {})
            if (gc.get("hedge_mode")
                    and str(gc.get("hedge_group") or "") == group
                    and gc.get("hedge_side") == want_side):
                return b
    except Exception:
        return None
    return None

@router.post("/{bot_id}/dynamic-whitelist-scan", dependencies=[Depends(get_service_or_current_user)])
async def dynamic_whitelist_scan(bot_id: int, payload: DynamicWhitelistRequest):
    """
    动态白名单扫描严格顺序：
    1. 写入扫描锁（阻止期间新开仓）
    2. 扫描最优币 + 计算区间
    3. 写入新白名单配置 & prefetch kv
    4. 若机器人正在运行，重启/重载使其生效，并更新生效状态
    5. 释放扫描锁，允许后续正常开仓
    """
    import asyncio
    import time as _time
    from app.services.grid_scanner import GridScanner
    from app.services.config_service import ConfigService
    from app.services.bot_manager import BotManager

    print(f"[API] 收到动态白名单扫描请求: bot_id={bot_id}, payload={payload}")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    strategy_type = bot.get("strategyType") or "dca"
    if strategy_type not in ("grid", "dca"):
        raise HTTPException(400, f"动态白名单暂不支持策略类型: {strategy_type}")

    side = "short" if payload.direction.upper() == "SHORT" else "long"
    if side == "long" and not bot.get("enableLong"):
        return {"success": False, "error": "多头未启用"}
    if side == "short" and not bot.get("enableShort"):
        return {"success": False, "error": "空头未启用"}

    # 按策略类型读取各自的动态白名单开关
    is_hedge_grid = False
    grid_config = {}
    hedge_group = ""
    if strategy_type == "grid":
        grid_config = (bot.get("gridConfig") or {}).get("grid") or {}
        whitelist_enabled = bool(grid_config.get("dynamic_whitelist", False))
        # 对冲模式：多空两个独立机器人共用同一对冲评分榜，固定单币轮换
        is_hedge_grid = bool(grid_config.get("hedge_mode"))
        if is_hedge_grid:
            hedge_group = _hedge_group_name(grid_config, bot_id)
        whitelist_enabled = whitelist_enabled or is_hedge_grid
    else:
        side_cfg = bot.get(f"{side}Config") or bot.get("longConfig") or {}
        ps_cfg = side_cfg.get("pair_switch") or {}
        whitelist_enabled = (
            str(ps_cfg.get("mode", "manual")).lower() == "scanner"
            and bool(ps_cfg.get("dynamic_whitelist", False))
        )

    if not whitelist_enabled:
        raise HTTPException(400, "该机器人未启用动态白名单模式")

    lock_key = _whitelist_lock_key(bot_id, side)
    state_key = _whitelist_state_key(bot_id, side)
    now_ts = _time.time()

    # 1) 写扫描锁（超时 240s 自动视为过期，防止异常卡死）
    ConfigManager.set_bot_kv(lock_key, {
        "scanning": True,
        "started_at": now_ts,
        "expire_at": now_ts + 240,
        "closed_pair": payload.closed_pair,
    })

    try:
        # 对冲模式仅在 combo_tp 完成两侧平仓后扫描；仍需防止并发调用时对侧持仓。
        joint_switch = is_hedge_grid
        if joint_switch:
            peer_bot = _find_hedge_peer(bot, grid_config, side)
            peer_running = bool(peer_bot and peer_bot.get("status") == "running")
            peer_has_positions = False
            if peer_bot and peer_running:
                try:
                    pos = await asyncio.to_thread(
                        PositionService.get_open_positions, peer_bot["id"]
                    )
                    peer_has_positions = bool(
                        (pos.get("long") or []) or (pos.get("short") or [])
                    )
                except Exception as e:
                    # 查不到持仓时保守按仍有持仓处理，避免多空不同步换币
                    print(f"[API] 查询对侧机器人 {peer_bot.get('id')} 持仓失败，按仍有持仓处理: {e}")
                    peer_has_positions = True

            if peer_running and peer_has_positions:
                group = str(grid_config.get("hedge_group") or f"bot_{bot_id}")
                pending_key = f"hedge_pending_switch_{group}"
                ConfigManager.set_bot_kv(pending_key, {
                    "pending": True,
                    "side": side,
                    "bot_id": bot_id,
                    "closed_pair": payload.closed_pair,
                    "set_at": now_ts,
                    "expire_at": now_ts + 7 * 86400,
                })
                ConfigManager.set_bot_kv(lock_key, {
                    "scanning": False,
                    "updated_at": now_ts,
                    "closed_pair": payload.closed_pair,
                })
                return {
                    "success": False,
                    "deferred": True,
                    "reason": "hedge_peer_holding",
                    "error": "对冲对侧仍有持仓，等待联合止盈后换币",
                }

        # 2) 基线白名单：优先 state kv（按 side 独立、方向纯净），回退 bot.pair
        current_pairs = [
            (item.get("name") if isinstance(item, dict) else item)
            for item in (bot.get("pair") or [])
        ]
        current_pairs = [p for p in current_pairs if isinstance(p, str) and p]

        baseline = list(current_pairs)
        try:
            prev_state = ConfigManager.get_bot_kv(state_key)
            if isinstance(prev_state, dict) and prev_state.get("whitelist"):
                baseline = [str(p) for p in prev_state["whitelist"] if p]
        except Exception:
            pass

        # 3) 扫描器过滤参数（TopN）：grid 读 gridConfig.grid，DCA 读对应方向 pair_switch
        scanner = GridScanner()
        if strategy_type == "grid":
            filter_config = grid_config
        else:
            side_cfg = bot.get(f"{side}Config") or {}
            filter_config = (
                side_cfg.get("pair_switch") or {}
                if isinstance(side_cfg, dict)
                else {}
            )

        # 「累积最优」模式：每次刷新把全池分数表与白名单成员同场排名，
        # 持仓币钉住不动，其余按当期 score>=MIN_SCORE 取前 (cap-held) 名；
        # cap = maxOpenTrades（与回测 HistoricalScanner 累积口径逐字一致）
        accumulate = (
            not is_hedge_grid
            and bool(filter_config.get("scanner_accumulate"))
        )

        # 目标白名单数量 = scanner_target_*；未配置回退当前名单长度
        # 对冲模式固定单币，cap 恒为 1；累积模式 cap = 最大持仓数
        if is_hedge_grid:
            whitelist_cap = 1
        elif accumulate:
            try:
                whitelist_cap = max(1, int(bot.get("maxOpenTrades") or 1))
            except (TypeError, ValueError):
                whitelist_cap = 1
        else:
            target_count = _scanner_target_count(bot, payload.direction.upper())
            whitelist_cap = target_count if target_count > 0 else max(len(baseline), 1)

        try:
            volume_top_n = int(filter_config.get("scanner_volume_top_n", 200))
            mcap_max_rank = int(filter_config.get("scanner_mcap_top_n", 200))
        except (TypeError, ValueError):
            ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
            _clear_hedge_pending(hedge_group, "invalid_scanner_top_n")
            raise HTTPException(400, "扫描器 TopN 配置必须是整数")
        if not (0 <= volume_top_n <= 2000 and 0 <= mcap_max_rank <= 2000):
            ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
            _clear_hedge_pending(hedge_group, "scanner_top_n_out_of_range")
            raise HTTPException(400, "扫描器 TopN 配置范围为 0 至 2000")

        if accumulate:
            # 累积最优：scan() 一次分析全池，scores 覆盖两个方向的全部已打分候选
            scan_result = await asyncio.to_thread(
                scanner.scan,
                1, 1,
                top_n=volume_top_n,
                mcap_max_rank=mcap_max_rank,
            )
            score_map = (
                (scan_result.get("scores") or {}).get(payload.direction.upper()) or {}
            )
            exclude_set = set(payload.exclude_pairs or [])
            held_pairs = [p for p in baseline if p in exclude_set]
            min_score = float(GridScanner._SCORE_MIN)
            eligible = sorted(
                (
                    (float(score), sym)
                    for sym, score in score_map.items()
                    if sym not in exclude_set
                    and isinstance(score, (int, float))
                    and not isinstance(score, bool)
                    and float(score) >= min_score
                ),
                key=lambda item: (-item[0], item[1]),
            )
            if len(held_pairs) >= whitelist_cap:
                new_whitelist = held_pairs[:whitelist_cap]
            else:
                fill = whitelist_cap - len(held_pairs)
                new_whitelist = held_pairs + [sym for _, sym in eligible[:fill]]
            new_pair = (
                eligible[0][1]
                if eligible
                else (new_whitelist[0] if new_whitelist else "")
            )
            if not new_whitelist:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "no_candidate_pair")
                return {"success": False, "error": "未找到符合条件的交易对"}
            print(f"[API] 累积最优扫描 | 最优币={new_pair} | 白名单={new_whitelist}")
        else:
            if is_hedge_grid:
                candidates = await asyncio.to_thread(
                    scanner.select_hedge_pairs,
                    whitelist_cap,
                    payload.exclude_pairs,
                    top_n=volume_top_n,
                    mcap_max_rank=mcap_max_rank,
                )
            else:
                candidates = await asyncio.to_thread(
                    scanner.select_top_pairs,
                    payload.direction.upper(),
                    whitelist_cap if target_count > 0 else 1,
                    payload.exclude_pairs,
                    top_n=volume_top_n,
                    mcap_max_rank=mcap_max_rank,
                )
            if not candidates:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "no_candidate_pair")
                return {"success": False, "error": "未找到符合条件的交易对"}

            new_pair = candidates[0].get("name") or candidates[0].get("symbol")
            if not new_pair:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "invalid_candidate_pair")
                return {"success": False, "error": "候选交易对名称无效"}
            print(f"[API] 扫描到最优币: {new_pair} | 目标白名单数={whitelist_cap}")

            # 4) 组装：持仓优先 -> 评分降序候选 -> 基线成员补位 -> 截断到 cap
            exclude_set = set(payload.exclude_pairs or [])
            held_pairs = [p for p in baseline if p in exclude_set]
            seen = set(held_pairs)
            ranked = []
            for c in candidates:
                name = c.get("name") or c.get("symbol")
                if name and name not in seen:
                    ranked.append(name)
                    seen.add(name)
            backfill = [
                p for p in baseline
                if p != payload.closed_pair and p not in seen
            ]

            if len(held_pairs) >= whitelist_cap:
                new_whitelist = held_pairs[:whitelist_cap]
            else:
                new_whitelist = (held_pairs + ranked + backfill)[:whitelist_cap]

        # 5) 网格：对所有新进入白名单的币预取区间
        pair_ranges = {}
        days = 30
        if strategy_type == "grid":
            days_map = {"aggressive": 7, "moderate": 30, "conservative": 90}
            days = days_map.get(
                str(grid_config.get("smart_range_mode", "moderate")).lower(), 30
            )
            baseline_set = set(baseline)
            for p in [p for p in new_whitelist if p not in baseline_set]:
                try:
                    pair_ranges[p] = await asyncio.to_thread(scanner.get_range, p, days)
                    print(f"[API] 新币 {p} 区间: {pair_ranges[p]}")
                except Exception as e:
                    print(f"[API] 新币 {p} 区间计算失败（非致命）: {e}")
        new_pair_range = pair_ranges.get(new_pair)

        whitelist_unchanged = (
                len(new_whitelist) == len(baseline)
                and set(new_whitelist) == set(baseline)
        )

        # 对冲切换前先抓取两腿快照：任何一步失败都可回滚到同一组旧币。
        main_was_running = bool((BotManager.get(bot_id) or {}).get("status") == "running")
        previous_main_pairs = list(current_pairs or baseline)
        previous_main_state = ConfigManager.get_bot_kv(state_key)
        peer_bot = None
        peer_side = "short" if side == "long" else "long"
        peer_was_running = False
        previous_peer_pairs = []
        previous_peer_state = None
        if is_hedge_grid:
            peer_bot = _find_hedge_peer(bot, grid_config, side)
            if not peer_bot:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "hedge_peer_missing")
                return {"success": False, "error": "未找到对冲对侧机器人，无法同步换币"}
            peer_was_running = bool(peer_bot.get("status") == "running")
            previous_peer_pairs = _pair_names_from_bot(peer_bot)
            previous_peer_state = ConfigManager.get_bot_kv(
                _whitelist_state_key(peer_bot["id"], peer_side)
            )

        def _rollback(reason: str) -> list[str]:
            if not is_hedge_grid:
                return []
            legs = [{
                "bot_id": bot_id,
                "side": side,
                "pairs": previous_main_pairs,
                "state": previous_main_state,
                "was_running": main_was_running,
            }]
            if peer_bot:
                legs.append({
                    "bot_id": peer_bot["id"],
                    "side": peer_side,
                    "pairs": previous_peer_pairs,
                    "state": previous_peer_state,
                    "was_running": peer_was_running,
                })
            return _rollback_hedge_switch(legs, reason=reason)

        if whitelist_unchanged:
            success = True
        else:
            success = await asyncio.to_thread(
                ConfigService.update_whitelist, bot_id, side, new_whitelist
            )
            if not success:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "whitelist_update_failed")
                return {"success": False, "error": "白名单更新失败"}

        # 同步所有新币区间到 prefetch kv（仅网格需要）
        if strategy_type == "grid" and pair_ranges:
            try:
                kv_key = f"grid_prefetch_range_{bot_id}_{side}"
                kv_data = ConfigManager.get_bot_kv(kv_key) or {"days": days, "pairs": {}}
                kv_data["days"] = days
                pairs_map = kv_data.setdefault("pairs", {})
                for p, r_info in pair_ranges.items():
                    if r_info is not None:
                        pairs_map[p] = r_info
                kv_data["generated_at"] = _time.time()
                ConfigManager.set_bot_kv(kv_key, kv_data)
            except Exception as e:
                print(f"[API] 同步区间到 kv 失败（非致命）: {e}")

        # 白名单无变化时，对冲仍需同步配置并重启两侧，以复位 combo_tp 平仓后的网格状态。
        if whitelist_unchanged:
            restarted = False
            peer_restarted = False
            if is_hedge_grid:
                latest_bot = BotManager.get(bot_id)
                if latest_bot and latest_bot.get("status") == "running":
                    await asyncio.to_thread(BotManager.restart, bot_id, True)
                    restarted = True

                peer_bot = _find_hedge_peer(bot, grid_config, side)
                if not peer_bot:
                    ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                    _clear_hedge_pending(hedge_group, "hedge_peer_missing_unchanged")
                    return {"success": False, "error": "未找到对冲对侧机器人，无法同步换币"}
                peer_side = "short" if side == "long" else "long"
                peer_ok = await asyncio.to_thread(
                    ConfigService.update_whitelist,
                    peer_bot["id"], peer_side, new_whitelist,
                )
                if not peer_ok:
                    ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                    _clear_hedge_pending(hedge_group, "hedge_peer_sync_failed_unchanged")
                    return {"success": False, "error": "对冲对侧白名单同步失败"}
                peer_latest = BotManager.get(peer_bot["id"])
                if peer_latest and peer_latest.get("status") == "running":
                    await asyncio.to_thread(BotManager.restart, peer_bot["id"], True)
                    peer_restarted = True
                ConfigManager.set_bot_kv(
                    _whitelist_state_key(peer_bot["id"], peer_side),
                    {
                        "whitelist": new_whitelist,
                        "new_pair": new_pair,
                        "restarted": peer_restarted,
                        "synced_from": bot_id,
                        "applied_at": _time.time(),
                    },
                )
                _clear_hedge_pending(hedge_group, "unchanged_switch_done")
            ConfigManager.set_bot_kv(state_key, {
                "whitelist": new_whitelist,
                "new_pair": new_pair,
                "restarted": restarted,
                "unchanged": True,
                "applied_at": _time.time(),
            })
            ConfigManager.set_bot_kv(lock_key, {
                "scanning": False,
                "completed_at": _time.time(),
                "new_pair": new_pair,
                "new_whitelist": new_whitelist,
                "unchanged": True,
            })
            return {
                "success": True,
                "new_pair": new_pair,
                "new_pair_range": new_pair_range,
                "new_whitelist": new_whitelist,
                "restarted": restarted and (peer_restarted if is_hedge_grid else True),
                "unchanged": True,
                "message": f"白名单无变化（{new_pair} 已在有效名单内）"
                           + (
                               "，对冲两侧已重启"
                               if is_hedge_grid and restarted and peer_restarted
                               else ("，对冲白名单已同步" if is_hedge_grid else "，无需重启")
                           ),
            }

        # 重启前清理旧的动态区间 KV，防止重启后回退到历史区间（仅网格）
        if strategy_type == "grid":
            for runtime_key in (
                    f"grid_runtime_lower_{bot_id}_{side}",
                    f"grid_runtime_upper_{bot_id}_{side}",
                    f"grid_runtime_state_{bot_id}_{side}",
            ):
                try:
                    ConfigManager.set_bot_kv(runtime_key, None)
                except Exception as e:
                    print(f"[API] 清理 {runtime_key} 失败（非致命）: {e}")

        # 6) 让新配置/白名单真正生效；对冲切换任一步失败则回滚两腿并释放挂起锁。
        restarted = False
        peer_restarted = False
        try:
            latest_bot = BotManager.get(bot_id)
            if latest_bot and latest_bot.get("status") == "running":
                print(f"[API] 白名单已写入，重启 bot={bot_id} 使新白名单生效...")
                await asyncio.to_thread(BotManager.restart, bot_id, True)
                restarted = True

            # 对冲模式：把对侧机器人同步切换到同一白名单，保证多空始终对冲同一交易对
            if is_hedge_grid:
                if not peer_bot:
                    raise RuntimeError("未找到对冲对侧机器人，无法同步换币")
                peer_ok = await asyncio.to_thread(
                    ConfigService.update_whitelist,
                    peer_bot["id"], peer_side, new_whitelist,
                )
                if not peer_ok:
                    raise RuntimeError("对冲对侧白名单同步失败")
                peer_latest = BotManager.get(peer_bot["id"])
                if peer_latest and peer_latest.get("status") == "running":
                    await asyncio.to_thread(BotManager.restart, peer_bot["id"], True)
                    peer_restarted = True
                ConfigManager.set_bot_kv(
                    _whitelist_state_key(peer_bot["id"], peer_side),
                    {
                        "whitelist": new_whitelist,
                        "new_pair": new_pair,
                        "restarted": peer_restarted,
                        "synced_from": bot_id,
                        "applied_at": _time.time(),
                    },
                )
                print(f"[API] 对冲对侧机器人已同步 | peer={peer_bot['id']} side={peer_side} pairs={new_whitelist}")
                _clear_hedge_pending(hedge_group, "switch_done")
        except Exception as e:
            rollback_errors = _rollback(f"hedge_switch_failed:{e}")
            ConfigManager.set_bot_kv(lock_key, {
                "scanning": False,
                "error_at": _time.time(),
                "error": str(e),
            })
            _clear_hedge_pending(hedge_group, f"switch_failed:{e}")
            return {
                "success": False,
                "error": f"对冲换币失败: {e}",
                "rollback_errors": rollback_errors,
            }

        ConfigManager.set_bot_kv(state_key, {
            "whitelist": new_whitelist,
            "new_pair": new_pair,
            "restarted": restarted,
            "applied_at": _time.time(),
        })
        ConfigManager.set_bot_kv(lock_key, {
            "scanning": False,
            "completed_at": _time.time(),
            "new_pair": new_pair,
            "new_whitelist": new_whitelist,
        })

        return {
            "success": True,
            "new_pair": new_pair,
            "new_pair_range": new_pair_range,
            "new_whitelist": new_whitelist,
            "restarted": restarted,
            "message": f"已更新白名单并生效，新币 {new_pair} 可正常参与开仓",
        }

    except Exception as e:
        import traceback
        traceback.print_exc()
        rollback_errors = []
        if is_hedge_grid:
            # 主腿白名单已写入但异常发生在进入同步 try 之前时，也要回滚。
            if locals().get("whitelist_unchanged") is False:
                rollback_fn = locals().get("_rollback")
                if callable(rollback_fn):
                    try:
                        rollback_errors = rollback_fn(f"exception:{e}")
                    except Exception as rollback_exc:
                        print(f"[API] 对冲换币异常回滚失败: {rollback_exc}")
            _clear_hedge_pending(hedge_group, f"exception:{e}")
        ConfigManager.set_bot_kv(lock_key, {
            "scanning": False,
            "error_at": _time.time(),
            "error": str(e),
        })
        detail = f"动态白名单扫描失败: {str(e)}"
        if rollback_errors:
            detail += f" | rollback_errors={rollback_errors}"
        raise HTTPException(500, detail)