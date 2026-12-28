# backend/app/services/health_monitor.py
import threading
import time
import sqlite3
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from app.services.freqtrade_client import FreqtradeClient
from app.services.process_service import ProcessService
from app.services.bot_manager import BotManager
from app.services.bot_runtime import (
    list_running_bots, get_bot_url, get_bot_db_path, get_enabled_sides,
)

# 10s 巡检 + 连续 3 次失败：约 20~30s 发现并恢复进程/API 掉线
CHECK_INTERVAL = 10
FAIL_THRESHOLD = 3
# 巡检并发度：避免单个实例重启等待 30s 阻塞其它实例的健康检查
HEALTH_MAX_WORKERS = 8
# 重启失败后的指数退避（避免故障实例每轮巡检反复重启形成风暴）
RESTART_BACKOFF_BASE = 30
RESTART_BACKOFF_MAX = 300
# 401 自动恢复（重建配置+重启）冷却时间：避免配置/环境本身错误时每轮巡检都重启实例
AUTH_RECOVERY_COOLDOWN = 300
# 连续 timeout（进程活着但 API 响应超时，如回测抢占 CPU）达到该次数才按离线重启；
# connection refused（进程真死）仍按 FAIL_THRESHOLD 快速恢复，不受影响。
TIMEOUT_FAIL_THRESHOLD = FAIL_THRESHOLD * 4

_health_thread = None
_health_stop = threading.Event()
_health_state_lock = threading.Lock()

# key = (bot_id, side)
_health_state = {}


def _state(bot_id, side):
    with _health_state_lock:
        return _health_state.setdefault((bot_id, side), {
            "fail": 0, "restarting": False, "last_alive": None,
            "last_probe_ts": 0, "last_restart_ts": 0, "restart_count": 0,
            "restart_failures": 0, "next_restart_ts": 0,
            "auth_recovering": False, "last_auth_recovery_ts": 0,
            "auth_recover_count": 0,
        })


def _has_open_trades(db_path) -> bool:
    if not db_path:
        return False
    if not Path(db_path).exists():
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM trades WHERE is_open = 1")
        row = cur.fetchone()
        conn.close()
        return bool(row and int(row[0]) > 0)
    except Exception as e:
        print(f"[health] check open trades failed ({db_path}): {e}")
        return False


def _restart_bot_side(bot_id: int, side: str, url: str, rebuild_config: bool = False):
    with BotManager.lock(bot_id):
        try:
            if rebuild_config:
                from app.services.config_service import ConfigService

                if not ConfigService.regenerate_bot_configs(bot_id):
                    print(f"[health] bot={bot_id} {side} 重建配置失败：bot 记录不存在")
                    return False
                print(f"[health] bot={bot_id} {side} 已按当前运行期密钥重建实例配置")

            print(f"[health] bot={bot_id} {side} 重启...")
            result = ProcessService.restart_bot_side(bot_id, side)
            if isinstance(result, dict) and result.get("success") is False:
                print(f"[health] bot={bot_id} {side} 重启失败: {result.get('error')}")
                return False
            if not ProcessService.wait_until_alive(url, timeout=30):
                probe = FreqtradeClient.probe(url)
                if probe == "unauthorized":
                    print(f"[health] bot={bot_id} {side} 重启后仍 401：请检查 backend/.env 中固定密钥是否与实例配置一致")
                else:
                    print(f"[health] bot={bot_id} {side} 重启失败（探测={probe}）")
                return False
            try:
                FreqtradeClient.start_bot(url)
            except Exception as e:
                # 实例可能已处于 running，/start 返回 4xx 不影响存活判定
                print(f"[health] bot={bot_id} {side} start_bot 调用异常（若已运行可忽略）: {e}")

            # 重启后恢复已持久化的 risk round（无历史状态时才初始化新轮次）
            try:
                from app.services.risk_service import RiskService
                RiskService.restore_round(bot_id)
            except Exception as e:
                print(f"[health] restore_round 失败 bot={bot_id}: {e}")

            return True
        except Exception as e:
            print(f"[health] bot={bot_id} {side} 重启异常: {e}")
            traceback.print_exc()
            return False


