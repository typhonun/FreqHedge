"""金标准对齐（后端端）：tests/golden/grid_math_cases.json 驱动。

被测对象为已下沉的模块级纯函数（position_grid._grid_*），
与策略端 pure_*、前端 gridMath.js 同口径；改任一端公式必须三端同绿。
仅覆盖后端有对应实现的组，缺失组在文末 docstring 注明。
"""
import json
from pathlib import Path

import pytest

from app.services.position_grid import (
    _current_roi,
    _effective_tp_pct,
    _grid_levels_list,
    _grid_next_reduce,
    _grid_reduce_distance,
    _grid_step,
    _grid_step_at_price,
)

GOLDEN = Path(__file__).parent / "golden" / "grid_math_cases.json"
TOL = 1e-9


def _cases(group):
    data = json.loads(GOLDEN.read_text(encoding="utf-8"))
    return data[group]["cases"]


def _close(actual, expected):
    assert actual == pytest.approx(expected, rel=0, abs=TOL)


@pytest.mark.parametrize("case", _cases("grid_step"), ids=lambda c: str(c))
def test_grid_step(case):
    _close(_grid_step(case["lower"], case["upper"], case["count"], case["algo"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_step_at_price"), ids=lambda c: str(c))
def test_grid_step_at_price(case):
    _close(_grid_step_at_price(case["lower"], case["upper"], case["count"],
                               case["algo"], case["price"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_reduce_distance"), ids=lambda c: str(c))
def test_grid_reduce_distance(case):
    _close(_grid_reduce_distance(case["anchor"], case["step"], case["tp_pct"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_next_reduce"), ids=lambda c: str(c))
def test_grid_next_reduce(case):
    _close(_grid_next_reduce(case["anchor"], case["step"], case["tp_pct"],
                             case["is_short"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("effective_tp_pct"), ids=lambda c: str(c))
def test_effective_tp_pct(case):
    g = {"grid_mode": case["mode"], "tp_per_grid_pct": case["tp_pct"]}
    _close(_effective_tp_pct(g), case["expected"])


@pytest.mark.parametrize("case", _cases("roi_target"), ids=lambda c: str(c))
def test_roi_target(case):
    # 金标准为分数制 roi + 达标 minutes；后端 _current_roi 返回百分制 roi（无达标 0）。
    actual_pct = _current_roi(case["elapsed"], case["levels"])
    expected_roi, expected_minutes = case["expected"]
    expected_pct = 0 if expected_roi is None else expected_roi * 100
    _close(actual_pct, expected_pct)
    # minutes 对齐：达标时即最高已达阈值，未达标为 0
    reached = [lv["minutes"] for lv in case["levels"] if case["elapsed"] >= lv["minutes"]]
    assert expected_minutes == (max(reached) if reached else 0)


@pytest.mark.parametrize("case", _cases("grid_levels"), ids=lambda c: str(c))
def test_grid_levels(case):
    actual = _grid_levels_list(case["lower"], case["upper"], case["count"], case["algo"])
    assert len(actual) == len(case["expected"])
    for a, e in zip(actual, case["expected"]):
        _close(a, e)


# 后端无对应实现的组（仅策略端 pure_* 覆盖，见 test_grid_golden_strategy.py）：
#   grid_add_size_mult / grid_add_step_mult / unrealized_usdt
