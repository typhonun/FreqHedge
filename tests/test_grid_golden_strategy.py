"""金标准对齐（策略端）：tests/golden/grid_math_cases.json 驱动。

GridBotBase / DcaTpBotBase 在模块顶层 import freqtrade，CI 无 freqtrade
环境下无法整模块导入，故用 ast 抽取 pure_* 函数源码后 exec 执行——
只测纯函数本身，不依赖 freqtrade 运行时。策略端独有组
（grid_add_size_mult / grid_add_step_mult / unrealized_usdt）仅在此覆盖。
"""
import ast
import json
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "golden" / "grid_math_cases.json"
TOL = 1e-9


def _load_pure(file: str, names: tuple[str, ...]) -> dict:
    tree = ast.parse((ROOT / "strategies" / file).read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in names
    ]
    assert {n.name for n in nodes} == set(names), f"{file} 缺失纯函数: {set(names) - {n.name for n in nodes}}"
    module = ast.Module(body=nodes, type_ignores=[])
    ns = {"np": np}
    exec(compile(module, file, "exec"), ns)  # noqa: S102 - 本地源码常量，可信
    return ns


GRID_PURE = _load_pure("GridBotBase.py", (
    "pure_grid_levels", "pure_grid_step", "pure_grid_step_at_price",
    "pure_effective_tp_pct", "pure_grid_reduce_distance", "pure_grid_next_reduce",
    "pure_grid_add_step_mult", "pure_grid_add_size_mult", "pure_roi_target",
    "pure_unrealized_usdt",
))
DCA_PURE = _load_pure("DcaTpBotBase.py", ("pure_roi_target",))


def _cases(group):
    return json.loads(GOLDEN.read_text(encoding="utf-8"))[group]["cases"]


def _close(actual, expected):
    assert actual == pytest.approx(expected, rel=0, abs=TOL)


@pytest.mark.parametrize("case", _cases("grid_step"), ids=lambda c: str(c))
def test_grid_step(case):
    _close(GRID_PURE["pure_grid_step"](case["lower"], case["upper"], case["count"], case["algo"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_step_at_price"), ids=lambda c: str(c))
def test_grid_step_at_price(case):
    _close(GRID_PURE["pure_grid_step_at_price"](
        case["lower"], case["upper"], case["count"], case["algo"], case["price"]),
        case["expected"])


@pytest.mark.parametrize("case", _cases("grid_reduce_distance"), ids=lambda c: str(c))
def test_grid_reduce_distance(case):
    _close(GRID_PURE["pure_grid_reduce_distance"](case["anchor"], case["step"], case["tp_pct"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_next_reduce"), ids=lambda c: str(c))
def test_grid_next_reduce(case):
    _close(GRID_PURE["pure_grid_next_reduce"](
        case["anchor"], case["step"], case["tp_pct"], case["is_short"]),
        case["expected"])


@pytest.mark.parametrize("case", _cases("effective_tp_pct"), ids=lambda c: str(c))
def test_effective_tp_pct(case):
    _close(GRID_PURE["pure_effective_tp_pct"](case["mode"], case["tp_pct"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("roi_target"), ids=lambda c: str(c))
def test_roi_target_grid(case):
    roi, minutes = GRID_PURE["pure_roi_target"](case["levels"], case["elapsed"])
    exp_roi, exp_min = case["expected"]
    if exp_roi is None:
        assert roi is None
    else:
        _close(roi, exp_roi)
    assert minutes == exp_min


@pytest.mark.parametrize("case", _cases("roi_target"), ids=lambda c: str(c))
def test_roi_target_dca(case):
    roi, minutes = DCA_PURE["pure_roi_target"](case["levels"], case["elapsed"])
    exp_roi, exp_min = case["expected"]
    if exp_roi is None:
        assert roi is None
    else:
        _close(roi, exp_roi)
    assert minutes == exp_min


@pytest.mark.parametrize("case", _cases("grid_add_size_mult"), ids=lambda c: str(c))
def test_grid_add_size_mult(case):
    _close(GRID_PURE["pure_grid_add_size_mult"](case["streak"], case["factor"], case["enabled"]),
           case["expected"])


@pytest.mark.parametrize("case", _cases("grid_add_step_mult"), ids=lambda c: str(c))
def test_grid_add_step_mult(case):
    _close(GRID_PURE["pure_grid_add_step_mult"](
        case["streak"], case["factor"], case["vol_factor"], case["enabled"]),
        case["expected"])


@pytest.mark.parametrize("case", _cases("unrealized_usdt"), ids=lambda c: str(c))
def test_unrealized_usdt(case):
    _close(GRID_PURE["pure_unrealized_usdt"](
        case["positions"], case["rate"], case["is_short"],
        case["fee_open"], case["fee_close"]),
        case["expected"])


@pytest.mark.parametrize("case", _cases("grid_levels"), ids=lambda c: str(c))
def test_grid_levels(case):
    actual = GRID_PURE["pure_grid_levels"](case["lower"], case["upper"], case["count"], case["algo"])
    assert len(actual) == len(case["expected"])
    for a, e in zip(actual, case["expected"]):
        _close(a, e)
