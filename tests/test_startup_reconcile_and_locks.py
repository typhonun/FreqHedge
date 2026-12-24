"""启动对账 / 启动失败回滚 / 每 bot 启停锁 测试。"""
import threading
from pathlib import Path
from types import SimpleNamespace

from app.services import bot_manager, health_monitor, process_service
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService
from app.services.process_service import ProcessService
from app.services.risk_service import RiskService


def _fake_config(tmp_path: Path):
    paths = {
        "long": tmp_path / "config_long.json",
        "short": tmp_path / "config_short.json",
    }
    paths["long"].write_text("{}", encoding="utf-8")
    paths["short"].write_text("{}", encoding="utf-8")
    return paths


def _patch_start_env(monkeypatch, tmp_path, paths):
    monkeypatch.setattr(process_service.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ConfigService, "config_path", staticmethod(lambda bot_id, side: paths[side]))
    monkeypatch.setattr(ConfigService, "sync_rpc_auth_config", staticmethod(lambda bot_id, side: True))
    monkeypatch.setattr(ConfigService, "log_path", staticmethod(lambda bot_id, side=None: tmp_path / f"{side}.log"))
    monkeypatch.setattr(
        ProcessService, "_get_port",
        classmethod(lambda cls, bot_id, side: 8100 if side == "long" else 8101),
    )
    monkeypatch.setattr(ProcessService, "get_port_pids", staticmethod(lambda port: []))
    monkeypatch.setattr(ProcessService, "_resolve_strategy", staticmethod(lambda cfg, side: "Strat"))
    monkeypatch.setattr(ProcessService, "_freqtrade_command", staticmethod(lambda: ["freqtrade"]))


def test_start_bot_wait_failure_kills_started_sides(monkeypatch, tmp_path):
    paths = _fake_config(tmp_path)
    _patch_start_env(monkeypatch, tmp_path, paths)
    pids = iter([1001, 1002])
    monkeypatch.setattr(
        process_service.subprocess, "Popen",
        lambda *args, **kwargs: SimpleNamespace(pid=next(pids)),
    )
    terminated = []
    monkeypatch.setattr(
        ProcessService, "terminate_pid",
        staticmethod(lambda pid, name: terminated.append((pid, name)) or True),
    )
    # long 可探活，short 等待失败 -> 必须返回失败并杀掉两侧
    monkeypatch.setattr(
        ProcessService, "wait_until_alive",
        classmethod(lambda cls, url, timeout=30: ":8100" in url),
    )
    monkeypatch.setattr(health_monitor.FreqtradeClient, "probe", staticmethod(lambda url: "down"))

    result = ProcessService.start_bot({"id": 5, "enableLong": True, "enableShort": True})
    assert result["success"] is False
    assert result.get("failed") == "short"
    assert sorted(pid for pid, _ in terminated) == [1001, 1002]


def test_start_bot_missing_second_config_kills_first_side(monkeypatch, tmp_path):
    paths = _fake_config(tmp_path)
    paths["short"].unlink()
    _patch_start_env(monkeypatch, tmp_path, paths)
    monkeypatch.setattr(
        process_service.subprocess, "Popen",
        lambda *args, **kwargs: SimpleNamespace(pid=2001),
    )
    terminated = []
    monkeypatch.setattr(
        ProcessService, "terminate_pid",
        staticmethod(lambda pid, name: terminated.append(pid) or True),
    )
    monkeypatch.setattr(
        ProcessService, "wait_until_alive",
        classmethod(lambda cls, url, timeout=30: True),
    )

    result = ProcessService.start_bot({"id": 6, "enableLong": True, "enableShort": True})
    assert result["success"] is False
    assert "config short missing" in result["error"]
    assert terminated == [2001]


def test_start_side_wait_failure_kills_process(monkeypatch, tmp_path):
    paths = _fake_config(tmp_path)
    _patch_start_env(monkeypatch, tmp_path, paths)
    monkeypatch.setattr(
        process_service.subprocess, "Popen",
        lambda *args, **kwargs: SimpleNamespace(pid=3001),
    )
    terminated = []
    monkeypatch.setattr(
        ProcessService, "terminate_pid",
        staticmethod(lambda pid, name: terminated.append(pid) or True),
    )
    monkeypatch.setattr(
        ProcessService, "wait_until_alive",
        classmethod(lambda cls, url, timeout=30: False),
    )
    monkeypatch.setattr(health_monitor.FreqtradeClient, "probe", staticmethod(lambda url: "down"))

    result = ProcessService._start_side({"id": 7}, "long")
    assert result["success"] is False
    assert terminated == [3001]


