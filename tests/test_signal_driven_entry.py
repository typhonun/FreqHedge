"""信号驱动换币实盘/回测统一测试（配置三方一致 + 纯函数准入口径）。"""
import ast
import sys
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "strategies"))


def _grid_defaults_backend():
    from app.core.defaults import GRID_DEFAULTS
    return GRID_DEFAULTS


def _grid_defaults_frontend():
    import re
    text = (ROOT / "frontend" / "src" / "config" / "gridDefaults.js").read_text(encoding="utf-8")
    keys = [
        "signal_driven_entry_enable", "signal_candidate_pool_mult",
        "signal_min_score", "signal_score_ttl_hours", "signal_fresh_bars",
        "signal_max_drift_steps", "signal_pair_cooldown_hours",
        "signal_close_pick_fresh_first",
    ]
    return {k: (k in text) for k in keys}


def test_signal_defaults_three_way_parity():
    backend = _grid_defaults_backend()
    expected = {
        "signal_driven_entry_enable": False,
        "signal_candidate_pool_mult": 3,
        "signal_min_score": 60.0,
        "signal_score_ttl_hours": 6.0,
        "signal_fresh_bars": 2,
        "signal_max_drift_steps": 0.5,
        "signal_pair_cooldown_hours": 2.0,
        "signal_close_pick_fresh_first": True,
        "close_swap_enabled": True,
    }
    for k, v in expected.items():
        assert backend[k] == v, f"backend default mismatch {k}: {backend[k]!r} != {v!r}"
    frontend = _grid_defaults_frontend()
    assert all(frontend.values()), f"frontend gridDefaults missing keys: {frontend}"


def _load_pure_fns():
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    names = {
        "pure_signal_driven_cfg", "pure_signal_admission", "pure_signal_freshness",
        "pure_entry_position_ok",
    }
    fns = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in names:
            fns.append(n)
    ns = {"np": np}
    exec(compile(ast.Module(body=fns, type_ignores=[]), "GridBotBase.py", "exec"), ns)
    return ns


def test_pure_signal_cfg_defaults_and_clamps():
    ns = _load_pure_fns()
    cfg = ns["pure_signal_driven_cfg"]({})
    assert cfg["enable"] is False  # 默认关闭 = 旧行为
    assert cfg["pool_mult"] == 3 and cfg["min_score"] == 60.0
    assert cfg["score_ttl_hours"] == 6.0 and cfg["fresh_bars"] == 2
    assert cfg["score_grace_hours"] == 18.0 and cfg["stale_score_penalty"] == 10.0
    assert cfg["max_drift_steps"] == 0.5 and cfg["pair_cooldown_hours"] == 2.0
    assert cfg["close_pick_fresh_first"] is True
    cfg2 = ns["pure_signal_driven_cfg"]({
        "signal_driven_entry_enable": True,
        "signal_candidate_pool_mult": 99,      # 钳制到 10
        "signal_min_score": -5,                # 钳制到 0
        "signal_fresh_bars": "bad",            # 非法回退默认
    })
    assert cfg2["enable"] is True
    assert cfg2["pool_mult"] == 10 and cfg2["min_score"] == 0.0
    assert cfg2["fresh_bars"] == 2


def test_pure_signal_admission():
    ns = _load_pure_fns()
    cfg = ns["pure_signal_driven_cfg"]({"signal_min_score": 60, "signal_score_ttl_hours": 6})
    adm = ns["pure_signal_admission"]
    assert adm(None, 1.0, cfg) == (False, "no_score")   # 无评分/被硬过滤淘汰 → 拒绝并补扫
    assert adm(80.0, 1.0, cfg) == (True, "ok")
    assert adm(50.0, 1.0, cfg) == (False, "score_low")
    # 6~24h 宽限期：旧快照降权，门槛提高到 min_score + 10 = 70
    assert adm(80.0, 7.0, cfg) == (True, "ok_stale")
    assert adm(60.0, 7.0, cfg) == (False, "score_low_stale")
    # 超过 TTL+宽限期（24h）硬拒
    assert adm(80.0, 25.0, cfg) == (False, "score_stale")
    assert adm(80.0, float("inf"), cfg) == (False, "score_stale")


