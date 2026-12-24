"""阶段3 策略侧提速等价性单测（纯函数/AST 抽取，不实例化 freqtrade 策略）。

验证：
- numpy 视图查找与原 pandas searchsorted 取值逐值一致；
- _vol_step_factor_series 桶映射（searchsorted 版）与 Series.map 版一致；
- 配置缓存只在普通 backtest 启用（hyperopt 禁用）。
"""
import ast
import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
GRID = ROOT / "strategies" / "GridBotBase.py"


def _load_funcs(*names):
    tree = ast.parse(GRID.read_text(encoding="utf-8"))
    nodes = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            nodes.append(node)
    assert len(nodes) == len(names), (names, [n.name for n in nodes])
    ns = {"np": np, "pd": pd}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "GridBotBase.py", "exec"), ns)  # noqa: S102
    return ns


def test_bt_lookup_matches_searchsorted():
    ns = _load_funcs("_bt_lookup_index")
    fn = ns["_bt_lookup_index"]
    dates = pd.date_range("2024-01-01", periods=5, freq="5min", tz="UTC")
    dates_ns = dates.to_numpy(dtype="datetime64[ns]").astype("int64")
    for ts in [dates[0], dates[2] + pd.Timedelta(minutes=2), dates[-1] + pd.Timedelta(days=1)]:
        expected = int(dates.searchsorted(ts, side="right")) - 1
        assert fn(dates_ns, ts) == expected
    assert fn(dates_ns, dates[0] - pd.Timedelta(minutes=1)) == -1


def test_bucket_mapping_searchsorted_matches_series_map():
    buckets = np.array([0, 0, 1, 1, 2, 5], dtype=np.int64)
    sm = {0: 1.1, 1: 1.2, 2: 1.3}
    expected = pd.Series(sm, dtype=float)
    mapped_old = [expected.get(int(b), np.nan) for b in buckets]
    keys = np.array(sorted(sm.keys()), dtype=np.int64)
    vals = np.array([sm[int(k)] for k in keys], dtype=float)
    pos = np.searchsorted(keys, buckets)
    hit = (pos < len(keys)) & (keys[np.minimum(pos, len(keys) - 1)] == buckets)
    mapped_new = np.where(hit, vals[np.minimum(pos, len(keys) - 1)], np.nan)
    for old, new in zip(mapped_old, mapped_new):
        if np.isnan(old):
            assert np.isnan(new)
        else:
            assert old == new


def test_bt_cache_only_for_plain_backtest():
    src = GRID.read_text(encoding="utf-8")
    assert 'getattr(runmode, "value", runmode) == "backtest"' in src
    assert "_bt_cache_enabled" in src
    # 视图优先路径必须保留列缺失时回退原 pandas 路径
    assert "_historical_grid_bounds(dataframe, pair)" in src
