# ============================================================
# 网格目标止盈估算纯逻辑（自 position_service.py 拆分，P1-2C）
# 与 GridBotBase、前端 src/config/gridMath.js 三方同口径：
#   _grid_reduce_distance/_grid_step_at_price/_grid_slot_reduce_levels/
#   _grid_newest_slot_reduce/_grid_reduce_chain 五函数签名与排序不得改动。
# 跨模块调用（_extract_trades/_load_custom_data/get_snapshot）为函数内懒加载转发，
# 避免与 position_profit/主体形成循环导入。BotManager/ConfigService 经参数/导入注入，
# _price_decimals_cache 缓存字典亦由本模块持有（get_price_decimals 公开接口在此）。
# ============================================================
import json
from datetime import datetime, timezone

from app.core.crypto import decrypt_account  # noqa: F401  (与主体共享解密入口，防未来扩展)
from app.services.bot_manager import BotManager
from app.services.bot_runtime import get_bot_db_path
from app.services.config_service import ConfigService
from app.services.exchange_service import ExchangeService

_price_decimals_cache = {}


def _extract_trades(data):
    from app.services.position_profit import _extract_trades as _fn
    return _fn(data)


def _load_custom_data(trade_ids, db_path, cache_key=None):
    from app.services.position_profit import _load_custom_data as _fn
    return _fn(trade_ids, db_path, cache_key=cache_key)


def get_snapshot(bot_id=None, cache_seconds=5, dry_run=None, account_id=None):
    from app.services.position_service import PositionService
    return PositionService.get_snapshot(bot_id=bot_id, cache_seconds=cache_seconds, dry_run=dry_run, account_id=account_id)


def _get_roi_levels(bot_id: int, side: str):

    bot = BotManager.get(bot_id)
    if not bot:
        return []

    # DCA 前端只提交 longConfig（shortConfig 恒为空），空侧回退到 longConfig
    cfg = bot.get(f"{side}Config") or bot.get("longConfig") or {}
    if not isinstance(cfg, dict):
        return []

    return (cfg.get("tp", {}) or {}).get("roi_levels", []) or []

def _current_roi(holding_minutes, roi_levels):
    """根据持仓分钟数，从 roi_levels 里挑出当前档位对应的 roi(%)"""
    roi = 0
    for level in sorted(roi_levels, key=lambda x: x.get("minutes", 0)):
        if holding_minutes >= level.get("minutes", 0):
            roi = level.get("roi", 0)
    return roi

# =========================================================
# 网格机器人：目标止盈 = 预计下次减仓价对应的收益率
# =========================================================

def _f(value, default=0.0):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f

def _stored_json(value):
    """trade_custom_data 里的值可能是 JSON 字符串、Python repr 或已解析对象"""
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("[") or s.startswith("{"):
            try:
                return json.loads(s)
            except Exception:
                return s
        return s
    return value

def _bot_exchange_ctx(bot, side=None):
    """解析 bot 的交易所名与交易模式（futures/spot），供精度查询使用。"""
    exchange = None
    trading_mode = None
    acct = (bot or {}).get("exchangeAccountJson") or {}
    if isinstance(acct, dict):
        exchange = acct.get("exchange")
    bot_id = (bot or {}).get("id")
    if bot_id:
        try:
            cfg_path = ConfigService.config_path(int(bot_id), side or "long")
            if cfg_path.exists():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not exchange:
                    exchange = (cfg.get("exchange") or {}).get("name")
                trading_mode = cfg.get("trading_mode") or trading_mode
        except Exception:
            pass
    return exchange or "binance", (trading_mode or "futures")

def _price_decimals(bot, pair, side=None):
    """交易对 tick 精度对应的小数位数；无法解析返回 None。"""
    if not pair:
        return None
    exchange, mode = _bot_exchange_ctx(bot, side)
    key = (exchange, mode, pair)
    if key not in _price_decimals_cache:
        try:
            _price_decimals_cache[key] = ExchangeService.get_price_decimals(
                pair, trading_mode=mode, exchange=exchange
            )
        except Exception:
            _price_decimals_cache[key] = None
    return _price_decimals_cache[key]