def test_pure_entry_position_ok():
    ns = _load_pure_fns()
    f = ns["pure_entry_position_ok"]
    # 做多：默认只拦极端高位（>0.85），上半区允许
    assert f(False, 100.0, 200.0, 120.0) == (True, 0.2)
    assert f(False, 100.0, 200.0, 150.0) == (True, 0.5)
    assert f(False, 100.0, 200.0, 180.0) == (True, 0.8)
    assert f(False, 100.0, 200.0, 195.0)[0] is False
    # 做空：默认只拦极端低位（<0.15），下半区允许
    assert f(True, 100.0, 200.0, 180.0) == (True, 0.8)
    assert f(True, 100.0, 200.0, 120.0) == (True, 0.2)
    assert f(True, 100.0, 200.0, 105.0)[0] is False
    # 可配置阈值（参数扫描）
    assert f(False, 100.0, 200.0, 170.0, 0.65, 0.35)[0] is False
    assert f(False, 100.0, 200.0, 160.0, 0.65, 0.35)[0] is True
    # 区间无效时放行
    assert f(False, 100.0, 100.0, 120.0) == (True, 0.5)


def test_pure_signal_freshness():
    ns = _load_pure_fns()
    fresh = ns["pure_signal_freshness"]
    # ts=1000, tf=300s, fresh_bars=2 → 1000..1600 内有效
    assert fresh(None, 100, 100, 2000, 300, 2, 1.0, 0.5) == (True, "no_record")
    assert fresh(1000, 100, 100, 1300, 300, 2, 1.0, 0.5) == (True, "ok")
    assert fresh(1000, 100, 100, 1700, 300, 2, 1.0, 0.5) == (False, "signal_expired")
    assert fresh(1000, 100, 100.8, 1300, 300, 2, 1.0, 0.5) == (False, "price_drift")
    assert fresh(1000, 100, 100.4, 1300, 300, 2, 1.0, 0.5) == (True, "ok")


def _load_method(name):
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GridBotBase")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    return fn


class _FakeSelf:
    def __init__(self, cfg, backtesting=False, scores=None, records=None, score_age=1.0):
        self._cfg = cfg
        self._backtesting = backtesting
        self._historical_universe_scores = scores
        self._signal_records = records or {}
        self._signal_cooldown_until = {}
        self._signal_scan_last_ts = 0.0
        self._score_age = score_age
        self.rescans = []

    def _grid_cfg(self):
        return self._cfg

    def _is_backtesting(self):
        return self._backtesting

    def _signal_driven_enabled(self):
        return bool(self._cfg.get("signal_driven_entry_enable"))

    def _signal_driven_cfg_method(self):
        # 桩：由真实纯函数实现，测试中通过 ns 注入
        raise NotImplementedError

    _signal_driven_cfg = _signal_driven_cfg_method

    def _elastic_candidate_score(self, pair):
        s = self._historical_universe_scores or {}
        try:
            return float(s[pair])
        except Exception:
            return None

    def _signal_score_age_hours(self, current_time):
        return self._score_age

    def _maybe_trigger_signal_rescan(self, pair, current_time, reason=""):
        self.rescans.append((pair, reason))

    def _timeframe_seconds(self):
        return 300


def _load_funcs():
    import time as _time
    import pandas as _pd
    ns = _load_pure_fns()
    ns["pd"] = _pd
    ns["time"] = _time
    # 注入 _check_signal_admission / _fresh_signal_exists 方法体到伪造 self
    for name in ("_check_signal_admission", "_fresh_signal_exists"):
        fn = _load_method(name)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "GridBotBase.py", "exec"), ns)

    def _cfg(self):
        return ns["pure_signal_driven_cfg"](self._cfg)

    _FakeSelf._signal_driven_cfg = _cfg
    return ns