def _recover_unauthorized(bot_id: int, side: str, url: str):
    """401 显式恢复路径：按当前运行期密钥重建实例配置并重启实例。"""
    state = _state(bot_id, side)
    if state.get("auth_recovering"):
        return False
    now = time.time()
    last_try = float(state.get("last_auth_recovery_ts") or 0)
    if last_try and now - last_try < AUTH_RECOVERY_COOLDOWN:
        remain = int(AUTH_RECOVERY_COOLDOWN - (now - last_try))
        print(f"[health] bot={bot_id} {side} RPC 401 凭据不一致，等待 {remain}s 后再次自动恢复")
        return False

    state["auth_recovering"] = True
    state["last_auth_recovery_ts"] = now
    try:
        print(f"[health] bot={bot_id} {side} RPC 401 凭据不一致，自动重建配置并重启恢复...")
        ok = _restart_bot_side(bot_id, side, url, rebuild_config=True)
        state["last_alive"] = bool(ok)
        state["auth_recover_count"] = int(state.get("auth_recover_count") or 0) + 1
        if ok:
            state.pop("unauthorized", None)
            state["fail"] = 0
            state["restart_failures"] = 0
            state["next_restart_ts"] = 0
            print(f"[health] bot={bot_id} {side} RPC 401 自动恢复成功")
        else:
            probe = FreqtradeClient.probe(url)
            print(
                f"[health] bot={bot_id} {side} RPC 401 自动恢复失败（探测={probe}），"
                "请检查 backend/.env 中 FREQHEDGE_RPC_PASSWORD 等密钥是否已固定且一致"
            )
        return bool(ok)
    except Exception as e:
        print(f"[health] bot={bot_id} {side} RPC 401 自动恢复异常: {e}")
        traceback.print_exc()
        return False
    finally:
        state["auth_recovering"] = False


def _check_one(bot_id: int, side: str):
    state = _state(bot_id, side)
    now = time.time()
    state["last_probe_ts"] = now

    if state["restarting"] or state.get("auth_recovering"):
        return

    try:
        url = get_bot_url(bot_id, side)
    except Exception as e:
        print(f"[health] skip bot={bot_id} side={side}: {e}")
        return

    try:
        try:
            probe = FreqtradeClient.probe(url)
        except Exception:
            probe = "down"

        if probe == "unauthorized":
            # 401：进程在跑但 RPC 凭据与实例配置对不上（如后端重启后运行期口令变化）。
            # 显式恢复：按当前运行期密钥重建配置并重启实例；带冷却避免反复重启。
            state["last_alive"] = False
            state["unauthorized"] = True
            _recover_unauthorized(bot_id, side, url)
            return

        if probe == "timeout":
            # 进程存活但响应超时（典型：回测/下载抢占 CPU 导致 API 变慢）。
            # 单独计数、高阈值后才重启，避免把“忙”误判成“死”而 taskkill 实盘进程；
            # 真正 hang 住的进程在 ~2 分钟纯超时后仍会被恢复。
            streak = int(state.get("timeout_streak") or 0) + 1
            state["timeout_streak"] = streak
            state["last_alive"] = False
            if streak < TIMEOUT_FAIL_THRESHOLD:
                return
            # 达阈值：按离线处理，重置 streak 防止重复累加
            state["timeout_streak"] = 0
            state["fail"] = FAIL_THRESHOLD - 1
        else:
            state["timeout_streak"] = 0

        alive = probe == "alive"
        state.pop("unauthorized", None)

        state["last_alive"] = alive

        if alive:
            state["fail"] = 0
            state["restart_failures"] = 0
            state["next_restart_ts"] = 0
            return

        state["fail"] += 1
        print(f"[health] bot={bot_id} {side} offline ({state['fail']}/{FAIL_THRESHOLD})")

        if state["fail"] < FAIL_THRESHOLD:
            return

        now = time.time()
        next_restart_ts = float(state.get("next_restart_ts") or 0)
        if next_restart_ts and now < next_restart_ts:
            print(
                f"[health] bot={bot_id} {side} 重启退避中，剩余 "
                f"{int(next_restart_ts - now)}s"
            )
            return

        state["restarting"] = True
        state["fail"] = 0
        try:
            ok = _restart_bot_side(bot_id, side, url)
            state["last_alive"] = bool(ok)
            state["restart_count"] += 1
            state["last_restart_ts"] = time.time()
            if ok:
                state["restart_failures"] = 0
                state["next_restart_ts"] = 0
            else:
                failures = int(state.get("restart_failures") or 0) + 1
                state["restart_failures"] = failures
                delay = min(
                    RESTART_BACKOFF_BASE * (2 ** (failures - 1)),
                    RESTART_BACKOFF_MAX,
                )
                state["next_restart_ts"] = time.time() + delay
                print(
                    f"[health] bot={bot_id} {side} 重启失败第 {failures} 次，"
                    f"{delay}s 后重试"
                )
        finally:
            state["restarting"] = False
    except Exception as e:
        print(f"[health] check_one error bot={bot_id} side={side}: {e}")
        traceback.print_exc()


