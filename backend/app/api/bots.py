# backend/app/api/bots.py
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.api.auth import get_service_or_current_user
from app.services.license_service import LicenseService, ensure_feature_unless_service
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
from app.core.defaults import BOT_DEFAULTS, HEDGE_OPTIMAL_MIN_SCORE, RISK_DEFAULTS
from app.core.strategy_registry import get_strategy
from app.services.exchange_service import ExchangeService
from app.services.bot_validation import (
    _initialize_empty_scanner_whitelist,
    _is_manual_grid_payload,
    _normalize_grid_trend_filter,
    _normalize_scanner_direction_targets,
    _normalize_manual_grid_config,
    _normalize_pinned_pairs,
    _validate_pinned_pairs,
    _clear_manual_grid_kv,
    _seed_hedge_group_whitelist,
    _validate_grid_capital,
    _pair_side_occupancy,
    _bot_scope,
    _validate_pair_direction_unique,
)
from app.services.bot_hedge import (
    _whitelist_lock_key,
    _whitelist_state_key,
    _hedge_group_name,
    _clear_hedge_pending,
    _set_hedge_group_whitelist,
    _get_hedge_group_whitelist,
    _validate_hedge_empty_whitelist,
    _clear_removed_pair_runtime,
    _apply_swap_cost_gate,
    _resolve_optimal_min_score,
    _resolve_swap_min_score_gain,
    _resolve_evict_params,
    _evolve_hedge_whitelist,
    _update_hedge_scan_status,
    _build_hedge_group_status,
    _pair_names_from_bot,
    _rollback_hedge_switch,
    _find_hedge_peer,
)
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
            _validate_hedge_empty_whitelist(
                grid, {"pair": base.pair, "name": base.name}
            )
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

        # 多因子目标筛选数量已改为系统内部派生，前端不再需要单独填写；
        # 启用方向由 enableLong/enableShort 控制，无需以目标数量作为方向校验。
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
    LicenseService.ensure_can_start()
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
    data = _normalize_pinned_pairs(
        _normalize_scanner_direction_targets(
            _normalize_grid_trend_filter(
                _normalize_manual_grid_config(payload.model_dump())
            )
        )
    )

    LicenseService.ensure_can_start()
    LicenseService.ensure_quota("bots")
    LicenseService.ensure_config_allowed(data)

    # ★ 调用网格资金校验
    _validate_grid_capital(data)
    _validate_pinned_pairs(data)
    _validate_pair_direction_unique(data)

    bot = BotManager.create(data)
    try:
        ConfigService.generate_configs(bot["id"], data)
        _initialize_empty_scanner_whitelist(bot["id"], data)
        _seed_hedge_group_whitelist(data)
        _clear_manual_grid_kv(bot["id"], data)
    except Exception as e:
        print(f"[API] create_bot 配置生成失败，回滚新建记录 bot={bot['id']}: {e}")
        try:
            BotManager.discard_created_bot(bot["id"])
        except Exception as rollback_exc:
            print(f"[API] create_bot 回滚失败 bot={bot['id']}: {rollback_exc}")
        raise
    return _attach_profit(bot)


@router.put("/{bot_id}")
async def update_bot(bot_id: int, payload: BotPayload):
    data = _normalize_pinned_pairs(
        _normalize_scanner_direction_targets(
            _normalize_grid_trend_filter(
                _normalize_manual_grid_config(payload.model_dump())
            )
        )
    )
    previous_bot = BotManager.get(bot_id)

    LicenseService.ensure_config_allowed(data)

    # ★ 调用网格资金校验
    _validate_grid_capital(data)
    _validate_pinned_pairs(data)
    _validate_pair_direction_unique(data, exclude_bot_id=bot_id)

    previous_row = BotManager.snapshot_bot_row(bot_id)
    try:
        bot = BotManager.update(bot_id, data)
        if not bot:
            raise HTTPException(404, "bot not found")
        ConfigService.generate_configs(bot_id, data)
        _initialize_empty_scanner_whitelist(bot_id, data)
        _seed_hedge_group_whitelist(data)
        _clear_manual_grid_kv(bot_id, data, previous_bot)
    except Exception as e:
        if previous_row:
            print(f"[API] update_bot 配置生成/保存失败，回滚 DB bot={bot_id}: {e}")
            try:
                BotManager.restore_bot_row(bot_id, previous_row)
            except Exception as rollback_exc:
                print(f"[API] update_bot 回滚 DB 失败 bot={bot_id}: {rollback_exc}")
            try:
                ConfigService.regenerate_bot_configs(bot_id)
            except Exception as rollback_exc:
                print(f"[API] update_bot 恢复旧配置失败 bot={bot_id}: {rollback_exc}")
        raise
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
    LicenseService.ensure_can_start()
    LicenseService.ensure_config_allowed(bot)
    if bot.get("status") == "draft":
        LicenseService.ensure_quota("bots")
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