def test_check_signal_admission_disabled_passthrough():
    ns = _load_funcs()
    obj = _FakeSelf(cfg={})
    assert ns["_check_signal_admission"](obj, "A/USDT:USDT", 100, "2026-01-01T00:00:00Z") == (True, "disabled")


def test_check_signal_admission_score_gate():
    ns = _load_funcs()
    cfg = {"signal_driven_entry_enable": True, "signal_min_score": 60,
           "signal_score_ttl_hours": 6, "signal_fresh_bars": 2}
    obj = _FakeSelf(cfg=cfg, scores={"A/USDT:USDT": 40.0})
    ok, reason = ns["_check_signal_admission"](obj, "A/USDT:USDT", 100, "2026-01-01T00:00:00Z")
    assert (ok, reason) == (False, "score_low")
    obj2 = _FakeSelf(cfg=cfg, scores={"A/USDT:USDT": 80.0})
    ok2, reason2 = ns["_check_signal_admission"](obj2, "A/USDT:USDT", 100, "2026-01-01T00:00:00Z")
    assert (ok2, reason2) == (True, "ok")


def test_fresh_signal_exists():
    ns = _load_funcs()
    import pandas as pd
    cfg = {"signal_driven_entry_enable": True, "signal_fresh_bars": 2}
    now = pd.Timestamp("2026-01-01T01:00:00Z")
    obj = _FakeSelf(cfg=cfg, records={
        "A/USDT:USDT": {"ts": (now - pd.Timedelta(minutes=5)).timestamp(), "price": 1.0},
    })
    assert ns["_fresh_signal_exists"](obj, now) is True
    assert ns["_fresh_signal_exists"](obj, now, pair="A/USDT:USDT") is True
    assert ns["_fresh_signal_exists"](obj, now, pair="B/USDT:USDT") is False
    obj2 = _FakeSelf(cfg=cfg, records={
        "A/USDT:USDT": {"ts": (now - pd.Timedelta(hours=2)).timestamp(), "price": 1.0},
    })
    assert ns["_fresh_signal_exists"](obj2, now) is False
    assert ns["_fresh_signal_exists"](_FakeSelf(cfg=cfg), now) is False


def _load_cls_fns(names):
    import logging
    import time as _time
    import pandas as pd
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GridBotBase")
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {
        "np": np, "pd": pd, "time": _time,
        "logger": logging.getLogger("test"), "GRID_TAG": "[Grid]",
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), "GridBotBase.py", "exec"), ns)
    return ns


class _ModeSelf:
    def __init__(self, grid, backtesting=False):
        self._grid = grid
        self._bt = backtesting

    def _grid_cfg(self):
        return self._grid

    def _is_backtesting(self):
        return self._bt


def test_is_multifactor_grid_only_non_hedge_dynamic_whitelist():
    ns = _load_cls_fns({"_is_multifactor_grid", "_close_swap_enabled"})
    f = ns["_is_multifactor_grid"]
    assert f(_ModeSelf({"dynamic_whitelist": True})) is True
    assert f(_ModeSelf({"dynamic_whitelist": True, "hedge_mode": True})) is False
    assert f(_ModeSelf({"scanner_enabled": True})) is False          # 实盘固定对不算
    assert f(_ModeSelf({"scanner_enabled": True}, backtesting=True)) is True
    assert f(_ModeSelf({})) is False
    # 平仓换币默认开启，显式关闭才 False
    assert ns["_close_swap_enabled"](_ModeSelf({})) is True
    assert ns["_close_swap_enabled"](_ModeSelf({"close_swap_enabled": False})) is False


