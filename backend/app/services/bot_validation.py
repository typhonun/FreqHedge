# backend/app/services/bot_validation.py
"""Bot 保存校验与归一化（自 api/bots.py 外提，纯搬移无行为变更）。"""
from fastapi import HTTPException

from app.core.config_manager import ConfigManager
from app.core.defaults import normalize_grid_trend_filter, normalize_hedge_tp_config
from app.services.bot_manager import BotManager
from app.services.exchange_service import ExchangeService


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


def _pinned_pairs_key(side: str) -> str:
    """手选常驻白名单字段名：做多用 pinned_pairs，做空用 pinned_pairs_short。"""
    return "pinned_pairs_short" if side == "short" else "pinned_pairs"


def _clean_pinned_names(raw) -> list:
    pairs = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip() and name.strip() not in pairs:
                pairs.append(name.strip())
    return pairs


def _grid_pinned_pairs_for_data(data: dict, side: str = "long") -> list:
    """从保存 payload 中取多因子手选常驻白名单（非对冲网格，按方向区分）。"""
    base = data.get("base") or {}
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    if base.get("strategyType") != "grid" or bool(grid.get("hedge_mode")):
        return []
    return _clean_pinned_names(grid.get(_pinned_pairs_key(side)))


def _normalize_pinned_pairs(data: dict) -> dict:
    """归一化多因子手选常驻白名单（grid.pinned_pairs / grid.pinned_pairs_short）。

    非对冲多因子网格按方向保留对应字段（做空按方向清空对应字段，
    双向 both 两者都保留）；其它模式清空，保证实盘/回测一致。
    """
    base = data.get("base") or {}
    grid_config = data.get("gridConfig")
    if not isinstance(grid_config, dict):
        return data
    grid = grid_config.get("grid")
    if not isinstance(grid, dict):
        grid = dict(grid_config) if grid_config else {}
        grid_config["grid"] = grid
    is_scanner = (
        str(base.get("pairSelectionMode") or "").lower() == "scanner"
        or bool(grid.get("smart_range_mode"))
    )
    valid_mode = (
        base.get("strategyType") == "grid"
        and is_scanner
        and not bool(grid.get("hedge_mode"))
    )
    enable_long = bool(base.get("enableLong", True))
    enable_short = bool(base.get("enableShort", False))
    for side, enabled in (("long", enable_long), ("short", enable_short)):
        key = _pinned_pairs_key(side)
        pairs = _clean_pinned_names(grid.get(key)) if (valid_mode and enabled) else []
        grid[key] = pairs
    # 多因子非对冲的「网格平仓后入场」只对手选常驻交易对生效：
    # 当前方向无手选常驻时强制关闭，避免旧配置/API 提交残留 true。
    if valid_mode:
        sides = []
        if enable_long:
            sides.append("long")
        if enable_short:
            sides.append("short")
        if sides and not any(
            grid.get(_pinned_pairs_key(s)) for s in sides
        ):
            grid["restart_after_all_tp"] = False
    return data


def _validate_pinned_pairs(data: dict):
    """手选常驻白名单校验：每个方向数量不得超过最大持仓数。"""
    base = data.get("base") or {}
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    try:
        max_open = max(1, int(base.get("maxOpenTrades") or 1))
    except (TypeError, ValueError):
        max_open = 1
    for side, label in (("long", "做多"), ("short", "做空")):
        pairs = grid.get(_pinned_pairs_key(side)) or []
        if not pairs:
            continue
        if len(pairs) > max_open:
            raise HTTPException(
                400,
                f"{label}手选常驻交易对数量 {len(pairs)} 超过最大持仓数 {max_open}",
            )


def _initialize_empty_scanner_whitelist(bot_id: int, data: dict):
    """Keep the runtime whitelist aligned with an empty/non-empty scanner configuration."""
    base = data.get("base") or {}
    if base.get("pairSelectionMode") not in ("scanner", "hedge"):
        return

    is_empty = not base.get("pair")
    for side, enabled in (
        ("long", base.get("enableLong")),
        ("short", base.get("enableShort")),
    ):
        if enabled:
            key = f"grid_whitelist_state_{bot_id}_{side}"
            if is_empty:
                seed = list(_grid_pinned_pairs_for_data(data, side))
                ConfigManager.set_bot_kv(key, {
                    "whitelist": seed,
                    "pinned_pairs": seed,
                })
            else:
                state = ConfigManager.get_bot_kv(key)
                if isinstance(state, dict) and state.get("whitelist") == []:
                    ConfigManager.set_bot_kv(key, None)