@router.get("/{bot_id}/hedge-group-status")
async def hedge_group_status(bot_id: int):
    """对冲组动态白名单可观测状态：白名单/上次扫描/钉住/新增/移除/拦截原因/换币时间。"""
    bot = BotManager.get(bot_id)
    return _build_hedge_group_status(bot)


def _grid_pinned_pairs(grid_cfg: dict, side: str = "long") -> list:
    """多因子手选常驻白名单（非对冲网格按方向区分：做多 pinned_pairs / 做空 pinned_pairs_short）。"""
    if not isinstance(grid_cfg, dict) or bool(grid_cfg.get("hedge_mode")):
        return []
    key = "pinned_pairs_short" if side == "short" else "pinned_pairs"
    raw = grid_cfg.get(key)
    pairs = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip() and name.strip() not in pairs:
                pairs.append(name.strip())
    return pairs


@router.get("/{bot_id}/whitelist-status")
async def whitelist_status(bot_id: int, side: str = "long"):
    """多因子动态白名单运行态：有效白名单/是否扫描中/上次成功时间/最近一次扫描失败原因/
    每个白名单币未开仓原因（候选池 vs 开仓资格，便于前端解释为何白名单有币但未开仓）。"""
    import asyncio as _asyncio
    import time as _time
    from app.services.grid_scanner import OPTIMAL_MIN_SCORE
    state = ConfigManager.get_bot_kv(_whitelist_state_key(bot_id, side))
    lock = ConfigManager.get_bot_kv(_whitelist_lock_key(bot_id, side))
    state = state if isinstance(state, dict) else {}
    lock = lock if isinstance(lock, dict) else {}
    wl = state.get("whitelist")
    wl = [str(p) for p in wl if p] if isinstance(wl, list) else []
    scores = state.get("scores") if isinstance(state.get("scores"), dict) else {}
    stale_counts = state.get("stale_counts") if isinstance(state.get("stale_counts"), dict) else {}
    try:
        expire_at = float(lock.get("expire_at") or 0)
    except (TypeError, ValueError):
        expire_at = 0.0
    scanning = bool(lock.get("scanning")) and (expire_at <= 0 or _time.time() < expire_at)

    bot = BotManager.get(bot_id) or {}
    grid_cfg = {}
    if str(bot.get("strategyType") or "") == "grid":
        grid_cfg = ((bot.get("gridConfig") or {}).get("grid") or {})
    is_hedge = bool(grid_cfg.get("hedge_mode"))
    pinned = _grid_pinned_pairs(grid_cfg, side)
    pinned_set = set(pinned)
    if pinned:
        wl = list(dict.fromkeys(pinned + wl))
    try:
        max_open = max(1, int(bot.get("maxOpenTrades") or 1))
    except (TypeError, ValueError):
        max_open = 1
    try:
        min_score = _resolve_optimal_min_score(
            grid_cfg,
            is_hedge,
            hedge_default=HEDGE_OPTIMAL_MIN_SCORE,
            normal_default=OPTIMAL_MIN_SCORE,
        )
    except Exception:
        min_score = OPTIMAL_MIN_SCORE
    open_pairs = set()
    try:
        pos = await _asyncio.to_thread(PositionService.get_open_positions, bot_id)
        for _k in ("long", "short"):
            for t in (pos.get(_k) or []):
                p = str(t.get("pair") or "")
                if p:
                    open_pairs.add(p)
    except Exception:
        pass
    full = len(open_pairs) >= max_open
    try:
        raw_rej = ConfigManager.get_bot_kv(f"grid_whitelist_pair_status_{bot_id}_{side}")
        pair_rej = (raw_rej.get("pairs") if isinstance(raw_rej, dict) else {}) or {}
    except Exception:
        pair_rej = {}
    pair_status = []
    for p in wl:
        raw_sc = scores.get(p)
        try:
            sc = float(raw_sc) if raw_sc is not None else None
        except (TypeError, ValueError):
            sc = None
        rec = pair_rej.get(p) if isinstance(pair_rej, dict) else None
        reject_reason = rec.get("reason") if isinstance(rec, dict) else None
        reject_at = rec.get("at") if isinstance(rec, dict) else None
        is_pinned = p in pinned_set
        if p in open_pairs:
            status, reason = "holding", "holding"
        elif full:
            status, reason = "waiting", "slot_full"
        elif is_pinned:
            # 手选常驻白名单豁免评分准入，只需等待信号/风控
            status, reason = ("waiting", str(reject_reason)) if reject_reason else ("waiting", "waiting_signal")
        elif sc is None:
            status, reason = "waiting", "no_score"
        elif min_score is not None and sc < min_score:
            status, reason = "waiting", "score_low"
        elif reject_reason:
            status, reason = "waiting", str(reject_reason)
        else:
            status, reason = "waiting", "waiting_signal"
        pair_status.append({
            "pair": p,
            "status": status,
            "reason": reason,
            "score": sc,
            "min_score": min_score,
            "reject_at": reject_at,
            "pinned": is_pinned,
        })
    return {
        "whitelist": wl,
        "pinned_pairs": pinned,
        "scanning": scanning,
        "applied_at": state.get("applied_at"),
        "error": lock.get("error"),
        "error_code": lock.get("error_code"),
        "error_at": lock.get("error_at"),
        "scores": scores,
        "stale_counts": stale_counts,
        "open_pairs": sorted(open_pairs),
        "max_open_trades": max_open,
        "open_count": len(open_pairs),
        "full": full,
        "min_score": min_score,
        "pair_status": pair_status,
    }


