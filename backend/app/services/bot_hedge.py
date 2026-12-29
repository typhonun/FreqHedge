# backend/app/services/bot_hedge.py
"""动态白名单与对冲辅助（自 api/bots.py 外提，纯搬移无行为变更）。"""
import math

from app.core.config_manager import ConfigManager
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService


def _whitelist_lock_key(bot_id: int, side: str) -> str:
    return f"grid_whitelist_scan_lock_{bot_id}_{side}"


def _whitelist_state_key(bot_id: int, side: str) -> str:
    return f"grid_whitelist_state_{bot_id}_{side}"


def _hedge_group_name(grid_cfg: dict, bot_id: int) -> str:
    return str((grid_cfg or {}).get("hedge_group") or f"bot_{bot_id}")


def _clear_hedge_pending(hedge_group: str, reason: str = "", pair: str | None = None) -> None:
    """显式解除对冲换币挂起锁，避免一次失败把两腿冻结到 expire_at。

    pair 非空时同时清理该交易对的 per-pair 挂起锁；pair 为空时清理组级锁。
    """
    if not hedge_group:
        return
    keys = [f"hedge_pending_switch_{hedge_group}"]
    if pair:
        keys.append(f"hedge_pending_switch_{hedge_group}_{pair}")
    try:
        import time as _time
        payload = {
            "pending": False,
            "cleared_at": _time.time(),
            "reason": reason,
        }
        for key in keys:
            ConfigManager.set_bot_kv(key, payload)
    except Exception as e:
        print(f"[API] 清除对冲换币挂起标记失败 group={hedge_group}: {e}")


def _set_hedge_group_whitelist(
    hedge_group: str,
    whitelist: list,
    source: str = "",
    *,
    open_pairs=None,
    added_pairs=None,
    removed_pairs=None,
    closed_pair: str = "",
    blocked_reason: str = "",
    last_scan_result: str = "updated",
) -> None:
    """写入对冲组白名单快照与扫描可观测信息（两腿与后端唯一事实来源）。"""
    if not hedge_group:
        return
    try:
        import time as _time
        now = _time.time()
        ConfigManager.set_bot_kv(
            f"hedge_group_whitelist_{hedge_group}",
            {
                "whitelist": [str(p) for p in (whitelist or []) if p],
                "updated_at": now,
                "source": source,
                "last_scan_at": now,
                "last_scan_result": last_scan_result or "updated",
                "open_pairs": sorted(str(p) for p in (open_pairs or []) if p),
                "added_pairs": [str(p) for p in (added_pairs or []) if p],
                "removed_pairs": [str(p) for p in (removed_pairs or []) if p],
                "closed_pair": str(closed_pair or ""),
                "blocked_reason": str(blocked_reason or ""),
            },
        )
    except Exception as e:
        print(f"[API] 写入对冲组白名单快照失败 group={hedge_group}: {e}")


def _update_hedge_scan_status(
    hedge_group: str,
    result: str,
    *,
    blocked_reason: str = "",
    closed_pair: str = "",
    open_pairs=None,
) -> None:
    """在未改变白名单的路径（挂起/失败/拦截）上只更新扫描状态字段。"""
    if not hedge_group:
        return
    try:
        import time as _time
        key = f"hedge_group_whitelist_{hedge_group}"
        snap = ConfigManager.get_bot_kv(key)
        snap = dict(snap) if isinstance(snap, dict) else {}
        snap.setdefault("whitelist", [])
        snap["last_scan_at"] = _time.time()
        snap["last_scan_result"] = str(result or "")
        snap["blocked_reason"] = str(blocked_reason or "")
        snap["closed_pair"] = str(closed_pair or "")
        snap["open_pairs"] = sorted(str(p) for p in (open_pairs or snap.get("open_pairs") or []) if p)
        ConfigManager.set_bot_kv(key, snap)
    except Exception as e:
        print(f"[API] 更新对冲扫描状态失败 group={hedge_group}: {e}")


def _get_hedge_group_whitelist(hedge_group: str) -> list:
    if not hedge_group:
        return []
    try:
        snap = ConfigManager.get_bot_kv(f"hedge_group_whitelist_{hedge_group}")
        if isinstance(snap, dict) and isinstance(snap.get("whitelist"), list):
            return [str(p) for p in snap["whitelist"] if p]
    except Exception:
        pass
    return []