class _FlatSelf:
    def __init__(self, multifactor=True, close_swap=True):
        self._mf = multifactor
        self._close_swap = close_swap
        self.removed = []
        self.scanned = []

    def _is_multifactor_grid(self):
        return self._mf

    def _remove_pair_from_whitelist(self, pair):
        self.removed.append(pair)
        return True

    def _close_swap_enabled(self):
        return self._close_swap

    def _trigger_dynamic_whitelist_scan(self, trade, current_time=None):
        self.scanned.append(getattr(trade, "pair", ""))

    def _signal_driven_enabled(self):
        return False


def test_on_flat_multifactor_always_removes_member():
    ns = _load_cls_fns({"_on_flat_maybe_scan"})
    fn = ns["_on_flat_maybe_scan"]
    trade = types.SimpleNamespace(pair="A/USDT:USDT")

    # 平仓换币开：移出 + 立即扫描
    obj = _FlatSelf(close_swap=True)
    fn(obj, trade)
    assert obj.removed == ["A/USDT:USDT"]
    assert obj.scanned == ["A/USDT:USDT"]

    # 平仓换币关：只移出，不扫描（等信号/定向补扫自然补位）
    obj2 = _FlatSelf(close_swap=False)
    fn(obj2, trade)
    assert obj2.removed == ["A/USDT:USDT"]
    assert obj2.scanned == []

    # 非多因子模式：不移出，沿用旧触发扫描
    obj3 = _FlatSelf(multifactor=False, close_swap=False)
    fn(obj3, trade)
    assert obj3.removed == []
    assert obj3.scanned == ["A/USDT:USDT"]


def _load_entry_trend_fn():
    import logging
    import pandas as pd
    from pandas import DataFrame
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GridBotBase")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "populate_entry_trend")
    ns = {
        "np": np, "pd": pd, "DataFrame": DataFrame,
        "logger": logging.getLogger("test"), "GRID_TAG": "[Grid]",
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "GridBotBase.py", "exec"), ns)
    return ns["populate_entry_trend"]


class _EntrySelf:
    def __init__(self, multifactor, start_mode):
        self._grid = {
            "start_mode": start_mode,
            "grid_count": 10,
            "spacing_algo": "arithmetic",
            "scanner_enabled": multifactor,
            "dynamic_whitelist": multifactor,
        }
        self._mf = multifactor
        self._is_short = False

    def _grid_cfg(self):
        return self._grid

    def _is_backtesting(self):
        return True

    def _historical_grid_bounds(self, dataframe, pair=None):
        import pandas as pd
        return (
            pd.Series(100.0, index=dataframe.index, dtype=float),
            pd.Series(200.0, index=dataframe.index, dtype=float),
        )

    def _cfg_float(self, g, key, default=0.0):
        return float(g.get(key, default) or default)

    def _is_adaptive_range_enabled(self):
        return False

    def _is_multifactor_grid(self):
        return self._mf

    def _hedge_shared_bounds_enabled(self):
        return False

    def _hedge_immediate_reentry_enabled(self):
        return False

    def _cfg_int(self, g, key, default=0):
        return int(g.get(key, default) or default)

    def _record_last_row_signal(self, dataframe, pair, tag):
        pass


def test_multifactor_forces_immediate_entry_signal():
    import pandas as pd
    fn = _load_entry_trend_fn()
    df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=5, freq="5min", tz="UTC"),
        "open": [150.0, 150.0, 151.0, 152.0, 149.0],
        "high": [151.0, 152.0, 153.0, 153.0, 150.0],
        "low": [149.0, 150.0, 151.0, 148.0, 147.0],
        "close": [150.0, 151.0, 152.0, 149.0, 148.0],
        "volume": [1.0] * 5,
    })
    # 非多因子 + 网格触发：只有下穿网格线的一根 K 发信号（idx 5→4）
    out_grid = fn(_EntrySelf(False, "grid"), df.copy(), {"pair": "A/USDT:USDT"})
    assert int(out_grid["enter_long"].sum()) == 1
    # 多因子即使配置 start_mode=grid 也强制按立即启动：区间内每根 K 均发信号
    out_mf = fn(_EntrySelf(True, "grid"), df.copy(), {"pair": "A/USDT:USDT"})
    assert int(out_mf["enter_long"].sum()) == 5
    assert set(out_mf.loc[out_mf["enter_long"] == 1, "enter_tag"]) == {"grid_immediate"}