def get_price_decimals(bot_id: int, pair: str, side: str | None = None):
    """公开接口：按 bot 解析交易对价格小数位（tick 精度）。"""
    bot = BotManager.get(bot_id)
    if not bot:
        return None
    return _price_decimals(bot, pair, side)

def _round_price(value, decimals):
    """按 tick 精度舍入；decimals 为 None 时退回 8 位。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return value
    if decimals is None:
        return round(v, 8)
    return round(v, int(decimals))

def _grid_cfg(bot):
    cfg = (bot or {}).get("gridConfig") or {}
    if not isinstance(cfg, dict):
        return {}
    inner = cfg.get("grid")
    return inner if isinstance(inner, dict) else cfg

def _grid_levels_list(lower, upper, count, algo):
    """与 GridBotBase._build_grid_levels 保持一致：区间等分参考线（含上下边界）"""
    if count <= 0 or upper <= lower or lower <= 0:
        return []
    if algo == "geometric":
        try:
            ratio = (upper / lower) ** (1.0 / count)
            return [lower * (ratio ** i) for i in range(count + 1)]
        except Exception:
            return []
    step = (upper - lower) / count
    return [lower + step * i for i in range(count + 1)]

def _grid_step(lower, upper, count, algo):
    """与 GridBotBase._get_grid_step_for_bounds 保持一致"""
    if count <= 0 or upper <= lower or lower <= 0:
        return 0.0
    if algo == "geometric":
        try:
            ratio = (upper / lower) ** (1.0 / count)
            return lower * (ratio - 1.0)
        except Exception:
            return 0.0
    return (upper - lower) / count

def _grid_step_at_price(lower, upper, count, algo, price):
    """与 GridBotBase._grid_step_at_price 一致：等比网格按该格价格取步长。"""
    step = _grid_step(lower, upper, count, algo)
    if step <= 0 or str(algo).lower() != "geometric" or count <= 0:
        return step
    if price <= 0:
        # 金标准：等比且 price<=0 返回 0（与策略 pure_grid_step_at_price、前端 gridStepAtPrice 同口径）
        return 0.0
    try:
        ratio = (upper / lower) ** (1.0 / count)
        return price * (ratio - 1.0) if ratio > 1 else 0.0
    except Exception:
        return step

def _grid_mode(g: dict) -> str:
    """classic / scalping / follow；旧配置没有 grid_mode 时按 tp 推导。"""
    mode = str((g or {}).get("grid_mode") or "").strip().lower()
    if mode in ("classic", "scalping", "follow"):
        return mode
    return "scalping" if _f((g or {}).get("tp_per_grid_pct")) > 0 else "classic"

def _effective_tp_pct(g: dict) -> float:
    """经典网格强制 0；其余模式使用配置的百分比（缺失时默认 0.5）。"""
    if _grid_mode(g) == "classic":
        return 0.0
    tp_pct = _f((g or {}).get("tp_per_grid_pct"))
    return tp_pct if tp_pct > 0 else 0.5

def _grid_reduce_distance(anchor, step, tp_pct) -> float:
    """统一止盈距离：tp_per_grid_pct > 0 用锚点百分比，否则用网格步长。
    与 GridBotBase._grid_reduce_distance 保持完全一致。"""
    try:
        a = float(anchor)
    except (TypeError, ValueError):
        return 0.0
    try:
        p = float(tp_pct)
    except (TypeError, ValueError):
        p = 0.0
    if a <= 0:
        # 金标准：anchor<=0 返回 0（与策略 pure_grid_reduce_distance、前端 gridReduceDistance 同口径）
        return 0.0
    if a > 0 and p > 0:
        return a * p / 100.0
    try:
        s = float(step)
    except (TypeError, ValueError):
        return 0.0
    return s if s > 0 else 0.0

def _grid_next_reduce(anchor, step, tp_pct, is_short: bool) -> float:
    """减仓触发价 = 锚点 ∓ 统一止盈距离（空头向下、多头向上）。"""
    distance = _grid_reduce_distance(anchor, step, tp_pct)
    if distance <= 0:
        return 0.0
    try:
        a = float(anchor)
    except (TypeError, ValueError):
        return 0.0
    return a - distance if is_short else a + distance

def _grid_reduce_chain(anchor, step, tp_pct, is_short: bool, count: int, lo: float, hi: float):
    """按统一止盈口径展开减仓链：百分比模式逐格复利，步长模式等距。"""
    levels = []
    try:
        p = float(anchor)
        pct = float(tp_pct)
    except (TypeError, ValueError):
        return levels
    limit = max(0, int(count)) + 2
    if pct > 0:
        while len(levels) < limit:
            d = _grid_reduce_distance(p, step, pct)
            if d <= 0:
                break
            p = p - d if is_short else p + d
            if is_short and p < lo:
                break
            if not is_short and p > hi:
                break
            levels.append(p)
    else:
        try:
            s = float(step)
        except (TypeError, ValueError):
            return levels
        p = p - s if is_short else p + s
        while len(levels) < limit:
            if is_short and p < lo:
                break
            if not is_short and p > hi:
                break
            levels.append(p)
            p = p - s if is_short else p + s
    return levels

def _grid_slot_reduce_levels(positions, step, tp_pct, is_short: bool, lo: float, hi: float,
                             lower=0.0, upper=0.0, count=0, algo="arithmetic"):
    """每个持仓格自己的止盈价（与 GridBotBase._grid_slot_reduce_targets 同口径）。
    lo/hi 仅保留参数兼容，不再过滤：策略实际触发不按网格边界裁剪。"""
    levels = []
    for val in (positions or {}).values():
        if not isinstance(val, dict):
            continue
        entry = _f(val.get("entry"))
        qty = _f(val.get("qty"))
        if entry <= 0 or qty <= 0:
            continue
        slot_step = _grid_step_at_price(
            lower, upper, count, algo, entry
        ) if lower > 0 and upper > lower else step
        target = _grid_next_reduce(
            entry, slot_step, tp_pct, is_short
        )
        if target <= 0:
            continue
        levels.append(target)
    return sorted({round(v, 10) for v in levels})

def _grid_newest_slot_reduce(positions, step, tp_pct, is_short: bool,
                             lower=0.0, upper=0.0, count=0, algo="arithmetic") -> float:
    """最新剩余格自己的止盈价；无持仓格时返回 0。"""
    best_idx = None
    best_entry = 0.0
    for key, val in (positions or {}).items():
        if not isinstance(val, dict):
            continue
        try:
            idx = int(key)
            entry = _f(val.get("entry"))
            qty = _f(val.get("qty"))
        except (TypeError, ValueError):
            continue
        if entry > 0 and qty > 0 and (best_idx is None or idx > best_idx):
            best_idx = idx
            best_entry = entry
    if best_entry <= 0:
        return 0.0
    slot_step = _grid_step_at_price(
        lower, upper, count, algo, best_entry
    ) if lower > 0 and upper > lower else step
    return _grid_next_reduce(
        best_entry, slot_step, tp_pct, is_short
    )

def _grid_tp_roi(trade: dict, custom: dict, bot: dict, side: str):
    """网格持仓的下次减仓价 = 锚点 ∓ 统一止盈距离。
    收益率按 freqtrade profit_pct 口径估算：(减仓价/open_rate - 1) * 杠杆。"""
    try:
        positions = _stored_json(custom.get("grid_positions"))
        if not isinstance(positions, dict) or not positions:
            return None

        g = _grid_cfg(bot)
        lower = _f(custom.get("grid_dyn_lower"))
        upper = _f(custom.get("grid_dyn_upper"))
        if not (lower > 0 and upper > lower):
            lower = _f(g.get("lower_price"))
            upper = _f(g.get("upper_price"))
        count = int(_f(g.get("grid_count"), 0))
        step = _grid_step(
            lower, upper, count, str(g.get("spacing_algo", "arithmetic"))
        )
        if step <= 0:
            return None

        is_short = side == "short"
        anchor = _grid_anchor_price(custom, positions, trade)
        if anchor <= 0:
            return None
        anchor_step = _grid_step_at_price(
            lower, upper, count, str(g.get("spacing_algo", "arithmetic")), anchor
        )
        next_reduce = _grid_next_reduce(
            anchor, anchor_step, _effective_tp_pct(g), is_short
        )
        if next_reduce <= 0:
            return None
        open_rate = _f(trade.get("open_rate"))
        if open_rate <= 0:
            return None
        leverage = _f(trade.get("leverage"), 1.0) or 1.0
        if is_short:
            return (1.0 - next_reduce / open_rate) * leverage * 100.0
        return (next_reduce / open_rate - 1.0) * leverage * 100.0
    except Exception:
        return None

# =========================================================
# 网格机器人：各持仓交易对的预期加仓/减仓价位线
# =========================================================

def _grid_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
    """减仓锚点 = 下一剩余格 entry（LIFO 最新一格）；无持仓格时回退
    grid_last_fill_price / open_rate。与 GridBotBase._grid_anchor_price 一致。"""
    reduce_anchor = _f(custom.get("grid_reduce_anchor_price"))
    best_idx = None
    best_entry = 0.0
    for key, val in (positions or {}).items():
        if not isinstance(val, dict):
            continue
        try:
            idx = int(key)
            entry = _f(val.get("entry"))
            qty = _f(val.get("qty"))
        except (TypeError, ValueError):
            continue
        if entry > 0 and qty > 0 and (best_idx is None or idx > best_idx):
            best_idx = idx
            best_entry = entry
    if best_entry > 0:
        if reduce_anchor > 0 and abs(reduce_anchor - best_entry) <= max(
            1e-8, best_entry * 1e-9
        ):
            return reduce_anchor
        return best_entry
    last_fill = _f(custom.get("grid_last_fill_price"))
    if last_fill > 0:
        return last_fill
    return _f(trade.get("open_rate"))

def _grid_add_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
    """加仓链锚点 = grid_add_anchor_price；缺失时回退减仓锚点（最新剩余格）。
    与 GridBotBase 保持一致：加仓锚点独立，减仓按每格 entry 独立计算。"""
    add_anchor = _f(custom.get("grid_add_anchor_price"))
    if add_anchor > 0:
        return add_anchor
    return _grid_anchor_price(custom, positions, trade)

def get_grid_levels(bot_id: int, dry_run: bool | None = None):
    """按 GridBotBase 锚定跟踪网格逻辑计算每个持仓交易对的预期加仓/减仓价位链。

    锚点 = 下一剩余格 entry（LIFO 最新一格），不是最近成交价；
    多头：加仓链 add_anchor-step 向下、减仓链按每格 entry 独立计算止盈价；
    空头镜像。加仓链始终返回：策略加仓不受 trailing_up/trailing_down 控制，
    trailing 仅决定区间是否跟随价格平移。
    """
    bot = BotManager.get(bot_id)
    if not bot or (bot.get("strategyType") or "dca") != "grid":
        return []

    snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run)
    g = _grid_cfg(bot)
    count = int(_f(g.get("grid_count"), 0))
    algo = str(g.get("spacing_algo", "arithmetic")).lower()

    result = []
    for side in ("long", "short"):
        trades = _extract_trades(snapshot.get(f"{side}_status"))
        if not trades:
            continue
        custom_map = _load_custom_data(
            [t.get("trade_id") for t in trades if t.get("trade_id")],
            get_bot_db_path(bot_id, side),
            cache_key=(bot_id, side),
        )
        is_short = side == "short"

        for t in trades:
            pair = t.get("pair")
            if not pair:
                continue
            # ★ tick 精度：图表线/预览价按交易所 PRICE_FILTER 小数位渲染
            price_decimals = _price_decimals(bot, pair, side)
            custom = custom_map.get(t.get("trade_id")) or {}
            positions = _stored_json(custom.get("grid_positions"))
            if not isinstance(positions, dict) or not positions:
                continue

            lower = _f(custom.get("grid_dyn_lower"))
            upper = _f(custom.get("grid_dyn_upper"))
            if not (lower > 0 and upper > lower):
                lower = _f(g.get("lower_price"))
                upper = _f(g.get("upper_price"))
            step = _grid_step(lower, upper, count, algo)
            if step <= 0:
                continue

            anchor = _grid_anchor_price(custom, positions, t)
            if anchor <= 0:
                continue
            add_anchor = _grid_add_anchor_price(custom, positions, t)
            if add_anchor <= 0:
                add_anchor = anchor

            # ★ 动态加仓步长：与 GridBotBase._grid_add_step_mult 同口径，
            #   mult = 1 + factor * streak^1.5，仅加仓链使用，减仓链不变
            add_step = _grid_step_at_price(
                lower, upper, count, algo, add_anchor
            )
            if add_step <= 0:
                add_step = step
            if bool(g.get("dynamic_step_enable")):
                try:
                    streak = int(float(custom.get("grid_add_streak") or 0))
                except (TypeError, ValueError):
                    streak = 0
                if streak > 0:
                    try:
                        factor = float(g.get("dynamic_step_factor", 0.2) or 0.0)
                    except (TypeError, ValueError):
                        factor = 0.2
                    if factor > 0:
                        add_step = step * (1.0 + factor * (streak ** 1.5))

            lo = lower if lower > 0 else 0.0
            hi = upper if upper > 0 else float("inf")
            add_chain = []
            if is_short:
                p = add_anchor + add_step
                for _ in range(count + 2):
                    if p > hi:
                        break
                    add_chain.append(p)
                    p += add_step
            else:
                p = add_anchor - add_step
                for _ in range(count + 2):
                    if p < lo:
                        break
                    add_chain.append(p)
                    p -= add_step
            add_lines = add_chain

            tp_pct = _effective_tp_pct(g)
            reduce_lines = _grid_slot_reduce_levels(
                positions, step, tp_pct, is_short, lo, hi,
                lower=lower, upper=upper, count=count, algo=algo,
            )

            # 实际减仓次数 ≈ 有效格位数（每次减仓一格量、LIFO 扣最新格，
            # 价格单边走完链条即可全平）；合并格等边界情况为近似值
            actual_reduce_count = sum(
                1 for v in positions.values()
                if isinstance(v, dict)
                and _f(v.get("entry")) > 0
                and _f(v.get("qty")) > 0
            )
            # 下一次减仓价 = 最新剩余格自己的止盈价。
            next_reduce = _grid_newest_slot_reduce(
                positions, step, tp_pct, is_short,
                lower=lower, upper=upper, count=count, algo=algo,
            )
            grid_lines = _grid_levels_list(lower, upper, count, algo)
            result.append({
                "pair": pair,
                "side": side,
                "price_decimals": price_decimals,
                "anchor": _round_price(anchor, price_decimals),
                "lower": lower,
                "upper": upper,
                "next_reduce": (
                    _round_price(next_reduce, price_decimals)
                    if next_reduce else None
                ),
                "actual_reduce_count": actual_reduce_count,
                "grid_lines": [
                    _round_price(v, price_decimals) for v in grid_lines
                ],
                "add_lines": sorted({
                    _round_price(v, price_decimals) for v in add_lines
                }),
                "reduce_lines": sorted({
                    _round_price(v, price_decimals) for v in reduce_lines
                }),
            })
    return result

# =========================================================
# 时间计算
# =========================================================

def _holding_minutes(open_date_str):
    try:
        open_time = datetime.fromisoformat(open_date_str)
        if open_time.tzinfo is None:
            open_time = open_time.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return int((now - open_time).total_seconds() / 60)
    except Exception as e:
        print("holding_minutes error:", open_date_str, e)
        return 0

def _holding_minutes_from_ts(ts):
    try:
        if ts is None:
            return 0
        if isinstance(ts, (int, float)):
            ts = float(ts)
            if ts > 1e12:
                ts = ts / 1000.0
            open_time = datetime.fromtimestamp(ts, tz=timezone.utc)
        else:
            open_time = datetime.fromisoformat(str(ts))
            if open_time.tzinfo is None:
                open_time = open_time.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return int((now - open_time).total_seconds() / 60)
    except Exception as e:
        print("holding_minutes_from_ts error:", ts, e)
        return 0