def reconcile_running_bots_on_startup() -> dict:
    """启动对账：核对 status='running' 的 bot 的端口/进程/探测结果。

    - 探测 alive：保持 running；
    - 探测 unauthorized / down：重建配置（401 时）并重新拉起该方向；
    - 全部方向恢复失败：DB 状态纠正为 stopped；
    - 仅部分方向恢复失败：保持 running，由健康监控继续重试失败方向。
    """
    summary = {"checked": 0, "healthy": [], "restarted": [], "stopped": [], "partial": []}
    try:
        bots = BotManager.list_all()
    except Exception as e:
        print(f"[reconcile] 读取 bot 列表失败: {e}")
        return summary

    for listed in bots:
        if listed.get("status") != "running":
            continue
        bot_id = listed["id"]
        with BotManager.lock(bot_id):
            bot = BotManager.get(bot_id)
            if not bot or bot.get("status") != "running":
                continue
            summary["checked"] += 1
            sides = get_enabled_sides(bot)
            if not sides or not bot.get("port"):
                print(f"[reconcile] bot={bot_id} 无可用端口/方向，状态纠正为 stopped")
                BotManager._set_status(bot_id, "stopped")
                summary["stopped"].append(bot_id)
                continue

            alive_sides = []
            to_recover = []
            for side in sides:
                try:
                    url = get_bot_url(bot_id, side)
                except Exception as e:
                    print(f"[reconcile] bot={bot_id} {side} 获取地址失败: {e}")
                    to_recover.append((side, None, "down"))
                    continue
                probe = FreqtradeClient.probe(url)
                if probe == "alive":
                    alive_sides.append(side)
                    continue
                try:
                    port = int(bot["port"]) if side == "long" else int(bot["port"]) + 1
                    pids = ProcessService.get_port_pids(port)
                except Exception:
                    pids = []
                print(
                    f"[reconcile] bot={bot_id} {side} 状态异常 probe={probe} "
                    f"pids={pids}，准备恢复"
                )
                to_recover.append((side, url, probe))

            restarted_sides = []
            failed_sides = []
            for side, url, probe in to_recover:
                if not url:
                    failed_sides.append(side)
                    continue
                ok = _restart_bot_side(bot_id, side, url, rebuild_config=(probe == "unauthorized"))
                if ok:
                    restarted_sides.append(side)
                    alive_sides.append(side)
                else:
                    failed_sides.append(side)

            if not failed_sides:
                if restarted_sides:
                    summary["restarted"].append(bot_id)
                    print(f"[reconcile] bot={bot_id} 已重新拉起 side={restarted_sides}")
                else:
                    summary["healthy"].append(bot_id)
                continue

            if alive_sides:
                summary["partial"].append(bot_id)
                print(
                    f"[reconcile] bot={bot_id} 部分方向恢复失败 failed={failed_sides}，"
                    "保持 running 由健康监控重试"
                )
            else:
                BotManager._set_status(bot_id, "stopped")
                summary["stopped"].append(bot_id)
                print(f"[reconcile] bot={bot_id} 所有方向恢复失败，状态纠正为 stopped")

    print(f"[reconcile] 启动对账完成: {summary}")
    return summary


def _collect_health_targets():
    targets = []
    try:
        bots = list_running_bots()
    except Exception as e:
        print(f"[health] list running bots failed: {e}")
        return targets
    for bot in bots:
        try:
            for side in get_enabled_sides(bot):
                targets.append((bot["id"], side))
        except Exception as e:
            print(f"[health] collect targets error bot={bot.get('id')}: {e}")
    return targets


def _run_check_cycle(max_workers: int | None = None):
    """并发巡检所有运行中 bot 的所有启用方向（含空仓实例）。"""
    targets = _collect_health_targets()
    if not targets:
        return
    workers = max_workers or min(HEALTH_MAX_WORKERS, len(targets))
    with ThreadPoolExecutor(
        max_workers=max(1, workers), thread_name_prefix="freqtrade-health-check"
    ) as pool:
        futures = {
            pool.submit(_check_one, bot_id, side): (bot_id, side)
            for bot_id, side in targets
        }
        for future, (bot_id, side) in futures.items():
            try:
                future.result()
            except Exception as e:
                print(f"[health] loop error bot={bot_id} side={side}: {e}")


def _health_loop():
    print(
        f"[health] monitor started (interval={CHECK_INTERVAL}s, "
        f"fail_threshold={FAIL_THRESHOLD}, workers={HEALTH_MAX_WORKERS})"
    )
    while not _health_stop.is_set():
        try:
            _run_check_cycle()
        except Exception as e:
            print(f"[health] main loop error: {e}")
            traceback.print_exc()

        for _ in range(CHECK_INTERVAL):
            if _health_stop.is_set():
                break
            time.sleep(1)
    print("[health] monitor stopped")


def start_health_monitor():
    global _health_thread
    if _health_thread and _health_thread.is_alive():
        return
    _health_stop.clear()
    _health_thread = threading.Thread(target=_health_loop, name="freqtrade-health", daemon=True)
    _health_thread.start()


def stop_health_monitor():
    _health_stop.set()


def get_health_state():
    with _health_state_lock:
        return {
            f"{bid}:{side}": dict(s)
            for (bid, side), s in _health_state.items()
        }