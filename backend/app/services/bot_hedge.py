# backend/app/services/bot_hedge.py
"""动态白名单与对冲辅助（自 api/bots.py 外提，纯搬移无行为变更）。"""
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


def _set_hedge_group_whitelist(hedge_group: str, whitelist: list, source: str = "") -> None:
    """写入对冲组白名单快照（两腿与后端唯一事实来源）。"""
    if not hedge_group:
        return
    try:
        import time as _time
        ConfigManager.set_bot_kv(
            f"hedge_group_whitelist_{hedge_group}",
            {
                "whitelist": [str(p) for p in (whitelist or []) if p],
                "updated_at": _time.time(),
                "source": source,
            },
        )
    except Exception as e:
        print(f"[API] 写入对冲组白名单快照失败 group={hedge_group}: {e}")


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


def _evolve_hedge_whitelist(
    baseline: list,
    score_map: dict,
    open_pairs,
    *,
    cap: int,
    closed_pairs=None,
) -> tuple[list, list]:
    """对冲多对白名单演化：与普通模式同口径（持仓钉住、空位轮换、容量=交易对数）。"""
    from app.services.grid_scanner import evolve_whitelist

    cap = max(1, int(cap or 1))
    return evolve_whitelist(
        baseline,
        score_map or {},
        set(open_pairs or []),
        cap=cap,
        mode="normal",
        target_count=cap,
        closed_pairs=set(closed_pairs or []),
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