def _validate_hedge_empty_whitelist(grid: dict, base: dict) -> None:
    """对冲模式空白名单启动校验：关闭定时换币时必须已有组白名单快照。"""
    grid = grid if isinstance(grid, dict) else {}
    base = base if isinstance(base, dict) else {}
    if base.get("pair"):
        return
    try:
        interval = float(grid.get("dynamic_whitelist_interval_hours") or 0)
    except (TypeError, ValueError):
        interval = 0.0
    if interval > 0:
        return
    group = str(grid.get("hedge_group") or "").strip()
    if not group:
        name = str(base.get("name") or "").strip()
        for suffix in ("-多", "-空"):
            if name.endswith(suffix):
                group = name[: -len(suffix)].strip()
                break
    snapshot = _get_hedge_group_whitelist(group) if group else []
    if not snapshot:
        raise ValueError("关闭定时换币时空白名单启动需要已有对冲组白名单快照")


def _build_hedge_group_status(bot: dict) -> dict:
    """汇总对冲组动态白名单可观测状态（供 API 端点与测试复用）。"""
    if not isinstance(bot, dict):
        return {"available": False, "error": "bot not found"}
    grid = ((bot.get("gridConfig") or {}).get("grid") or {})
    if not grid.get("hedge_mode"):
        return {"available": False, "reason": "not_hedge"}
    group = str(grid.get("hedge_group") or f"bot_{bot.get('id')}")
    snap = ConfigManager.get_bot_kv(f"hedge_group_whitelist_{group}")
    snap = snap if isinstance(snap, dict) else {}
    lock = ConfigManager.get_bot_kv(f"hedge_group_scan_lock_{group}")
    lock = lock if isinstance(lock, dict) else {}
    meta = ConfigManager.get_bot_kv(f"hedge_swap_meta_{group}")
    meta = meta if isinstance(meta, dict) else {}
    try:
        max_pairs = max(1, int(bot.get("maxOpenTrades") or 1))
    except (TypeError, ValueError):
        max_pairs = 1
    return {
        "available": True,
        "group": group,
        "side": str(grid.get("hedge_side") or ""),
        "max_pairs": max_pairs,
        "whitelist": list(snap.get("whitelist") or []),
        "open_pairs": list(snap.get("open_pairs") or []),
        "added_pairs": list(snap.get("added_pairs") or []),
        "removed_pairs": list(snap.get("removed_pairs") or []),
        "closed_pair": snap.get("closed_pair") or "",
        "blocked_reason": snap.get("blocked_reason") or "",
        "last_scan_result": snap.get("last_scan_result") or "",
        "last_scan_at": snap.get("last_scan_at") or snap.get("updated_at") or 0,
        "source": snap.get("source") or "",
        "scanning": bool(lock.get("scanning")),
        "scan_started_at": lock.get("started_at") or 0,
        "last_swap_at": meta.get("last_swap_at") or 0,
    }


def _clear_removed_pair_runtime(removed_pairs: list, leg_refs: list) -> None:
    """只清理被移出白名单交易对的 per-pair 运行态 KV，避免波及其他持仓对。

    leg_refs: [(bot_id, side), ...]
    """
    if not removed_pairs:
        return
    try:
        for pair in removed_pairs:
            for bot_id, side in leg_refs or []:
                for suffix in ("lower", "upper", "state"):
                    ConfigManager.set_bot_kv(
                        f"grid_runtime_{suffix}_{pair}_{int(bot_id)}_{side}", None
                    )
    except Exception as e:
        print(f"[API] 清理移除交易对运行态失败: {e}")


def _apply_swap_cost_gate(
    baseline: list,
    new_whitelist: list,
    added_pairs: list,
    score_map: dict,
    closed_pairs=None,
    min_gain: float = 0.0,
) -> tuple[list, list]:
    """换币成本门：只有新对评分相对被换对高出 min_gain 才允许换币。

    - 单对止盈（closed_pairs 非空）：对比新对与被平对评分；
    - 定时轮换（closed_pairs 为空）：对比新对与被替换的最弱白名单成员评分；
    - 不满足则原地重置：保留原白名单，added=[]（避免为微弱增益频繁换手）。
    """
    try:
        min_gain = float(min_gain or 0.0)
    except (TypeError, ValueError):
        min_gain = 0.0
    if min_gain <= 0 or not added_pairs:
        return new_whitelist, added_pairs

    baseline = list(baseline or [])
    new_set = set(new_whitelist or [])
    removed = [p for p in baseline if p not in new_set]
    if not removed:
        return new_whitelist, added_pairs

    def _score(pair: str) -> float:
        try:
            return float((score_map or {}).get(pair, float("-inf")))
        except (TypeError, ValueError):
            return float("-inf")

    closed_set = {str(p) for p in (closed_pairs or []) if p}
    if closed_set:
        old_score = max((_score(p) for p in closed_set), default=float("-inf"))
    else:
        old_score = min((_score(p) for p in removed), default=float("-inf"))
    min_added_score = min((_score(p) for p in added_pairs), default=float("-inf"))

    if min_added_score - old_score < min_gain:
        return baseline, []
    return new_whitelist, added_pairs