def test_bot_lock_is_reentrant_and_mutually_exclusive():
    lock = BotManager.lock(42)
    assert BotManager.lock(42) is lock
    with BotManager.lock(42):
        with BotManager.lock(42):
            pass

    entered = threading.Event()
    lock.acquire()
    try:
        worker = threading.Thread(
            target=lambda: (lock.acquire(), entered.set(), lock.release()),
            daemon=True,
        )
        worker.start()
        assert not entered.wait(0.2)
    finally:
        lock.release()
    assert entered.wait(2)
    worker.join(timeout=2)


def test_do_start_sync_cancels_when_stopped_during_async_start(monkeypatch):
    monkeypatch.setattr(BotManager, "get", staticmethod(lambda bot_id: {"id": bot_id, "status": "stopped"}))
    calls = []
    monkeypatch.setattr(
        ProcessService, "start_bot",
        staticmethod(lambda bot: calls.append(bot) or {"success": True}),
    )
    monkeypatch.setattr(BotManager, "_set_status", staticmethod(lambda bot_id, status: None))

    result = BotManager._do_start_sync(9, {"id": 9}, check_cancelled=True)
    assert result["success"] is False
    assert calls == []


def test_do_start_sync_updates_status_on_failure_and_success(monkeypatch):
    monkeypatch.setattr(BotManager, "get", staticmethod(lambda bot_id: {"id": bot_id, "status": "stopped"}))
    statuses = []
    monkeypatch.setattr(
        BotManager, "_set_status",
        staticmethod(lambda bot_id, status: statuses.append((bot_id, status))),
    )
    monkeypatch.setattr(RiskService, "init_round", lambda bot_id: None)

    monkeypatch.setattr(
        ProcessService, "start_bot",
        staticmethod(lambda bot: {"success": False, "error": "boom"}),
    )
    result = BotManager._do_start_sync(10, {"id": 10})
    assert result["success"] is False
    assert statuses == [(10, "stopped")]

    statuses.clear()
    monkeypatch.setattr(
        ProcessService, "start_bot",
        staticmethod(lambda bot: {"success": True, "started": ["long"]}),
    )
    result = BotManager._do_start_sync(10, {"id": 10})
    assert result["success"] is True
    assert statuses == [(10, "running")]


def test_reconcile_running_bots_restarts_corrects_and_keeps_partial(monkeypatch):
    bots = {
        21: {
            "id": 21, "status": "running", "port": 8100,
            "enableLong": True, "enableShort": True,
        },
        22: {
            "id": 22, "status": "running", "port": 8102,
            "enableLong": True, "enableShort": False,
        },
        23: {
            "id": 23, "status": "running", "port": 8104,
            "enableLong": True, "enableShort": False,
        },
        24: {
            "id": 24, "status": "running", "port": 8106,
            "enableLong": True, "enableShort": False,
        },
        25: {
            "id": 25, "status": "stopped", "port": 8108,
            "enableLong": True, "enableShort": False,
        },
    }
    probes = {
        (21, "long"): "alive",
        (21, "short"): "down",
        (22, "long"): "unauthorized",
        (23, "long"): "down",
        (24, "long"): "alive",
    }
    monkeypatch.setattr(health_monitor.BotManager, "list_all", staticmethod(lambda: list(bots.values())))
    monkeypatch.setattr(health_monitor.BotManager, "get", staticmethod(lambda bot_id: bots.get(bot_id)))
    status_updates = []
    monkeypatch.setattr(
        health_monitor.BotManager, "_set_status",
        staticmethod(lambda bot_id, status: status_updates.append((bot_id, status))),
    )
    monkeypatch.setattr(
        health_monitor, "get_bot_url",
        lambda bot_id, side: f"http://bot-{bot_id}/{side}",
    )

    def fake_probe(url):
        prefix, side = url.rsplit("/", 1)
        bot_id = int(prefix.rsplit("-", 1)[-1])
        return probes.get((bot_id, side), "down")

    monkeypatch.setattr(health_monitor.FreqtradeClient, "probe", staticmethod(fake_probe))
    monkeypatch.setattr(health_monitor.ProcessService, "get_port_pids", staticmethod(lambda port: []))

    restart_calls = []
    def fake_restart(bot_id, side, url, rebuild_config=False):
        restart_calls.append((bot_id, side, rebuild_config))
        return bot_id in (21, 22)
    monkeypatch.setattr(health_monitor, "_restart_bot_side", fake_restart)

    summary = health_monitor.reconcile_running_bots_on_startup()
    assert summary["checked"] == 4
    assert summary["healthy"] == [24]
    assert sorted(summary["restarted"]) == [21, 22]
    assert summary["stopped"] == [23]
    assert status_updates == [(23, "stopped")]
    assert restart_calls == [
        (21, "short", False),
        (22, "long", True),
        (23, "long", False),
    ]
