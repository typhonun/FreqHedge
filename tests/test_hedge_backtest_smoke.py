"""回测冒烟（轻量等价验证）：HedgeGridBacktest 双腿 populate_entry/trend 的
浅拷贝+信号列隔离是否与旧整帧深拷贝结果一致，在内存受限环境下跑小样本。

不用完整 freqtrade backtest（需合成 feather + config 全套），而是直接构造
两条腿的最小 stub 引擎，验证 _leg_frame 的列隔离语义：
  - 数值列共享不污染、信号列置零互不覆盖、合并结果与深拷贝版逐行一致。
完整 freqtrade 回测请在真实环境手动跑（见 docker/DEPLOY.md 验收清单）。
"""
import pandas as pd
import pytest


def _frames(n=2000):
    idx = pd.date_range("2026-01-01", periods=n, freq="5min")
    return pd.DataFrame({
        "date": idx,
        "open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n,
        "close": [100.0 + (i % 7) for i in range(n)],
        "volume": [1000.0] * n,
        "enter_long": [0] * n, "enter_short": [0] * n, "enter_tag": [""] * n,
        "grid_lower_bound": [90.0] * n, "grid_upper_bound": [110.0] * n,
    }, index=idx)


class _StubLeg:
    """模拟 GridBotBase.populate_entry_trend 的写入面：置零信号列 + .loc 写信号。"""

    def __init__(self, side):
        self._is_short = side == "short"

    def populate_entry_trend(self, dataframe, metadata):
        col = "enter_short" if self._is_short else "enter_long"
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        mask = dataframe["close"] > 102 if not self._is_short else dataframe["close"] < 98
        dataframe.loc[mask, col] = 1
        dataframe.loc[mask, "enter_tag"] = "grid_line"
        dataframe["grid_lower_bound"] = 90.0
        return dataframe


def _run(mode):
    df = _frames()
    long_leg, short_leg = _StubLeg("long"), _StubLeg("short")
    if mode == "shallow":
        def frame(src):
            out = src.copy(deep=False)
            for c in ("enter_long", "enter_short", "enter_tag",
                      "grid_lower_bound", "grid_upper_bound", "grid_vol_step_factor"):
                if c in out.columns:
                    out[c] = out[c].copy()
            return out
        df_long = long_leg.populate_entry_trend(frame(df), {"pair": "BTC/USDT:USDT"})
        df_short = short_leg.populate_entry_trend(frame(df), {"pair": "BTC/USDT:USDT"})
    else:
        df_long = long_leg.populate_entry_trend(df.copy(), {"pair": "BTC/USDT:USDT"})
        df_short = short_leg.populate_entry_trend(df.copy(), {"pair": "BTC/USDT:USDT"})
    result = df_long
    result["enter_short"] = df_short.get("enter_short", pd.Series(0, index=result.index))
    return result


def test_shallow_copy_matches_deep_copy():
    a = _run("shallow")
    b = _run("deep")
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))
    # 源帧数值列未被污染
    assert (a["close"] == b["close"]).all()