def _resolve_optimal_min_score(
    filter_config: dict,
    is_hedge: bool,
    hedge_default: float,
    normal_default: float,
) -> float:
    """解析最优筛选门槛：对冲使用独立标定字段 hedge_optimal_min_score。"""
    import math

    default = float(hedge_default if is_hedge else normal_default)
    cfg = filter_config or {}
    if is_hedge:
        raw = cfg.get("hedge_optimal_min_score")
        if raw is None:
            raw = cfg.get("scanner_optimal_min_score", default)
    else:
        raw = cfg.get("scanner_optimal_min_score", default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(0.0, min(100.0, value))


def _resolve_swap_min_score_gain(filter_config: dict, is_hedge: bool) -> float:
    """解析换币最小增益门（实盘/回测同口径）：对冲用 hedge_swap_min_score_gain，
    多因子用 scanner_swap_min_score_gain，缺省 5.0；<=0 关闭。"""
    cfg = filter_config or {}
    key = "hedge_swap_min_score_gain" if is_hedge else "scanner_swap_min_score_gain"
    raw = cfg.get(key)
    if raw is None:
        raw = 5.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 5.0
    if not math.isfinite(value):
        value = 5.0
    return value if value > 0 else 0.0


def _resolve_evict_params(filter_config: dict) -> tuple[int, float]:
    """解析未持仓成员滞回淘汰参数 (rounds, hysteresis)，缺省 (2, 5.0)。"""
    cfg = filter_config or {}
    raw_rounds = cfg.get("scanner_evict_stale_rounds")
    if raw_rounds is None:
        raw_rounds = 2
    try:
        rounds = int(raw_rounds)
    except (TypeError, ValueError):
        rounds = 2
    raw_hyst = cfg.get("scanner_evict_hysteresis")
    if raw_hyst is None:
        raw_hyst = 5.0
    try:
        hyst = float(raw_hyst)
    except (TypeError, ValueError):
        hyst = 5.0
    if not math.isfinite(hyst):
        hyst = 5.0
    return max(0, rounds), max(0.0, hyst)


def _evolve_hedge_whitelist(
    baseline: list,
    score_map: dict,
    open_pairs,
    *,
    cap: int,
    closed_pairs=None,
    mode: str = "normal",
    target_count: int | None = None,
    optimal_min_score: float | None = None,
    min_gain: float = 0.0,
    evict_hysteresis: float = 0.0,
    evict_stale_rounds: int = 0,
    stale_counts: dict | None = None,
) -> tuple[list, list]:
    """对冲多对白名单演化：与多因子同口径（持仓钉住、空位轮换、容量=交易对数）。

    mode='normal'：每轮按分数补齐/替换到容量 cap；
    mode='accumulate'：每轮只新增 1 个 score>=optimal_min_score 的最高分候选。
    min_gain / evict_hysteresis / evict_stale_rounds / stale_counts 与
    grid_scanner.evolve_whitelist 同口径。
    """
    from app.services.grid_scanner import OPTIMAL_MIN_SCORE, evolve_whitelist

    cap = max(1, int(cap or 1))
    if target_count is None:
        target_count = cap
    if optimal_min_score is None:
        optimal_min_score = OPTIMAL_MIN_SCORE
    return evolve_whitelist(
        baseline,
        score_map or {},
        set(open_pairs or []),
        cap=cap,
        mode=mode,
        target_count=target_count,
        closed_pairs=set(closed_pairs or []),
        optimal_min_score=float(optimal_min_score),
        min_gain=min_gain,
        evict_hysteresis=evict_hysteresis,
        evict_stale_rounds=evict_stale_rounds,
        stale_counts=stale_counts,
    )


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