# =========================================================
# 动态白名单相关 API
# =========================================================
class DynamicWhitelistRequest(BaseModel):
    bot_id: int
    side: str = "long"
    direction: str = "LONG"  # LONG 或 SHORT
    exclude_pairs: list[str] = []
    closed_pair: str = ""  # ★ 本次平仓触发替换的交易对


def _empty_whitelist_scan_reason(score_map, target_count, accumulate, optimal_min_score):
    """扫描后白名单仍为空时给出可读原因 → (error_code, error_message)。"""
    try:
        tc = int(target_count or 0)
    except (TypeError, ValueError):
        tc = 0
    scores = []
    for v in (score_map or {}).values():
        try:
            f = float(v)
            if f == f and abs(f) != float("inf"):
                scores.append(f)
        except (TypeError, ValueError):
            continue
    if tc <= 0:
        return "target_count_zero", "目标筛选数量为 0，请在多因子选币中设置做多/做空目标数量"
    if not scores:
        return "no_candidate", "扫描器无候选（TopN/硬过滤后为空），请放宽筛选范围或稍后重试"
    max_score = max(scores)
    try:
        min_score = float(optimal_min_score or 0)
    except (TypeError, ValueError):
        min_score = 0.0
    if accumulate and max_score < min_score:
        return (
            "optimal_score_too_high",
            f"最优筛选无达标币：全池最高分 {max_score:.1f} 低于准入最低分 {min_score:g}，"
            f"请降低准入最低分或关闭最优筛选模式",
        )
    return "no_candidate", f"未找到符合条件的交易对（已打分候选 {len(scores)} 个，目标数量 {tc}）"


