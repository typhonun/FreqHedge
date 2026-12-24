"""健康监控：10s 巡检 / 空仓也监控 / 并发巡检 / 重启失败指数退避 测试。"""
import threading
import time
from types import SimpleNamespace

import pytest

from app.services import health_monitor


@pytest.fixture(autouse=True)
def _clean_health_state():
    health_monitor._health_state.clear()
    yield
    health_monitor._health_state.clear()


def _patch_probe(monkeypatch, result="down"):
    monkeypatch.setattr(health_monitor, "get_bot_url", lambda bot_id, side: f"http://bot-{bot_id}/{side}")
    monkeypatch.setattr(
        health_monitor.FreqtradeClient, "probe",
        staticmethod(lambda url: result if not callable(result) else result(url)),
    )


def test_detection_window_is_20_to_30_seconds():
    assert health_monitor.CHECK_INTERVAL == 10
    assert health_monitor.FAIL_THRESHOLD == 3
    assert health_monitor.CHECK_INTERVAL * (health_monitor.FAIL_THRESHOLD - 1) <= 30


def test_flat_bot_is_also_monitored_and_restarted(monkeypatch):
    _patch_probe(monkeypatch, "down")
    # 即使没有持仓，也不能跳过巡检/重启
    monkeypatch.setattr(health_monitor, "_has_open_trades", lambda db_path: False)
    restart_calls = []
    monkeypatch.setattr(
        health_monitor, "_restart_bot_side",
        lambda bot_id, side, url, rebuild_config=False: restart_calls.append((bot_id, side)) or True,
    )

    health_monitor._check_one(1, "long")
    health_monitor._check_one(1, "long")
    assert restart_calls == []
    health_monitor._check_one(1, "long")
    assert restart_calls == [(1, "long")]
    state = health_monitor._state(1, "long")
    assert state["fail"] == 0
    assert state["restart_count"] == 1
    assert state["restart_failures"] == 0


def test_restart_failure_exponential_backoff_and_recovery(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(health_monitor, "time", SimpleNamespace(time=lambda: clock["now"]))
    _patch_probe(monkeypatch, "down")
    restart_result = {"ok": False, "calls": 0}

    def fake_restart(bot_id, side, url, rebuild_config=False):
        restart_result["calls"] += 1
        return restart_result["ok"]

    monkeypatch.setattr(health_monitor, "_restart_bot_side", fake_restart)

    for _ in range(3):
        health_monitor._check_one(2, "long")
    assert restart_result["calls"] == 1
    state = health_monitor._state(2, "long")
    assert state["restart_failures"] == 1
    assert state["next_restart_ts"] == pytest.approx(1000.0 + 30.0)

    # 退避期内即使继续失败也不重复重启
    for _ in range(3):
        health_monitor._check_one(2, "long")
    assert restart_result["calls"] == 1

    # 退避到期后再次尝试；仍失败则退避翻倍
    clock["now"] = 1030.0
    health_monitor._check_one(2, "long")
    assert restart_result["calls"] == 2
    assert state["restart_failures"] == 2
    assert state["next_restart_ts"] == pytest.approx(1030.0 + 60.0)

    # 到期后连续 3 次失败触发重启成功，退避状态清零
    clock["now"] = 1090.0
    restart_result["ok"] = True
    for _ in range(3):
        health_monitor._check_one(2, "long")
    assert restart_result["calls"] == 3
    assert state["restart_failures"] == 0
    assert state["next_restart_ts"] == 0
    assert state["last_alive"] is True


def test_run_check_cycle_checks_all_sides_concurrently(monkeypatch):
    monkeypatch.setattr(
        health_monitor, "list_running_bots",
        lambda: [{"id": 1, "enableLong": True, "enableShort": True}, {"id": 2, "enableLong": True, "enableShort": False}],
    )
    monkeypatch.setattr(
        health_monitor, "get_enabled_sides",
        lambda bot: ["long", "short"] if bot["id"] == 1 else ["long"],
    )

    lock = threading.Lock()
    checked = []
    active = {"now": 0, "max": 0}

    def fake_check(bot_id, side):
        with lock:
            checked.append((bot_id, side))
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.1)
        with lock:
            active["now"] -= 1

    monkeypatch.setattr(health_monitor, "_check_one", fake_check)
    health_monitor._run_check_cycle(max_workers=3)

    assert set(checked) == {(1, "long"), (1, "short"), (2, "long")}
    assert active["max"] >= 2