def test_empty_whitelist_scan_reason():
    tree = ast.parse((ROOT / "backend" / "app" / "api" / "bots.py").read_text(encoding="utf-8"))
    fn_node = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_empty_whitelist_scan_reason"
    )
    ns = {}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "bots.py", "exec"), ns)
    fn = ns["_empty_whitelist_scan_reason"]
    assert fn({"A": 80.0}, 0, False, 55.0)[0] == "target_count_zero"
    assert fn({}, 3, False, 55.0)[0] == "no_candidate"
    code, msg = fn({"A": 40.0}, 3, True, 55.0)
    assert code == "optimal_score_too_high" and "40.0" in msg and "55" in msg
    assert fn({"A": 70.0}, 3, True, 55.0)[0] == "no_candidate"


def _load_periodic_scan_fn():
    import logging
    import time as _time
    tree = ast.parse((ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DcaTpBotBase")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_maybe_periodic_whitelist_scan")
    pure_refresh = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "pure_effective_refresh_interval"
    )
    ns = {
        "_time": _time,
        "logger": logging.getLogger("test"),
        "PAIR_SWITCH_TAG": "[PS]",
        "pure_hedge_should_timed_scan": lambda grp, is_short: True,
        "FULL_SLOT_REFRESH_MULT": 3.0,
    }
    exec(
        compile(
            ast.Module(body=[pure_refresh, fn], type_ignores=[]),
            "DcaTpBotBase.py",
            "exec",
        ),
        ns,
    )
    return ns["_maybe_periodic_whitelist_scan"]


class _PeriodicSelf:
    _WHITELIST_RETRY_MIN_SECONDS = 300.0

    def __init__(self, whitelist, now, last_ok=0.0, attempt=0.0, failed=False):
        import time as _time
        self._now = now
        self._wl = list(whitelist)
        self._last_whitelist_scan_ts = last_ok
        self._last_whitelist_scan_attempt_ts = attempt
        self._whitelist_scan_failed = failed
        self.fired = []
        self._bot_id = 1
        self._is_short = False
        self._t = _time

    def _dynamic_whitelist_enabled(self):
        return True

    def _hedge_group(self):
        return ""

    def _dynamic_whitelist_interval_hours(self):
        return 12.0

    def _get_effective_whitelist(self):
        return list(self._wl)

    def _whitelist_last_scan_ts(self):
        return self._last_whitelist_scan_ts

    def _is_whitelist_scanning(self):
        return False

    def _is_full_slots(self, current_time=None):
        return False

    def _fire_dynamic_whitelist_scan(self, closed_pair):
        self.fired.append(closed_pair)


def test_periodic_scan_empty_whitelist_ignores_last_success():
    import time
    fn = _load_periodic_scan_fn()
    now = time.time()
    # 空白名单：即使“上次成功时间”很近（如平仓移出前刚扫过），也立即补扫
    obj = _PeriodicSelf([], now, last_ok=now - 60, attempt=now - 600)
    fn(obj)
    assert obj.fired == [""]
    # 刚尝试过（<5 分钟）则节流，不重复打后端
    obj2 = _PeriodicSelf([], now, last_ok=now - 60, attempt=now - 60)
    fn(obj2)
    assert obj2.fired == []
    # 非空白名单且上次成功在 12h 内：不触发
    obj3 = _PeriodicSelf(["A"], now, last_ok=now - 3600, attempt=0)
    fn(obj3)
    assert obj3.fired == []
    # 上次失败：按短间隔（5 分钟）重试，不等待 12h
    obj4 = _PeriodicSelf(["A"], now, last_ok=now - 7200, attempt=now - 600, failed=True)
    fn(obj4)
    assert obj4.fired == [""]