def _seed_hedge_group_whitelist(data: dict):
    """对冲组白名单快照兜底：手选交易对保存时与组快照完全不相交则重建。

    组名由机器人名推导，重建同名组会命中旧快照（如"未命名机器人"），
    导致策略侧 _get_effective_whitelist 永远返回旧名单、手选 pair 被静默拦截。
    仅当快照缺失/损坏或与手选 pair 完全不相交时写入，避免覆盖扫描演化出的名单。
    """
    base = data.get("base") or {}
    grid = ((data.get("gridConfig") or {}).get("grid") or {})
    if not (base.get("pairSelectionMode") == "hedge" or grid.get("hedge_mode")):
        return
    pairs = []
    for item in base.get("pair") or []:
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name:
            pairs.append(name)
    pairs = list(dict.fromkeys(pairs))
    if not pairs:
        return
    group = str(grid.get("hedge_group") or "").strip()
    if not group:
        return
    key = f"hedge_group_whitelist_{group}"
    try:
        snap = ConfigManager.get_bot_kv(key)
        if isinstance(snap, dict):
            current = [str(p) for p in (snap.get("whitelist") or []) if p]
            if current and set(current) & set(pairs):
                return
        import time as _time
        ConfigManager.set_bot_kv(key, {
            "whitelist": pairs,
            "updated_at": _time.time(),
            "source": "manual_save",
            "last_scan_result": "seeded",
            "open_pairs": [],
            "added_pairs": [],
            "removed_pairs": [],
            "closed_pair": "",
            "blocked_reason": "",
        })
        print(f"[hedge] 组白名单快照已按手选 pair 重建 group={group} pairs={pairs}")
    except Exception as e:
        print(f"[hedge] 组白名单快照重建失败 group={group}（非致命）: {e}")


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
        normalize_hedge_tp_config(grid)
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
    grid.pop("pinned_pairs", None)
    grid.pop("pinned_pairs_short", None)
    for key in (
        "hedge_side", "hedge_group", "hedge_peer_id", "hedge_joint_switch",
        "hedge_tp_switch", "hedge_pair_tp_switch", "hedge_portfolio_tp_switch",
        "hedge_pair_tp_enabled", "hedge_pair_tp_mode", "hedge_pair_tp_ratio",
        "hedge_pair_tp_amount",
        "hedge_portfolio_tp_enabled", "hedge_portfolio_tp_mode",
        "hedge_portfolio_tp_ratio", "hedge_portfolio_tp_amount",
        "hedge_naked_remove_on_timeout",
    ):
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
        for key in (
            f"hedge_pending_switch_{group}",
            f"hedge_group_lock_{group}",
            f"hedge_group_whitelist_{group}",
            f"hedge_group_scan_lock_{group}",
            f"hedge_group_exposure_{group}",
            f"hedge_swap_meta_{group}",
            f"hedge_portfolio_round_{group}",
        ):
            ConfigManager.set_bot_kv(key, None)
            cleared.append(key)
        cleared.append(
            f"hedge_pending_switch_{group}_*("
            f"{ConfigManager.delete_bot_kv_like(f'hedge_pending_switch_{group}_%')})"
        )
        cleared.append(
            f"hedge_pair_round_{group}_*("
            f"{ConfigManager.delete_bot_kv_like(f'hedge_pair_round_{group}_%')})"
        )
        cleared.append(
            f"hedge_pair_lock_{group}_*("
            f"{ConfigManager.delete_bot_kv_like(f'hedge_pair_lock_{group}_%')})"
        )
        cleared.append(
            f"hedge_pair_naked_{group}_*("
            f"{ConfigManager.delete_bot_kv_like(f'hedge_pair_naked_{group}_%')})"
        )
        cleared.append(
            f"hedge_pair_bounds_{group}_*("
            f"{ConfigManager.delete_bot_kv_like(f'hedge_pair_bounds_{group}_%')})"
        )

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