@router.post("/{bot_id}/dynamic-whitelist-scan", dependencies=[Depends(get_service_or_current_user)])
async def dynamic_whitelist_scan(bot_id: int, payload: DynamicWhitelistRequest, request: Request):
    ensure_feature_unless_service(request, "scanner_multi")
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
    from app.services.grid_scanner import GridScanner, OPTIMAL_MIN_SCORE, evolve_whitelist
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
        # 对冲模式：多空两个独立机器人共用同一对冲评分榜，支持多对轮换（上限=交易对数）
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

    if is_hedge_grid:
        lock_key = f"hedge_group_scan_lock_{hedge_group}"
    else:
        lock_key = _whitelist_lock_key(bot_id, side)
    state_key = _whitelist_state_key(bot_id, side)
    now_ts = _time.time()
    closed_pair = str(payload.closed_pair or "")

    # 1) 写扫描锁（超时 240s 自动视为过期，防止异常卡死）
    ConfigManager.set_bot_kv(lock_key, {
        "scanning": True,
        "started_at": now_ts,
        "expire_at": now_ts + 240,
        "closed_pair": closed_pair,
    })

    try:
        # 对冲多对模式：对侧持有「本次被移除的交易对」时才挂起等待，
        # 其他对的持仓属正常并发，不再整组冻结。
        peer_open_pairs = set()
        if is_hedge_grid:
            peer_bot = _find_hedge_peer(bot, grid_config, side)
            peer_running = bool(peer_bot and peer_bot.get("status") == "running")
            if peer_bot and peer_running:
                try:
                    pos = await asyncio.to_thread(
                        PositionService.get_open_positions, peer_bot["id"]
                    )
                    for _k in ("long", "short"):
                        for t in (pos.get(_k) or []):
                            p = str(t.get("pair") or "")
                            if p:
                                peer_open_pairs.add(p)
                except Exception as e:
                    # 查不到持仓时保守处理：仅当存在待移除对时按仍持仓挂起
                    print(f"[API] 查询对侧机器人 {peer_bot.get('id')} 持仓失败: {e}")
                    if closed_pair:
                        peer_open_pairs.add(closed_pair)

            if closed_pair and closed_pair in peer_open_pairs:
                pending_key = f"hedge_pending_switch_{hedge_group}_{closed_pair}"
                ConfigManager.set_bot_kv(pending_key, {
                    "pending": True,
                    "side": side,
                    "bot_id": bot_id,
                    "closed_pair": closed_pair,
                    "set_at": now_ts,
                    "expire_at": now_ts + 7 * 86400,
                })
                ConfigManager.set_bot_kv(lock_key, {
                    "scanning": False,
                    "updated_at": now_ts,
                    "closed_pair": closed_pair,
                })
                _update_hedge_scan_status(
                    hedge_group, "deferred_peer_holding",
                    blocked_reason="peer_holding_pair",
                    closed_pair=closed_pair, open_pairs=peer_open_pairs,
                )
                return {
                    "success": False,
                    "deferred": True,
                    "reason": "hedge_peer_holding_pair",
                    "error": "对冲对侧仍有该交易对持仓，等待该对平仓后换币",
                }

        # 2) 基线白名单：对冲优先组快照，其次 state kv，回退 bot.pair
        current_pairs = [
            (item.get("name") if isinstance(item, dict) else item)
            for item in (bot.get("pair") or [])
        ]
        current_pairs = [p for p in current_pairs if isinstance(p, str) and p]

        baseline = list(current_pairs)
        if is_hedge_grid:
            group_pairs = _get_hedge_group_whitelist(hedge_group)
            if group_pairs:
                baseline = list(group_pairs)
        if not is_hedge_grid or not baseline:
            try:
                prev_state = ConfigManager.get_bot_kv(state_key)
                if isinstance(prev_state, dict) and isinstance(prev_state.get("whitelist"), list):
                    # 显式尊重空列表：平仓即移出成员后白名单可能为空，
                    # 不能回退到旧 bot.pair 把已移出的对重新带回基线
                    baseline = [str(p) for p in prev_state["whitelist"] if p]
            except Exception:
                pass

        # 手选常驻白名单（非对冲多因子，按方向）：恒在基线，不参与换币/淘汰
        pinned_pairs = (
            _grid_pinned_pairs(grid_config, side)
            if strategy_type == "grid" and not is_hedge_grid
            else []
        )
        if pinned_pairs:
            baseline = list(dict.fromkeys(pinned_pairs + baseline))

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

        # 白名单容量统一为 maxOpenTrades（对冲模式 = 交易对数）；
        # 普通模式每轮新增 target_count 个，最优筛选模式每轮新增 1 个且需达到最优门槛。
        accumulate = bool(filter_config.get("scanner_accumulate"))
        optimal_min_score = _resolve_optimal_min_score(
            filter_config,
            is_hedge_grid,
            hedge_default=HEDGE_OPTIMAL_MIN_SCORE,
            normal_default=OPTIMAL_MIN_SCORE,
        )
        # 换币最小增益门 + 未持仓成员滞回淘汰（实盘/回测同口径）
        swap_min_gain = _resolve_swap_min_score_gain(filter_config, is_hedge_grid)
        evict_stale_rounds, evict_hysteresis = _resolve_evict_params(filter_config)
        stale_key = (
            f"hedge_whitelist_stale_{hedge_group}"
            if is_hedge_grid
            else f"grid_whitelist_stale_{bot_id}_{side}"
        )
        try:
            _stale_raw = ConfigManager.get_bot_kv(stale_key)
            stale_counts = dict(_stale_raw) if isinstance(_stale_raw, dict) else {}
        except Exception:
            stale_counts = {}

        try:
            slot_cap = max(1, int(bot.get("maxOpenTrades") or 1))
        except (TypeError, ValueError):
            slot_cap = 1
        pinned_count = len(pinned_pairs)
        scan_slots = max(0, slot_cap - pinned_count)
        whitelist_cap = slot_cap
        # 信号驱动换币（多因子模式）：扫描候选池 = 剩余扫描槽位 × pool_mult（默认 3），
        # 与回测 _historical_whitelist_cap 同口径；pinned 占用的槽位不计入扫描容量。
        try:
            _sd_grid = grid_config if isinstance(grid_config, dict) else {}
            _sd_mf = (not bool(_sd_grid.get("hedge_mode"))) and bool(
                _sd_grid.get("dynamic_whitelist") or _sd_grid.get("scanner_enabled")
            )
            if _sd_mf:
                _pool_mult = int(float(_sd_grid.get("signal_candidate_pool_mult", 3) or 3))
                _pool_mult = max(1, min(10, _pool_mult))
                whitelist_cap = pinned_count + scan_slots * _pool_mult
        except (TypeError, ValueError):
            pass
        # 每轮新增/替换数量已内部化：0 表示自动（普通 min(3, cap)）；
        # 显式值 >0 时取 min(显式值, cap)；最优筛选模式每轮 1；对冲普通按 cap 轮换。
        try:
            _per_round = int(filter_config.get("scanner_per_round_batch", 0) or 0)
        except (TypeError, ValueError):
            _per_round = 0
        if is_hedge_grid:
            target_count = whitelist_cap if not accumulate else 1
        elif accumulate:
            target_count = 1
        else:
            target_count = min(_per_round if _per_round > 0 else 3, whitelist_cap)

        try:
            volume_top_n = int(filter_config.get("scanner_volume_top_n", 200))
            mcap_max_rank = int(filter_config.get("scanner_mcap_top_n", 200))
        except (TypeError, ValueError):
            ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
            _clear_hedge_pending(hedge_group, "invalid_scanner_top_n", pair=closed_pair or None)
            raise HTTPException(400, "扫描器 TopN 配置必须是整数")
        if not (0 <= volume_top_n <= 2000 and 0 <= mcap_max_rank <= 2000):
            ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
            _clear_hedge_pending(hedge_group, "scanner_top_n_out_of_range", pair=closed_pair or None)
            raise HTTPException(400, "扫描器 TopN 配置范围为 0 至 2000")
        # 候选池硬过滤默认值：ATR=3 / Hurst=0.65 / ADX=0（禁用），与现行一致
        try:
            min_atr_pct = float(filter_config.get("scanner_min_atr_pct", 3.0) or 3.0)
        except (TypeError, ValueError):
            min_atr_pct = 3.0
        try:
            max_hurst = float(filter_config.get("scanner_max_hurst", 0.65) or 0.65)
        except (TypeError, ValueError):
            max_hurst = 0.65
        try:
            max_adx = float(filter_config.get("scanner_max_adx", 0.0) or 0.0)
        except (TypeError, ValueError):
            max_adx = 0.0
        daily_trend_enable = bool(filter_config.get("scanner_daily_trend_enable", False))
        try:
            daily_ema_fast = max(2, int(filter_config.get("scanner_daily_ema_fast", 20) or 20))
        except (TypeError, ValueError):
            daily_ema_fast = 20
        try:
            daily_ema_mid = max(daily_ema_fast + 1, int(filter_config.get("scanner_daily_ema_mid", 50) or 50))
        except (TypeError, ValueError):
            daily_ema_mid = max(daily_ema_fast + 1, 50)
        try:
            daily_ema_slow = max(daily_ema_mid + 1, int(filter_config.get("scanner_daily_ema_slow", 200) or 200))
        except (TypeError, ValueError):
            daily_ema_slow = max(daily_ema_mid + 1, 200)

        added_pairs = []
        hedge_blocked_reason = ""
        hedge_removed_pairs = []
        if is_hedge_grid:
            score_map = await asyncio.to_thread(
                scanner.scan_hedge_scores,
                top_n=volume_top_n,
                mcap_max_rank=mcap_max_rank,
                min_atr_pct=min_atr_pct,
                max_hurst=max_hurst,
                max_adx=max_adx,
            )
            open_pairs = {str(p) for p in (payload.exclude_pairs or []) if p}
            open_pairs |= peer_open_pairs
            try:
                own_pos = await asyncio.to_thread(
                    PositionService.get_open_positions, bot_id
                )
                for _k in ("long", "short"):
                    for t in (own_pos.get(_k) or []):
                        p = str(t.get("pair") or "")
                        if p:
                            open_pairs.add(p)
            except Exception:
                pass
            closed_pairs = {closed_pair} if closed_pair else set()
            new_whitelist, added_pairs = _evolve_hedge_whitelist(
                baseline,
                score_map,
                open_pairs,
                cap=whitelist_cap,
                closed_pairs=closed_pairs,
                mode="accumulate" if accumulate else "normal",
                target_count=whitelist_cap,
                optimal_min_score=optimal_min_score,
                min_gain=swap_min_gain,
                evict_hysteresis=evict_hysteresis,
                evict_stale_rounds=evict_stale_rounds,
                stale_counts=stale_counts,
            )
            if not new_whitelist:
                err_code, err_msg = _empty_whitelist_scan_reason(
                    score_map, whitelist_cap, accumulate, optimal_min_score
                )
                ConfigManager.set_bot_kv(lock_key, {
                    "scanning": False, "updated_at": _time.time(),
                    "error": err_msg, "error_code": err_code, "error_at": _time.time(),
                })
                _update_hedge_scan_status(
                    hedge_group, "error", blocked_reason=err_code,
                    closed_pair=closed_pair, open_pairs=open_pairs,
                )
                _clear_hedge_pending(hedge_group, err_code, pair=closed_pair or None)
                return {"success": False, "error": err_msg, "error_code": err_code}

            # ★ 换币成本门：不满足则原地重置（保留原白名单，不换币）
            try:
                min_gain = float(grid_config.get("hedge_swap_min_score_gain", 0) or 0)
            except (TypeError, ValueError):
                min_gain = 0.0
            gated_wl, gated_added = _apply_swap_cost_gate(
                baseline, new_whitelist, added_pairs, score_map,
                closed_pairs=closed_pairs, min_gain=min_gain,
            )
            if gated_wl != new_whitelist or gated_added != added_pairs:
                hedge_blocked_reason = "cost_gate"
                print(
                    f"[API] 对冲换币被成本门拦截，原地重置 | group={hedge_group} | "
                    f"baseline={baseline} new={new_whitelist} -> keep={gated_wl} | "
                    f"min_gain={min_gain}"
                )
            new_whitelist, added_pairs = gated_wl, gated_added
            hedge_removed_pairs = [p for p in baseline if p not in set(new_whitelist)]
            new_pair = added_pairs[0] if added_pairs else new_whitelist[0]
            print(
                f"[API] 对冲多对扫描 | group={hedge_group} | "
                f"模式={'累积最优' if accumulate else '普通'}"
                f"{f'(≥{optimal_min_score:g})' if accumulate else ''} | "
                f"新增={added_pairs} | "
                f"移除={hedge_removed_pairs} | 钉住(持仓)={sorted(open_pairs)} | "
                f"交易对上限={whitelist_cap} | 白名单={new_whitelist} | "
                f"拦截={hedge_blocked_reason or '无'}"
            )
        else:
            # scan() 一次分析全池，scores 覆盖该方向全部已打分候选（硬过滤后）
            scan_result = await asyncio.to_thread(
                scanner.scan,
                1, 1,
                top_n=volume_top_n,
                mcap_max_rank=mcap_max_rank,
                min_atr_pct=min_atr_pct,
                max_hurst=max_hurst,
                max_adx=max_adx,
                daily_trend_enable=daily_trend_enable,
                daily_ema_fast=daily_ema_fast,
                daily_ema_mid=daily_ema_mid,
                daily_ema_slow=daily_ema_slow,
            )
            score_map = (
                (scan_result.get("scores") or {}).get(payload.direction.upper()) or {}
            )
            open_pairs = {str(p) for p in (payload.exclude_pairs or []) if p}
            closed_pairs = {payload.closed_pair} if payload.closed_pair else set()
            new_whitelist, added_pairs = evolve_whitelist(
                baseline,
                score_map,
                open_pairs,
                cap=whitelist_cap,
                mode="accumulate" if accumulate else "normal",
                target_count=target_count,
                closed_pairs=closed_pairs,
                optimal_min_score=optimal_min_score,
                accumulate_batch=1 if accumulate else max(1, min(3, int(target_count or 1))),
                min_gain=swap_min_gain,
                evict_hysteresis=evict_hysteresis,
                evict_stale_rounds=evict_stale_rounds,
                stale_counts=stale_counts,
                pinned=pinned_pairs,
            )
            # 换币成本门（非对冲多因子）：不满足最小增益则原地保留原白名单
            if swap_min_gain > 0 and added_pairs:
                gated_wl, gated_added = _apply_swap_cost_gate(
                    baseline,
                    new_whitelist,
                    added_pairs,
                    score_map,
                    closed_pairs=closed_pairs,
                    min_gain=swap_min_gain,
                )
                new_whitelist, added_pairs = gated_wl, gated_added
            if not new_whitelist:
                err_code, err_msg = _empty_whitelist_scan_reason(
                    score_map, target_count, accumulate, optimal_min_score
                )
                ConfigManager.set_bot_kv(lock_key, {
                    "scanning": False, "updated_at": _time.time(),
                    "error": err_msg, "error_code": err_code, "error_at": _time.time(),
                })
                _clear_hedge_pending(hedge_group, err_code, pair=closed_pair or None)
                return {
                    "success": False,
                    "error": err_msg,
                    "error_code": err_code,
                    "new_whitelist": [],
                    "baseline": list(baseline or []),
                }
            new_pair = added_pairs[0] if added_pairs else new_whitelist[0]
            mode_label = "累积最优" if accumulate else "普通"
            print(
                f"[API] {mode_label}扫描 | 新增={added_pairs} | "
                f"白名单容量={whitelist_cap} | 白名单={new_whitelist}"
            )

        # 持久化滞回淘汰计数（实盘跨轮状态，与回测策略属性同口径）
        try:
            ConfigManager.set_bot_kv(stale_key, dict(stale_counts or {}))
        except Exception:
            pass

        # 5) 网格：对所有新进入白名单的币预取区间
        pair_ranges = {}
        days = 30
        if strategy_type == "grid":
            days_map = {"aggressive": 7, "moderate": 30, "conservative": 90}
            days = days_map.get(
                str(grid_config.get("smart_range_mode", "moderate")).lower(), 30
            )
            baseline_set = set(baseline)
            pinned_set = set(pinned_pairs)
            for p in [p for p in new_whitelist if p not in baseline_set or p in pinned_set]:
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
                _clear_hedge_pending(hedge_group, "hedge_peer_missing", pair=closed_pair or None)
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

        main_reload_ok = True
        if whitelist_unchanged:
            success = True
        else:
            # 白名单变更与进程重启解耦：先配置落盘 + 热重载，成功则不重启整进程；
            # 仅当热重载失败时才重启兜底（非对冲与对冲同口径，降低高频换币重启成本）。
            main_reload_ok = await asyncio.to_thread(
                ConfigService.update_whitelist, bot_id, side, new_whitelist, True
            )
            success = True
            if not success:
                ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                _clear_hedge_pending(hedge_group, "whitelist_update_failed", pair=closed_pair or None)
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

        # 白名单无变化：对冲走软轮换（仅清该对运行态，不重启整进程），非对冲沿用重启。
        if whitelist_unchanged:
            restarted = False
            peer_restarted = False
            if is_hedge_grid:
                peer_bot = _find_hedge_peer(bot, grid_config, side)
                if not peer_bot:
                    ConfigManager.set_bot_kv(lock_key, {"scanning": False, "updated_at": _time.time()})
                    _clear_hedge_pending(hedge_group, "hedge_peer_missing_unchanged", pair=closed_pair or None)
                    return {"success": False, "error": "未找到对冲对侧机器人，无法同步换币"}
                peer_side = "short" if side == "long" else "long"
                peer_latest = BotManager.get(peer_bot["id"])
                peer_running = bool(peer_latest and peer_latest.get("status") == "running")
                peer_ok = True
                peer_pairs = set(_pair_names_from_bot(peer_bot))
                if peer_pairs != set(new_whitelist):
                    peer_ok = await asyncio.to_thread(
                        ConfigService.update_whitelist,
                        peer_bot["id"], peer_side, new_whitelist, True,
                    )
                if peer_running and not peer_ok:
                    await asyncio.to_thread(BotManager.restart, peer_bot["id"], True)
                    peer_restarted = True
                ConfigManager.set_bot_kv(
                    _whitelist_state_key(peer_bot["id"], peer_side),
                    {
                        "whitelist": new_whitelist,
                        "new_pair": new_pair,
                        "restarted": peer_restarted,
                        "synced_from": bot_id,
                        "scores": score_map,
                        "applied_at": _time.time(),
                    },
                )
                _set_hedge_group_whitelist(
                    hedge_group, new_whitelist, source="dynamic_scan",
                    open_pairs=open_pairs, added_pairs=added_pairs,
                    removed_pairs=hedge_removed_pairs, closed_pair=closed_pair,
                    blocked_reason=hedge_blocked_reason,
                    last_scan_result="unchanged",
                )
                _clear_hedge_pending(hedge_group, "unchanged_switch_done", pair=closed_pair or None)
                reset_pairs = [p for p in baseline if p not in set(new_whitelist)]
                if closed_pair and closed_pair not in reset_pairs:
                    reset_pairs.append(closed_pair)
                _clear_removed_pair_runtime(
                    reset_pairs,
                    [(bot_id, side), (peer_bot["id"], peer_side)],
                )
            else:
                # 白名单无变化：配置未改，无需重启（仅更新状态 KV/scores，策略实时读取）
                restarted = False
            ConfigManager.set_bot_kv(state_key, {
                "whitelist": new_whitelist,
                "pinned_pairs": pinned_pairs,
                "new_pair": new_pair,
                "restarted": restarted,
                "unchanged": True,
                "scores": score_map,
                "stale_counts": dict(stale_counts or {}),
                "applied_at": _time.time(),
            })
            ConfigManager.set_bot_kv(lock_key, {
                "scanning": False,
                "completed_at": _time.time(),
                "new_pair": new_pair,
                "new_whitelist": new_whitelist,
                "unchanged": True,
            })
            unchanged_msg = (
                "白名单无变化（本轮无新增达标币）"
                if not added_pairs
                else f"白名单无变化（{new_pair} 已在有效名单内）"
            )
            return {
                "success": True,
                "new_pair": new_pair,
                "new_pair_range": new_pair_range,
                "new_whitelist": new_whitelist,
                "restarted": restarted and (peer_restarted if is_hedge_grid else True),
                "unchanged": True,
                "message": unchanged_msg
                           + (
                               "，对冲两侧已重启"
                               if is_hedge_grid and (restarted or peer_restarted)
                               else ("，对冲白名单已热更新（无需重启）" if is_hedge_grid else "，无需重启")
                           ),
            }

        # 重启前清理旧的动态区间 KV（仅非对冲重启路径；对冲软轮换按 pair 局部清理）
        if strategy_type == "grid" and not is_hedge_grid:
            for runtime_key in (
                    f"grid_runtime_lower_{bot_id}_{side}",
                    f"grid_runtime_upper_{bot_id}_{side}",
                    f"grid_runtime_state_{bot_id}_{side}",
            ):
                try:
                    ConfigManager.set_bot_kv(runtime_key, None)
                except Exception as e:
                    print(f"[API] 清理 {runtime_key} 失败（非致命）: {e}")

        # 6) 让新配置/白名单真正生效；对冲软轮换失败才重启，任一步失败回滚两腿。
        restarted = False
        peer_restarted = False
        try:
            if is_hedge_grid:
                latest_bot = BotManager.get(bot_id)
                main_running = bool(latest_bot and latest_bot.get("status") == "running")
                if main_running and not main_reload_ok:
                    print(f"[API] 对冲热重载失败，回退重启 bot={bot_id}")
                    await asyncio.to_thread(BotManager.restart, bot_id, True)
                    restarted = True
                if not peer_bot:
                    raise RuntimeError("未找到对冲对侧机器人，无法同步换币")
                peer_ok = await asyncio.to_thread(
                    ConfigService.update_whitelist,
                    peer_bot["id"], peer_side, new_whitelist, True,
                )
                peer_latest = BotManager.get(peer_bot["id"])
                peer_running = bool(peer_latest and peer_latest.get("status") == "running")
                if peer_running and not peer_ok:
                    print(f"[API] 对冲对侧热重载失败，回退重启 peer={peer_bot['id']}")
                    await asyncio.to_thread(BotManager.restart, peer_bot["id"], True)
                    peer_restarted = True
                ConfigManager.set_bot_kv(
                    _whitelist_state_key(peer_bot["id"], peer_side),
                    {
                        "whitelist": new_whitelist,
                        "new_pair": new_pair,
                        "restarted": peer_restarted,
                        "synced_from": bot_id,
                        "scores": score_map,
                        "applied_at": _time.time(),
                    },
                )
                print(
                    f"[API] 对冲对侧机器人已同步(软轮换) | peer={peer_bot['id']} "
                    f"side={peer_side} pairs={new_whitelist} "
                    f"restarted={restarted}/{peer_restarted}"
                )
                _set_hedge_group_whitelist(
                    hedge_group, new_whitelist, source="dynamic_scan",
                    open_pairs=open_pairs, added_pairs=added_pairs,
                    removed_pairs=hedge_removed_pairs, closed_pair=closed_pair,
                    blocked_reason="", last_scan_result="updated",
                )
                _clear_hedge_pending(hedge_group, "switch_done", pair=closed_pair or None)
                reset_pairs = [p for p in baseline if p not in set(new_whitelist)]
                if closed_pair and closed_pair not in reset_pairs:
                    reset_pairs.append(closed_pair)
                _clear_removed_pair_runtime(
                    reset_pairs,
                    [(bot_id, side), (peer_bot["id"], peer_side)],
                )
                try:
                    ConfigManager.set_bot_kv(
                        f"hedge_swap_meta_{hedge_group}",
                        {
                            "last_swap_at": _time.time(),
                            "whitelist": new_whitelist,
                        },
                    )
                except Exception:
                    pass
            else:
                latest_bot = BotManager.get(bot_id)
                if latest_bot and latest_bot.get("status") == "running" and not main_reload_ok:
                    print(f"[API] 白名单热重载失败，回退重启 bot={bot_id} 使新白名单生效...")
                    await asyncio.to_thread(BotManager.restart, bot_id, True)
                    restarted = True
        except Exception as e:
            rollback_errors = _rollback(f"hedge_switch_failed:{e}")
            ConfigManager.set_bot_kv(lock_key, {
                "scanning": False,
                "error_at": _time.time(),
                "error": str(e),
            })
            _clear_hedge_pending(hedge_group, f"switch_failed:{e}", pair=closed_pair or None)
            return {
                "success": False,
                "error": f"对冲换币失败: {e}",
                "rollback_errors": rollback_errors,
            }

        ConfigManager.set_bot_kv(state_key, {
            "whitelist": new_whitelist,
            "pinned_pairs": pinned_pairs,
            "new_pair": new_pair,
            "restarted": restarted,
            "scores": score_map,
            "stale_counts": dict(stale_counts or {}),
            "applied_at": _time.time(),
        })
        ConfigManager.set_bot_kv(lock_key, {
            "scanning": False,
            "completed_at": _time.time(),
            "new_pair": new_pair,
            "new_whitelist": new_whitelist,
        })

        if is_hedge_grid:
            mode_msg = "（已重启兜底）" if (restarted or peer_restarted) else "（热更新，无需重启）"
            base_msg = (
                f"已更新白名单并生效，新增/替换币种 {', '.join(added_pairs)}"
                if added_pairs
                else "白名单已更新并生效"
            )
            return {
                "success": True,
                "new_pair": new_pair,
                "new_pair_range": new_pair_range,
                "new_whitelist": new_whitelist,
                "restarted": restarted or peer_restarted,
                "message": base_msg + mode_msg,
            }
        return {
            "success": True,
            "new_pair": new_pair,
            "new_pair_range": new_pair_range,
            "new_whitelist": new_whitelist,
            "restarted": restarted,
            "message": (
                f"已更新白名单并生效，新增/替换币种 {', '.join(added_pairs)}"
                if added_pairs
                else "白名单已更新并生效"
            ),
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
            _clear_hedge_pending(hedge_group, f"exception:{e}", pair=closed_pair or None)
        ConfigManager.set_bot_kv(lock_key, {
            "scanning": False,
            "error_at": _time.time(),
            "error": str(e),
        })
        detail = f"动态白名单扫描失败: {str(e)}"
        if rollback_errors:
            detail += f" | rollback_errors={rollback_errors}"
        raise HTTPException(500, detail)