class _RescanSelf:
    _EMPTY_WL_SIGNAL_RESCAN_SECONDS = 120.0

    def __init__(self, whitelist, cooldown_until=0.0, last_scan=0.0):
        self._wl = list(whitelist)
        self._signal_cooldown_until = {"A/USDT:USDT": cooldown_until}
        self._signal_scan_last_ts = last_scan
        self.fired = []
        self.enqueued = []
        self._cfg = {"signal_driven_entry_enable": True, "signal_pair_cooldown_hours": 2}

    def _get_effective_whitelist(self):
        return list(self._wl)

    def _timeframe_seconds(self):
        return 300

    def _log_signal_rescan_bucket(self, pair, current_time, reason, empty_wl, cooldown_h):
        pass

    def _is_backtesting(self):
        return False

    def _historical_scanner_enabled(self):
        return False

    def _is_whitelist_scanning(self):
        return False

    def _enqueue_pending_scan(self, pair):
        self.enqueued.append(pair)

    def _fire_dynamic_whitelist_scan(self, closed_pair):
        self.fired.append(closed_pair)


def test_check_signal_admission_grace_allows_with_penalty_and_rescan():
    ns = _load_funcs()
    import pandas as pd
    cfg = {
        "signal_driven_entry_enable": True, "signal_min_score": 60,
        "signal_score_ttl_hours": 6, "signal_fresh_bars": 2,
        "signal_max_drift_steps": 0.5,
    }
    now = pd.Timestamp("2026-01-01T01:00:00Z")
    # 7h 过期但在宽限期内：80 >= 60+10 → 放行并触发补扫
    obj = _FakeSelf(cfg=cfg, scores={"A/USDT:USDT": 80.0}, score_age=7.0)
    ok, reason = ns["_check_signal_admission"](obj, "A/USDT:USDT", 100, now, step=1.0)
    assert (ok, reason) == (True, "ok")
    assert ("A/USDT:USDT", "score_grace") in obj.rescans
    # 宽限期内但分数不够惩罚后门槛（60 < 70）→ 拒绝并补扫
    obj2 = _FakeSelf(cfg=cfg, scores={"A/USDT:USDT": 60.0}, score_age=7.0)
    ok2, reason2 = ns["_check_signal_admission"](obj2, "A/USDT:USDT", 100, now, step=1.0)
    assert (ok2, reason2) == (False, "score_low_stale")
    assert ("A/USDT:USDT", "score_low_stale") in obj2.rescans
    # 超过宽限期（>24h）硬拒
    obj3 = _FakeSelf(cfg=cfg, scores={"A/USDT:USDT": 80.0}, score_age=30.0)
    ok3, reason3 = ns["_check_signal_admission"](obj3, "A/USDT:USDT", 100, now, step=1.0)
    assert (ok3, reason3) == (False, "score_stale")


def test_check_signal_admission_skips_freshness_in_backtest():
    ns = _load_funcs()
    import pandas as pd
    cfg = {
        "signal_driven_entry_enable": True, "signal_min_score": 60,
        "signal_score_ttl_hours": 6, "signal_fresh_bars": 2,
        "signal_max_drift_steps": 0.5,
    }
    now = pd.Timestamp("2026-01-01T01:00:00Z")
    # 记录为 5 小时前、价格 1.0；当前价 100 → 实盘会 signal_expired/price_drift
    rec = {"A/USDT:USDT": {"ts": (now - pd.Timedelta(hours=5)).timestamp(), "price": 1.0}}
    scores = {"A/USDT:USDT": 80.0}

    obj_bt = _FakeSelf(cfg=cfg, backtesting=True, scores=scores, records=dict(rec))
    assert ns["_check_signal_admission"](obj_bt, "A/USDT:USDT", 100, now, step=1.0) == (True, "ok")

    obj_live = _FakeSelf(cfg=cfg, backtesting=False, scores=scores, records=dict(rec))
    ok, reason = ns["_check_signal_admission"](obj_live, "A/USDT:USDT", 100, now, step=1.0)
    assert ok is False and reason == "signal_expired"


def test_record_helpers_noop_in_backtest():
    ns = _load_cls_fns({"_record_last_row_signal", "_record_entry_signal"})
    record_last = ns["_record_last_row_signal"]
    record_entry = ns["_record_entry_signal"]

    class _RecSelf:
        def __init__(self, backtesting):
            self._bt = backtesting
            self._signal_records = {}
            self.called = []
            self._is_short = False

        def _is_backtesting(self):
            return self._bt

        def _signal_driven_enabled(self):
            return True

        def _record_entry_signal(self, pair, current_time, rate, tag=""):
            self.called.append((pair, rate, tag))

    import pandas as pd
    df = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=2, freq="5min", tz="UTC"),
        "close": [1.0, 2.0],
        "enter_long": [0, 1],
        "enter_short": [0, 0],
    })

    # 回测：_record_last_row_signal 直接返回，不写入/不调用记录
    bt = _RecSelf(True)
    record_last(bt, df, "A/USDT:USDT", "grid_immediate")
    assert bt.called == [] and bt._signal_records == {}

    # 回测：_record_entry_signal 直接返回，不写记录
    record_entry(bt, "A/USDT:USDT", df["date"].iloc[-1], 2.0, "grid_immediate")
    assert bt._signal_records == {}

    # 实盘：正常记录最后一根 K 信号与入场记录
    live = _RecSelf(False)
    record_last(live, df, "A/USDT:USDT", "grid_immediate")
    assert live.called == [("A/USDT:USDT", 2.0, "grid_immediate")]
    record_entry(live, "A/USDT:USDT", df["date"].iloc[-1], 2.0, "grid_immediate")
    assert "A/USDT:USDT" in live._signal_records
    assert live._signal_records["A/USDT:USDT"]["price"] == 2.0


def test_signal_rescan_empty_whitelist_relaxes_pair_cooldown():
    ns = _load_pure_fns()
    ns["pd"] = __import__("pandas")
    ns["time"] = __import__("time")
    fn_node = _load_method("_maybe_trigger_signal_rescan")
    ns["logger"] = __import__("logging").getLogger("test")
    ns["GRID_TAG"] = "[Grid]"
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "GridBotBase.py", "exec"), ns)
    fn = ns["_maybe_trigger_signal_rescan"]
    ns["_FakeSelf_cfg"] = None
    import time
    import pandas as pd
    now = time.time()
    now_ts = pd.Timestamp(now, unit="s")
    # 空白名单：对级冷却未过期也允许补扫（仅受 120s 全局节流）
    obj = _RescanSelf([], cooldown_until=now + 3600, last_scan=now - 300)
    obj._signal_driven_cfg = lambda: ns["pure_signal_driven_cfg"](obj._cfg)
    fn(obj, "A/USDT:USDT", now_ts, reason="not_in_pool")
    assert obj.fired == [""]
    # 空白名单但同一 K 线/时间桶已触发：不重复触发
    obj2 = _RescanSelf([], cooldown_until=now + 3600, last_scan=now - 30)
    obj2._signal_rescan_empty_bucket = obj._signal_rescan_empty_bucket
    obj2._signal_driven_cfg = lambda: ns["pure_signal_driven_cfg"](obj2._cfg)
    fn(obj2, "A/USDT:USDT", now_ts, reason="not_in_pool")
    assert obj2.fired == []
    # 非空白名单：仍受对级 2h 冷却
    obj3 = _RescanSelf(["A"], cooldown_until=now + 3600, last_scan=now - 300)
    obj3._signal_driven_cfg = lambda: ns["pure_signal_driven_cfg"](obj3._cfg)
    fn(obj3, "A/USDT:USDT", now_ts, reason="not_in_pool")
    assert obj3.fired == []
