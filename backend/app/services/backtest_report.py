# ============================================================
# 回测报告生成与解析（自 backend/app/api/backtest.py 拆分，1D）
# 含：stdout 表格解析、对冲结果合并、结果 JSON 读取、汇总解析、
# 数据保留清理、_report_* 格式化族。全部为纯函数或单文件 IO。
# FREQTRADE_EXE 由 backtest_config 模块解析后注入（见 _run_freqtrade_backtest）。
# ============================================================
import io
import json
import math
import os
import re
import subprocess
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from app.services.backtest_data import (
    FUNDING_RATE_TIMEFRAME,
    LEGACY_FUNDING_RATE_TIMEFRAME,
    MARK_PRICE_TIMEFRAME,
    _get_data_dir,
    _get_local_range,
    _pair_to_filename,
)
from app.services.backtest_job import list_jobs
from config.settings import FREQTRADE_DIR


def _download_artifact_path(pair: str, timeframe: str, data_dir: Path, candle_type: str | None = None) -> Path:
    suffix = candle_type or data_dir.name
    return data_dir / f"{_pair_to_filename(pair)}-{timeframe}-{suffix}.feather"

__all__ = [
    "_split_table_row",
    "_parse_stdout_report",
    "_merge_group_rows",
    "_merge_hedge_results",
    "_replay_hedge_combo_triggers",
    "_find_latest_backtest_result",
    "_read_backtest_result_json",
    "_read_wallet_equity_curve",
    "_run_freqtrade_backtest",
    "_cleanup_old_results",
    "_data_usage_path",
    "_load_data_usage",
    "_note_data_usage",
    "_usage_stems_for",
    "_cleanup_market_data",
    "_cleanup_scanner_cache",
    "_jobs_active",
    "run_retention_cleanups",
    "schedule_retention_cleanup",
    "_safe_float",
    "_safe_int",
    "_first_not_none",
    "_extract_strategy_payload",
    "_daily_trade_ratios",
    "_equity_curve_ratios",
    "_merge_wallet_equity_curves",
    "_parse_summary",
    "_report_number",
    "_report_signed_number",
    "_report_fee_number",
    "_report_optional_number",
    "_report_percent_value",
    "_report_ratio_as_percent",
    "_report_price",
    "_report_duration",
    "_report_trade_duration",
    "_report_timestamp_ms",
    "_report_bool_text",
    "_build_strategy_config_summary",
    "_format_strategy_config_lines",
    "_raw_group_row",
    "_report_profit_factor",
    "_parsed_pair_row",
    "_normalized_pair_rows",
    "_normalized_enter_tag_rows",
]

def _split_table_row(line: str) -> list[str]:
    for sep in ("\u2502", "|"):
        if sep in line:
            parts = [p.strip() for p in line.split(sep)]
            while parts and not parts[0]:
                parts.pop(0)
            while parts and not parts[-1]:
                parts.pop()
            return parts
    return []


def _parse_stdout_report(stdout: str) -> dict:
    result = {
        "summary": {
            "total_trades": 0,
            "total_profit_pct": 0.0,
            "absolute_profit": 0.0,
            "win_rate": 0.0,
            "max_drawdown": 0.0,
            "starting_balance": 0.0,
            "final_balance": 0.0,
            "sharpe": 0.0,
            "profit_factor": 0.0,
            "cagr": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "backtest_start": None,
            "backtest_end": None,
        },
        "pairs": [],
        "exit_reasons": [],
        "trades": [],
    }

    # ── STRATEGY SUMMARY 一行 ──
    for line in stdout.splitlines():
        parts = _split_table_row(line)
        if len(parts) >= 7 and (
                parts[0].startswith("DcaTp")
                or parts[0].startswith("GridBot")
        ):
            try:
                result["summary"]["total_trades"] = int(parts[1])
                result["summary"]["absolute_profit"] = float(parts[3])
                result["summary"]["total_profit_pct"] = float(parts[4])
                win_parts = parts[6].split()
                if len(win_parts) >= 4:
                    result["summary"]["win_rate"] = float(win_parts[3])
                if len(parts) >= 8:
                    m = re.search(r"([\d.]+)%", parts[7])
                    if m:
                        result["summary"]["max_drawdown"] = float(m.group(1))
                break
            except Exception as e:
                print(f"[backtest] parse strategy row failed: {e}, parts={parts}")

    # ── BACKTESTING REPORT（按交易对）──
    in_backtest_section = False
    for line in stdout.splitlines():
        if "BACKTESTING REPORT" in line:
            in_backtest_section = True
            continue
        if in_backtest_section and "LEFT OPEN TRADES" in line:
            break
        if not in_backtest_section:
            continue

        parts = _split_table_row(line)
        if len(parts) >= 6 and re.match(r"^[A-Z0-9]+/[A-Z0-9]+:[A-Z0-9]+$", parts[0]):
            try:
                win_parts = parts[6].split() if len(parts) >= 7 else []
                result["pairs"].append({
                    "pair": parts[0],
                    "trades": int(parts[1]),
                    "avg_profit_pct": float(parts[2]),
                    "total_profit_usdt": float(parts[3]),
                    "total_profit_pct": float(parts[4]),
                    "avg_duration": parts[5] if len(parts) >= 6 else "",
                    "win_rate": float(win_parts[-1]) if win_parts else 0.0,
                })
            except Exception as e:
                print(f"[backtest] parse pair row failed: {e}, parts={parts}")

    # ── EXIT REASON STATS ──
    in_exit_section = False
    for line in stdout.splitlines():
        if "EXIT REASON STATS" in line:
            in_exit_section = True
            continue
        if in_exit_section and "MIXED TAG STATS" in line:
            break
        if not in_exit_section:
            continue

        parts = _split_table_row(line)
        if len(parts) >= 6 and parts[0] and parts[0] != "TOTAL":
            if parts[0] in ("Exit", "Reason"):
                continue
            try:
                win_parts = parts[6].split() if len(parts) >= 7 else []
                result["exit_reasons"].append({
                    "reason": parts[0],
                    "exits": int(parts[1]),
                    "avg_profit_pct": float(parts[2]),
                    "total_profit_usdt": float(parts[3]),
                    "total_profit_pct": float(parts[4]),
                    "avg_duration": parts[5] if len(parts) >= 6 else "",
                    "wins": int(win_parts[0]) if len(win_parts) >= 1 else 0,
                    "losses": int(win_parts[2]) if len(win_parts) >= 3 else 0,
                    "win_rate": float(win_parts[3]) if len(win_parts) >= 4 else 0.0,
                })
            except Exception as e:
                print(f"[backtest] parse exit row failed: {e}, parts={parts}")

    # ── SUMMARY METRICS ──
    for line in stdout.splitlines():
        parts = _split_table_row(line)
        if len(parts) >= 2:
            k, v = parts[0], parts[1]
            try:
                if "Starting balance" in k:
                    result["summary"]["starting_balance"] = float(v.split()[0])
                elif "Final balance" in k:
                    result["summary"]["final_balance"] = float(v.split()[0])
                elif "Sharpe (closed trades)" in k:
                    result["summary"]["sharpe"] = float(v)
                elif "Sharpe (daily wallet balance)" in k:
                    result["summary"]["sharpe"] = float(v)
                elif "Sortino (closed trades)" in k:
                    result["summary"]["sortino"] = float(v)
                elif "Sortino (daily wallet balance)" in k:
                    result["summary"]["sortino"] = float(v)
                elif "Calmar (closed trades)" in k:
                    result["summary"]["calmar"] = float(v)
                elif "Calmar (daily wallet balance)" in k:
                    result["summary"]["calmar"] = float(v)
                elif "Profit factor" in k:
                    result["summary"]["profit_factor"] = float(v)
                elif k.strip() == "CAGR %":
                    result["summary"]["cagr"] = float(str(v).replace("%", "").strip())
                elif "Backtesting from" in k:
                    result["summary"]["backtest_start"] = v
                elif "Backtesting to" in k:
                    result["summary"]["backtest_end"] = v
            except Exception:
                pass

    # Standard Calmar = annualized return / max drawdown (override trade/wallet variants).
    cagr_value = _safe_float(result["summary"].get("cagr"), 0.0)
    dd_value = _safe_float(result["summary"].get("max_drawdown"), 0.0)
    result["summary"]["calmar"] = round(cagr_value / dd_value, 2) if dd_value > 0 else 0.0

    return result


# ══════════════════════════════════════════════════════════════
# ★ 对冲双腿回测：合并结果
# ══════════════════════════════════════════════════════════════
def _merge_group_rows(rows: list[dict], name_key: str) -> list[dict]:
    merged = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = row.get(name_key) or row.get("pair") or row.get("reason") or row.get("key") or "-"
        item = merged.setdefault(
            name,
            {
                "name": name,
                name_key: name,
                "trades": 0,
                "avg_profit_pct": 0.0,
                "total_profit_usdt": 0.0,
                "total_profit_pct": 0.0,
                "avg_duration": "-",
                "win_rate": None,
                "win_text": None,
                "profit_factor": None,
                "exits": 0,
                "wins": 0,
                "losses": 0,
            },
        )
        trades = _safe_int(row.get("trades", row.get("exits")), 0)
        item["trades"] += trades
        item["exits"] += trades
        item["wins"] += _safe_int(row.get("wins"), 0)
        item["losses"] += _safe_int(row.get("losses"), 0)
        item["total_profit_usdt"] = round(
            item["total_profit_usdt"] + _safe_float(row.get("total_profit_usdt"), 0.0), 4
        )
        item["total_profit_pct"] = round(
            item["total_profit_pct"] + _safe_float(row.get("total_profit_pct"), 0.0), 4
        )
        avg_pct = row.get("avg_profit_pct")
        if avg_pct is not None:
            item["avg_profit_pct"] = round(
                item["avg_profit_pct"]
                + _safe_float(avg_pct, 0.0) * max(trades, 1),
                4,
            )
        if trades and row.get("win_rate") is not None:
            item["win_rate"] = round(
                (item["win_rate"] or 0.0)
                + _safe_float(row.get("win_rate"), 0.0) * trades,
                4,
            )
    rows_out = []
    for item in merged.values():
        trades = item["trades"] or item["exits"]
        if trades:
            item["avg_profit_pct"] = round(item["avg_profit_pct"] / trades, 4)
            if item["win_rate"] is not None:
                item["win_rate"] = round(item["win_rate"] / trades, 4)
        item.pop("exits", None)
        item.pop("wins", None)
        item.pop("losses", None)
        rows_out.append(item)
    return rows_out


def _merge_hedge_results(long_result: dict, short_result: dict, meta: dict) -> dict:
    long_result = long_result if isinstance(long_result, dict) else {}
    short_result = short_result if isinstance(short_result, dict) else {}
    long_summary = long_result.get("summary") if isinstance(long_result.get("summary"), dict) else {}
    short_summary = short_result.get("summary") if isinstance(short_result.get("summary"), dict) else {}

    starting = _safe_float(long_summary.get("starting_balance"), 0.0) + _safe_float(
        short_summary.get("starting_balance"), 0.0
    )
    final = _safe_float(long_summary.get("final_balance"), 0.0) + _safe_float(
        short_summary.get("final_balance"), 0.0
    )
    absolute = _safe_float(long_summary.get("absolute_profit"), 0.0) + _safe_float(
        short_summary.get("absolute_profit"), 0.0
    )
    total_trades = _safe_int(long_summary.get("total_trades"), 0) + _safe_int(
        short_summary.get("total_trades"), 0
    )
    win_rate = 0.0
    if total_trades:
        win_rate = round(
            (
                _safe_float(long_summary.get("win_rate"), 0.0) * _safe_int(long_summary.get("total_trades"), 0)
                + _safe_float(short_summary.get("win_rate"), 0.0) * _safe_int(short_summary.get("total_trades"), 0)
            )
            / total_trades,
            2,
        )

    # Combined CAGR must be recomputed from the merged balance and the union of both
    # legs' date ranges. Taking max() of per-leg CAGR is not a valid combination.
    def _parse_dt(value):
        try:
            return datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None

    leg_start = [
        dt for dt in (
            _parse_dt(long_summary.get("backtest_start")),
            _parse_dt(short_summary.get("backtest_start")),
        )
        if dt is not None
    ]
    leg_end = [
        dt for dt in (
            _parse_dt(long_summary.get("backtest_end")),
            _parse_dt(short_summary.get("backtest_end")),
        )
        if dt is not None
    ]
    if leg_start and leg_end:
        combined_days = max(1, (max(leg_end) - min(leg_start)).days)
    else:
        combined_days = max(
            1,
            _safe_int(long_summary.get("backtest_days"), 0),
            _safe_int(short_summary.get("backtest_days"), 0),
        )
    if starting > 0 and final >= 0:
        combined_cagr = ((final / starting) ** (365.0 / combined_days) - 1.0) * 100.0
    else:
        combined_cagr = 0.0

    # Combined drawdown from the merged, close-time realized equity curve.
    merged_closed = []
    for leg_result in (long_result, short_result):
        for trade in leg_result.get("trades") or []:
            if isinstance(trade, dict) and not trade.get("is_open"):
                merged_closed.append(trade)
    merged_closed.sort(key=lambda t: _safe_float(t.get("close_timestamp"), 0.0))
    combined_peak = starting
    combined_equity = starting
    combined_max_dd = 0.0
    combined_gross_profit = 0.0
    combined_gross_loss = 0.0
    for trade in merged_closed:
        trade_profit = _safe_float(trade.get("profit_abs"), 0.0)
        combined_equity += trade_profit
        if trade_profit > 0:
            combined_gross_profit += trade_profit
        elif trade_profit < 0:
            combined_gross_loss += -trade_profit
        combined_peak = max(combined_peak, combined_equity)
        if combined_peak > 0:
            combined_max_dd = max(
                combined_max_dd, (combined_peak - combined_equity) / combined_peak
            )

    combined_profit_factor = (
        combined_gross_profit / combined_gross_loss
        if combined_gross_loss > 0
        else 0.0
    )
    combined_profit_factor_infinite = bool(
        combined_gross_loss == 0 and combined_gross_profit > 0
    )
    combined_sharpe, combined_sortino = _daily_trade_ratios(
        merged_closed,
        starting,
        long_summary.get("backtest_start") or short_summary.get("backtest_start"),
        long_summary.get("backtest_end") or short_summary.get("backtest_end"),
    )
    sharpe_realized = combined_sharpe
    sortino_realized = combined_sortino

    # Merge wallet equity curves from both legs to compute MTM Sharpe/Sortino
    long_equity = long_result.get("equity_curve", [])
    short_equity = short_result.get("equity_curve", [])
    if long_equity and short_equity:
        merged_equity = _merge_wallet_equity_curves(long_equity, short_equity)
        if merged_equity and starting > 0:
            sharpe_mtm, sortino_mtm = _equity_curve_ratios(merged_equity, starting)
            if sharpe_mtm is not None:
                sharpe_realized = sharpe_mtm
            if sortino_mtm is not None:
                sortino_realized = sortino_mtm

    summary = {
        "backtest_start": long_summary.get("backtest_start") or short_summary.get("backtest_start"),
        "backtest_end": long_summary.get("backtest_end") or short_summary.get("backtest_end"),
        "starting_balance": round(starting, 2),
        "final_balance": round(final, 2),
        "absolute_profit": round(absolute, 2),
        "total_profit_pct": round((absolute / starting * 100.0) if starting else 0.0, 2),
        "total_trades": total_trades,
        "max_open_trades": _safe_int(long_summary.get("max_open_trades"), 0)
        + _safe_int(short_summary.get("max_open_trades"), 0),
        "win_rate": win_rate,
        "profit_factor": combined_profit_factor,
        "profit_factor_infinite": combined_profit_factor_infinite,
        "sharpe": (
            combined_sharpe
            if combined_sharpe is not None
            else max(
                _safe_float(long_summary.get("sharpe"), 0.0),
                _safe_float(short_summary.get("sharpe"), 0.0),
            )
        ),
        "sortino": (
            combined_sortino
            if combined_sortino is not None
            else max(
                _safe_float(long_summary.get("sortino"), 0.0),
                _safe_float(short_summary.get("sortino"), 0.0),
            )
        ),
        "sharpe_realized": sharpe_realized,
        "sortino_realized": sortino_realized,
        "sharpe_mtm": sharpe_realized,  # MTM Sharpe from merged equity curve
        "sortino_mtm": sortino_realized,  # MTM Sortino from merged equity curve
        "cagr": round(combined_cagr, 2),
        "max_drawdown": round(combined_max_dd * 100.0, 2),
        "calmar": round(
            combined_cagr / (combined_max_dd * 100.0), 2
        ) if combined_max_dd > 0 else 0.0,
        "best_pair": long_summary.get("best_pair") or short_summary.get("best_pair"),
        "worst_pair": long_summary.get("worst_pair") or short_summary.get("worst_pair"),
        "best_trade_pct": max(
            _safe_float(long_summary.get("best_trade_pct"), 0.0),
            _safe_float(short_summary.get("best_trade_pct"), 0.0),
        ),
        "worst_trade_pct": min(
            _safe_float(long_summary.get("worst_trade_pct"), 0.0),
            _safe_float(short_summary.get("worst_trade_pct"), 0.0),
        ),
    }

    trades = []
    for leg_result, leg_meta in ((long_result, meta.get("long") or {}), (short_result, meta.get("short") or {})):
        for trade in leg_result.get("trades") or []:
            if not isinstance(trade, dict):
                continue
            item = dict(trade)
            item["hedge_side"] = leg_meta.get("side")
            item["hedge_bot_id"] = leg_meta.get("bot_id")
            item["hedge_label"] = leg_meta.get("label")
            trades.append(item)
    trades.sort(key=lambda t: _safe_float(t.get("open_timestamp"), 0.0))

    return {
        "summary": summary,
        "pairs": _merge_group_rows(
            (long_result.get("pairs") or []) + (short_result.get("pairs") or []), "pair"
        ),
        "exit_reasons": _merge_group_rows(
            (long_result.get("exit_reasons") or []) + (short_result.get("exit_reasons") or []),
            "reason",
        ),
        "trades": trades,
        "hedge": meta,
        "result_file": None,
        "config": {
            "side": "hedge",
            "timeframe": meta.get("timeframe"),
            "timerange": meta.get("timerange"),
            "strategy": "GridBotLong+GridBotShort",
            "hedge": meta,
        },
    }


def _replay_hedge_combo_triggers(
    long_result: dict, short_result: dict, target_profit
) -> dict | None:
    """事后回放联合止盈触发点（近似，不改变交易路径）。

    口径：实盘 check_combo_profit 用「持仓浮盈 + 本轮已平仓盈亏」，回放只有
    逐笔已平仓 profit_abs，故按 realized-only 累计，触发时点为保守下界。
    触发后按实盘语义（force_exit_all + 重启）重置轮次基线，但后续交易仍是
    原回测路径，未真正换币。
    """
    target = _safe_float(target_profit, 0.0)
    if target <= 0:
        return None

    legs_trades = {
        side: [
            t
            for t in ((result or {}).get("trades") or [])
            if isinstance(t, dict)
        ]
        for side, result in (("long", long_result), ("short", short_result))
    }
    close_events = []
    for side, trades in legs_trades.items():
        for trade in trades:
            if trade.get("is_open"):
                continue
            close_ts = _safe_float(trade.get("close_timestamp"), 0.0)
            if close_ts > 0:
                close_events.append((close_ts, side, trade))
    close_events.sort(key=lambda item: item[0])

    def _leg_state(side: str, ts: float) -> dict:
        open_items = []
        current_pair = None
        last_close = -1.0
        for trade in legs_trades[side]:
            open_ts = _safe_float(trade.get("open_timestamp"), 0.0)
            close_ts = _safe_float(trade.get("close_timestamp"), 0.0)
            is_open = bool(trade.get("is_open"))
            if open_ts <= ts and (is_open or close_ts <= 0 or close_ts > ts):
                open_items.append(trade.get("pair"))
            if not is_open and 0 < close_ts <= ts and close_ts >= last_close:
                last_close = close_ts
                current_pair = trade.get("pair")
        if open_items:
            current_pair = open_items[0] or current_pair
        return {
            "flat": not open_items,
            "open_count": len(open_items),
            "open_pairs": [p for p in open_items if p],
            "current_pair": current_pair,
        }

    triggers = []
    trigger_total = 0
    realized_total = 0.0
    baseline = 0.0
    round_peak = 0.0
    max_round_profit = 0.0
    round_pairs = {"long": [], "short": []}
    truncated = False

    for close_ts, side, trade in close_events:
        realized_total += _safe_float(trade.get("profit_abs"), 0.0)
        pair = trade.get("pair")
        if pair and pair not in round_pairs[side]:
            round_pairs[side].append(pair)
        round_profit = realized_total - baseline
        round_peak = max(round_peak, round_profit)
        if round_profit < target:
            continue

        states = {s: _leg_state(s, close_ts) for s in ("long", "short")}
        both_flat = all(state["flat"] for state in states.values())
        trigger = {
            "index": len(triggers) + 1,
            "timestamp": int(close_ts),
            "time": _report_timestamp_ms(close_ts),
            "round_profit": round(round_profit, 2),
            "target_profit": target,
            "both_flat": both_flat,
            "force_close_count": sum(state["open_count"] for state in states.values()),
            "legs": states,
            "round_pairs": {s: list(pairs) for s, pairs in round_pairs.items()},
        }
        trigger_total += 1
        if len(triggers) < 100:
            triggers.append(trigger)
        else:
            truncated = True
        baseline = realized_total
        round_peak = 0.0
        max_round_profit = max(max_round_profit, round(round_profit, 2))
        round_pairs = {"long": [], "short": []}

    max_round_profit = max(max_round_profit, round(round_peak, 2))
    return {
        "target_profit": target,
        "trigger_count": trigger_total,
        "events": triggers,
        "truncated": truncated,
        "total_realized_profit": round(realized_total, 2),
        "final_round_profit": round(realized_total - baseline, 2),
        "max_round_profit": round(max_round_profit, 2),
        "note": (
            "基于两腿已平仓 profit_abs 回放；未计入持仓浮盈，触发时点为保守下界。"
            "触发后按实盘语义重置轮次基线，但后续交易仍为原回测路径，未模拟换币。"
        ),
        "live_semantics": [
            "仿真口径：组合权益=已平仓已实现+持仓浮盈，触发后重置基线可反复触发；",
            "实盘 combo_tp 为一次性触发（组启用标志触发后自动关闭，需手动重开）；",
            "实盘利润口径为 PositionService 浮盈+已实现汇总，手续费/资金费计入方式不同；",
            "回测强平以 custom_exit 市价单近似，实盘为真实市价单；",
            "回测换币使用历史扫描快照排名，实盘为实时扫描+机器人重启。",
        ],
    }



# ══════════════════════════════════════════════════════════════
# ★ 回测结果文件定位 & 读取（支持 .zip / .json）
# ══════════════════════════════════════════════════════════════
def _find_latest_backtest_result() -> Optional[Path]:
    """
    在 user_data/backtest_results 下找最新一次回测结果文件。

    freqtrade 2026.x 默认导出：
      backtest-result-<ts>.zip           （内含主结果 json + _config.json + .meta.json）
      backtest-result-<ts>.meta.json
      backtest-result-<ts>_config.json

    旧版/未压缩时可能是：
      backtest-result-<ts>.json

    返回：最新的 .zip 或 .json（按 mtime 降序取第一个）
    """
    d = FREQTRADE_DIR / "user_data" / "backtest_results"
    if not d.exists():
        return None

    candidates = []
    for f in d.glob("backtest-result-*"):
        name = f.name
        if name.endswith(".meta.json"):
            continue
        if name.endswith("_config.json"):
            continue
        if f.suffix in (".zip", ".json"):
            candidates.append(f)

    if not candidates:
        return None

    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _read_backtest_result_json(path: Path) -> Optional[dict]:
    """
    读取回测结果 JSON。
    - .json → 直接读
    - .zip  → 从 zip 里找最大的主结果 json（排除 _config.json / .meta.json）
    """
    try:
        if path.suffix == ".json":
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

        if path.suffix == ".zip":
            with zipfile.ZipFile(path, "r") as zf:
                json_members = [
                    n for n in zf.namelist()
                    if n.endswith(".json")
                    and not n.endswith("_config.json")
                    and not n.endswith(".meta.json")
                ]
                if not json_members:
                    print(f"[backtest] zip 里没有主结果 json: {path}")
                    return None
                json_members.sort(
                    key=lambda n: zf.getinfo(n).file_size,
                    reverse=True,
                )
                with zf.open(json_members[0]) as fp:
                    return json.load(fp)
    except Exception as e:
        print(f"[backtest] 读取结果文件失败 {path}: {e}")
        return None

    return None


def _read_wallet_equity_curve(result_file) -> list:
    """从回测结果 zip 中读取钱包快照，生成按时间排序的浮动权益曲线。

    freqtrade 把每次钱包采样存为 ``*_wallet.feather``（列：date,currency,rate,balance），
    其中 futures 的未实现盈亏已计入（见 backtesting._capture_unrealized_pnl）。
    返回 [{time: ms_epoch, balance: float}]，最多约 1500 个点（均匀抽样）。

    权益口径统一为“主钱包行 + 子钱包调整”：
    - 同一时间的第一行视为主钱包行，其余行之和为子钱包调整（adj）；
    - 当 adj 缺失（仅剩主行）时，沿用上一有效 adj，避免整段曲线跳到主行全额；
    - 曲线末尾的结算快照（与前一点间隔极小且主行已结算）直接取主行；
    - 首行之后若主行本身为负或异常，则回退到该时间点的总和。
    """
    if not isinstance(result_file, Path) or result_file.suffix != ".zip":
        return []
    try:
        with zipfile.ZipFile(result_file, "r") as zf:
            members = [n for n in zf.namelist() if n.endswith("_wallet.feather")]
            if not members:
                return []
            members.sort(key=lambda n: zf.getinfo(n).file_size, reverse=True)
            raw = zf.read(members[0])
        df = pd.read_feather(io.BytesIO(raw))
        if df is None or df.empty:
            return []
        df["total_quote"] = df["rate"].astype(float) * df["balance"].astype(float)
        curve = _unified_wallet_equity(df)
        items = list(curve.items())
    except Exception as e:
        print(f"[backtest] 读取钱包曲线失败 {result_file}: {e}")
        return []

    max_points = 1500
    if len(items) > max_points:
        step = math.ceil(len(items) / max_points)
        sampled = items[::step]
        if sampled[-1] is not items[-1]:
            sampled.append(items[-1])
        items = sampled
    points = []
    for ts, value in items:
        try:
            t = pd.Timestamp(ts)
            if t.tzinfo is None:
                t = t.tz_localize("UTC")
            points.append({
                "time": int(t.timestamp() * 1000),
                "balance": round(float(value), 4),
            })
        except Exception:
            continue
    return points


def _unified_wallet_equity(df) -> "pd.Series":
    """按时间统一钱包权益：主行 + 子钱包调整（adj 缺失时前值填充）。

    同一时间多行时，第一行视为主钱包行，其余行之和为 adj。
    若某时间点只有主行（adj 缺失），沿用上一有效 adj；
    若主行 <= 0 或非有限，回退到该时间点的总和并作为新的主行锚点。
    曲线末尾与前一点仅相差微秒/毫秒的结算快照直接取主行（adj 已结算为 0）。
    """
    if df is None or getattr(df, "empty", True):
        return pd.Series(dtype=float)
    grouped = df.groupby("date", sort=True)

    def _first_total_week(group):
        values = group["total_quote"].astype(float)
        first = float(values.iloc[0]) if len(values) else 0.0
        total = float(values.sum()) if len(values) else 0.0
        adj = total - first if len(values) > 1 else None
        return first, total, adj

    rows = grouped.apply(_first_total_week, include_groups=False)
    if rows.empty:
        return pd.Series(dtype=float)

    main_values = []
    totals = []
    adjs = []
    for first, total, adj in rows.tolist():
        main_values.append(float(first))
        totals.append(float(total))
        adjs.append(None if adj is None else float(adj))

    equity = []
    last_valid_adj = None
    last_valid_main = None
    index = grouped.size().index
    timestamps = list(index)
    # 尾部结算快照：最后一个点 adj 缺失、与前一点仅相差微秒/毫秒、主行已跳到结算值
    is_settlement_tail = False
    if len(timestamps) >= 2 and adjs and adjs[-1] is None:
        try:
            delta_seconds = (pd.Timestamp(timestamps[-1]) - pd.Timestamp(timestamps[-2])).total_seconds()
        except Exception:
            delta_seconds = None
        if delta_seconds is not None and 0 <= delta_seconds < 1:
            last_main = main_values[-1]
            prev_main = main_values[-2]
            if math.isfinite(last_main) and math.isfinite(prev_main) and abs(last_main - prev_main) > 1e-9:
                is_settlement_tail = True

    for idx, main in enumerate(main_values):
        adj = adjs[idx]
        if adj is not None and math.isfinite(adj):
            last_valid_adj = adj
        if is_settlement_tail and idx == len(main_values) - 1 and math.isfinite(main) and main > 0:
            # 结算尾点：子钱包已落袋，直接取主行作为最终权益
            equity.append(main)
            last_valid_main = main
            last_valid_adj = 0.0
            continue
        if math.isfinite(main) and main > 0:
            last_valid_main = main
            use_adj = adj if (adj is not None and math.isfinite(adj)) else (last_valid_adj or 0.0)
            equity.append(main + use_adj)
        else:
            total = totals[idx]
            if math.isfinite(total):
                equity.append(total)
                if total > 0:
                    last_valid_main = total
                    # 主行异常时以总和为锚点，清掉旧 adj，避免后续主行叠加错误调整
                    last_valid_adj = 0.0
            else:
                equity.append(last_valid_main if last_valid_main is not None else 0.0)

    return pd.Series(equity, index=index, dtype=float)


# ══════════════════════════════════════════════════════════════
# ★ 回测执行
# ══════════════════════════════════════════════════════════════
def _run_freqtrade_backtest(config_path: Path, strategy: str,
                            timeframe: str, timerange: str,
                            export_dir: Path, freqtrade_exe: str | None = None) -> dict:
    exe = freqtrade_exe
    if exe is None:
        from app.services.backtest_config import FREQTRADE_EXE as _exe
        exe = _exe
    if not exe:
        raise RuntimeError("freqtrade 可执行文件未找到")

    started_at = time.time()   # ★ 函数开头记下启动时间
    cmd = [
        exe,
        "backtesting",
        "--config", str(config_path),
        "--strategy", strategy,
        "-i", timeframe,
        "--timerange", timerange,
        "--cache", "day",
        "--export", "trades",
    ]

    print(f"[backtest] cmd = {' '.join(cmd)}")

    proc = subprocess.run(...)

    if proc.returncode != 0:
        raise RuntimeError(...)

    # ★ 找最新一次回测结果（zip 或 json），并过滤旧文件
    result_file = _find_latest_backtest_result()
    if result_file:
        if result_file.stat().st_mtime < started_at - 10:
            age = time.time() - result_file.stat().st_mtime
            print(f"[backtest] 忽略旧结果文件（{age:.0f}s 前生成）：{result_file}")
            result_file = None

    if result_file:
        print(f"[backtest] result file = {result_file}")
        raw_json = _read_backtest_result_json(result_file)
        if raw_json is not None:
            result = _parse_summary(raw_json)
            result["equity_curve"] = _read_wallet_equity_curve(result_file)
            # Compute MTM Sharpe/Sortino from equity curve
            equity_curve = result.get("equity_curve", [])
            starting_balance = _safe_float(result.get("summary", {}).get("starting_balance"), 0.0)
            if equity_curve and starting_balance > 0:
                sharpe_mtm, sortino_mtm = _equity_curve_ratios(equity_curve, starting_balance)
                if sharpe_mtm is not None:
                    result.setdefault("summary", {})["sharpe_mtm"] = round(sharpe_mtm, 2)
                if sortino_mtm is not None:
                    result.setdefault("summary", {})["sortino_mtm"] = round(sortino_mtm, 2)
            return result

    print("[backtest] JSON 未找到或读取失败，改用 stdout 解析")
    return _parse_stdout_report(proc.stdout)


def _cleanup_old_results(results_dir: Path, keep: int = 10):
    if not results_dir.exists():
        return

    main_files = []
    for f in results_dir.glob("backtest-result-*"):
        name = f.name
        if name.endswith(".meta.json"):
            continue
        if name.endswith("_config.json"):
            continue
        if name.endswith(".zip") or name.endswith(".json"):
            main_files.append(f)

    if len(main_files) <= keep:
        return

    main_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    to_delete = main_files[keep:]

    deleted = 0
    freed = 0
    for main_file in to_delete:
        stem = main_file.stem
        siblings = [
            results_dir / f"{stem}.zip",
            results_dir / f"{stem}.json",
            results_dir / f"{stem}.meta.json",
            results_dir / f"{stem}_config.json",
        ]
        for f in siblings:
            if f.exists():
                try:
                    freed += f.stat().st_size
                    f.unlink()
                    deleted += 1
                except Exception as e:
                    print(f"[cleanup] 删除失败 {f}: {e}")

    if deleted:
        print(
            f"[cleanup] 清理 {deleted} 个文件，"
            f"释放 {freed / 1024 / 1024:.2f} MB"
        )


# ══════════════════════════════════════════════════════════════
# ★ 历史数据保留策略
#   - user_data/data/ 下的 feather 文件按"最近使用时间"清理：
#     登记于 _usage.json，未登记的按文件 mtime 兜底。
#   - backtest_results/historical_scanner/ 快照/manifest/selections
#     超期删除（缺失时均会自动重算，fail-safe）。
#   - 仅在没有任何 pending/running 回测/下载任务时执行，
#     避免删除正在被 freqtrade 读取/写入的数据文件。
# ══════════════════════════════════════════════════════════════

_DATA_USAGE_NAME = "_usage.json"
_DATA_RETENTION_DAYS = int(os.getenv("DCATP_DATA_RETENTION_DAYS", "30") or 30)
_SCANNER_CACHE_RETENTION_DAYS = int(
    os.getenv("DCATP_SCANNER_CACHE_RETENTION_DAYS", "30") or 30
)
_CLEANUP_SCHEDULED = False
_CLEANUP_LOCK = threading.Lock()


def _data_usage_path(data_dir: Path) -> Path:
    return data_dir / _DATA_USAGE_NAME


def _load_data_usage(data_dir: Path) -> dict:
    try:
        data = json.loads(_data_usage_path(data_dir).read_text(encoding="utf-8"))
        files = data.get("files")
        return files if isinstance(files, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _note_data_usage(data_dir: Path, stems: list[str]) -> None:
    """登记数据文件的最近使用时间（文件名去掉 .feather 后的 stem）。"""
    if not stems:
        return
    usage = _load_data_usage(data_dir)
    now = time.time()
    for stem in stems:
        if isinstance(stem, str) and stem:
            usage[stem] = now
    try:
        tmp = _data_usage_path(data_dir).with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"version": 1, "files": usage}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, _data_usage_path(data_dir))
    except OSError as exc:
        print(f"[data-usage] 写入失败 {data_dir}: {exc}")


def _usage_stems_for(
    pairs: list[str],
    timeframes: list[str],
    data_dir: Path,
    include_funding: bool = False,
) -> list[str]:
    stems = [
        _download_artifact_path(pair, tf, data_dir).stem
        for pair in pairs
        for tf in timeframes
    ]
    if include_funding:
        for pair in pairs:
            stems.append(
                _download_artifact_path(
                    pair, FUNDING_RATE_TIMEFRAME, data_dir, "funding_rate"
                ).stem
            )
            stems.append(
                _download_artifact_path(
                    pair, LEGACY_FUNDING_RATE_TIMEFRAME, data_dir, "funding_rate"
                ).stem
            )
            stems.append(
                _download_artifact_path(
                    pair, MARK_PRICE_TIMEFRAME, data_dir, "mark"
                ).stem
            )
    return stems


def _cleanup_market_data(data_dir: Path, retention_days: int) -> dict:
    """删除 data_dir 下闲置超过 retention_days 的 feather/.bak 文件。"""
    stats = {"deleted": 0, "freed": 0}
    if retention_days <= 0 or not data_dir.is_dir():
        return stats
    cutoff = time.time() - retention_days * 86400
    usage = _load_data_usage(data_dir)
    existing_stems = set()

    for path in data_dir.glob("*.feather"):
        stem = path.name[: -len(".feather")]
        existing_stems.add(stem)
        last_used = usage.get(stem)
        if last_used is None:
            try:
                last_used = path.stat().st_mtime
            except OSError:
                continue
        if last_used >= cutoff:
            continue
        try:
            stats["freed"] += path.stat().st_size
            path.unlink()
            stats["deleted"] += 1
        except OSError as exc:
            print(f"[data-cleanup] 删除失败 {path}: {exc}")

    for path in data_dir.glob("*.bak"):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            stats["freed"] += path.stat().st_size
            path.unlink()
            stats["deleted"] += 1
        except OSError as exc:
            print(f"[data-cleanup] 删除失败 {path}: {exc}")

    # 修剪 usage 中已不存在文件的记录，避免无限膨胀
    if usage:
        pruned = {k: v for k, v in usage.items() if k in existing_stems}
        if len(pruned) != len(usage):
            try:
                tmp = _data_usage_path(data_dir).with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {"version": 1, "files": pruned}, separators=(",", ":")
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, _data_usage_path(data_dir))
            except OSError:
                pass
    return stats


def _cleanup_scanner_cache(retention_days: int) -> dict:
    """删除 historical_scanner 下超期的 manifest/snapshot/selection 文件。"""
    stats = {"deleted": 0, "freed": 0}
    if retention_days <= 0:
        return stats
    root = (
        FREQTRADE_DIR / "user_data" / "backtest_results" / "historical_scanner"
    )
    if not root.is_dir():
        return stats
    cutoff = time.time() - retention_days * 86400
    for path in root.iterdir():
        if not path.is_file():
            continue
        if path.suffix not in (".json", ".jsonl", ".tmp"):
            continue
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            stats["freed"] += path.stat().st_size
            path.unlink()
            stats["deleted"] += 1
        except OSError as exc:
            print(f"[scanner-cache-cleanup] 删除失败 {path}: {exc}")
    return stats


def _jobs_active() -> bool:
    return any(
        job["status"] in ("pending", "running") for job in list_jobs()
    )


def run_retention_cleanups() -> None:
    """空闲时执行数据目录与 scanner 缓存清理（可重复调用，内部有锁）。"""
    global _CLEANUP_SCHEDULED
    if _CLEANUP_SCHEDULED or _jobs_active():
        return
    with _CLEANUP_LOCK:
        if _CLEANUP_SCHEDULED or _jobs_active():
            return
        _CLEANUP_SCHEDULED = True
        try:
            data_root = FREQTRADE_DIR / "user_data" / "data"
            total_deleted = total_freed = 0
            if data_root.is_dir():
                for data_dir in data_root.glob("*/*"):
                    if not data_dir.is_dir():
                        continue
                    if _jobs_active():
                        break
                    stats = _cleanup_market_data(data_dir, _DATA_RETENTION_DAYS)
                    total_deleted += stats["deleted"]
                    total_freed += stats["freed"]
            scanner_stats = _cleanup_scanner_cache(_SCANNER_CACHE_RETENTION_DAYS)
            total_deleted += scanner_stats["deleted"]
            total_freed += scanner_stats["freed"]
            if total_deleted:
                print(
                    f"[retention] 清理 {total_deleted} 个文件，"
                    f"释放 {total_freed / 1024 / 1024:.2f} MB"
                )
        except Exception as exc:
            print(f"[retention] 清理失败（不影响运行）: {exc}")
        finally:
            _CLEANUP_SCHEDULED = False


def schedule_retention_cleanup(delay: float = 10.0) -> None:
    """延迟触发清理：等待在跑任务结束后执行；仍有任务则放弃（下次任务结束再试）。"""
    def _worker():
        if delay:
            time.sleep(delay)
        # 最多等 10 分钟让在跑任务结束
        for _ in range(120):
            if not _jobs_active():
                run_retention_cleanups()
                return
            time.sleep(5)

    threading.Thread(target=_worker, daemon=True).start()


# ══════════════════════════════════════════════════════════════
# ★ 结果解析（多版本字段兼容）
# ══════════════════════════════════════════════════════════════
def _safe_float(v, default=0.0) -> float:
    try:
        if v is None:
            return default
        if isinstance(v, str):
            v = v.replace("%", "").strip()
        number = float(v)
        if not math.isfinite(number):
            return default
        return number
    except Exception:
        return default


def _safe_int(v, default=0) -> int:
    try:
        if v is None:
            return default
        return int(v)
    except Exception:
        return default


def _first_not_none(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def _extract_strategy_payload(data: dict) -> dict:
    """Return the per-strategy result object from a freqtrade result document."""
    if not isinstance(data, dict):
        return {}

    strategy_root = data.get("strategy", {}) or {}
    if isinstance(strategy_root, dict):
        for value in strategy_root.values():
            if isinstance(value, dict) and (
                "trades" in value or "total_trades" in value
            ):
                return value
        if "total_trades" in strategy_root:
            return strategy_root

    comparison = data.get("strategy_comparison") or []
    if (
        isinstance(comparison, list)
        and comparison
        and isinstance(comparison[0], dict)
    ):
        return comparison[0]
    return {}


def _daily_trade_ratios(trades: list, starting_balance: float,
                        start_value, end_value) -> tuple[float | None, float | None]:
    """Daily realized-equity Sharpe/Sortino from the trade list.

    The trade list is the same source used for final_balance and max drawdown, so the
    resulting ratios reconcile with the official result instead of relying on the
    (sometimes stale) wallet snapshots.
    """
    if not isinstance(trades, list) or not trades or starting_balance <= 0:
        return None, None
    try:
        start_day = datetime.fromisoformat(str(start_value)).replace(tzinfo=timezone.utc).date()
        end_day = datetime.fromisoformat(str(end_value)).replace(tzinfo=timezone.utc).date()
    except (TypeError, ValueError):
        return None, None
    if end_day < start_day:
        return None, None

    pnl_by_day: dict = {}
    for trade in trades:
        if not isinstance(trade, dict) or trade.get("is_open"):
            continue
        close_ts = _safe_float(trade.get("close_timestamp"), None)
        if close_ts:
            day = datetime.fromtimestamp(close_ts / 1000, tz=timezone.utc).date()
        else:
            try:
                day = datetime.fromisoformat(
                    str(trade.get("close_date"))
                ).replace(tzinfo=timezone.utc).date()
            except (TypeError, ValueError):
                continue
        pnl_by_day[day] = pnl_by_day.get(day, 0.0) + _safe_float(trade.get("profit_abs"), 0.0)

    equity = starting_balance
    returns = []
    day = start_day
    while day <= end_day:
        pnl = pnl_by_day.get(day, 0.0)
        returns.append(pnl / equity if equity else 0.0)
        equity += pnl
        day += timedelta(days=1)

    if len(returns) < 2:
        return None, None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    std = math.sqrt(variance)
    downside = [r for r in returns if r < 0]
    down_dev = (
        math.sqrt(sum(r * r for r in downside) / len(returns)) if downside else 0.0
    )
    sharpe = (mean / std * math.sqrt(365)) if std > 0 else 0.0
    sortino = (mean / down_dev * math.sqrt(365)) if down_dev > 0 else 0.0
    return float(sharpe), float(sortino)


def _equity_curve_ratios(equity_curve: list, starting_balance: float) -> tuple[float | None, float | None]:
    """Compute MTM (mark-to-market) Sharpe/Sortino from wallet equity curve.

    The equity curve comes from wallet snapshots (feather files) which include
    unrealized P&L, providing a true MTM view of portfolio performance.

    Args:
        equity_curve: List of {time: ms_epoch, balance: float} points
        starting_balance: Initial balance for return calculation

    Returns:
        (sharpe, sortino) tuple, or (None, None) if insufficient data
    """
    if not isinstance(equity_curve, list) or not equity_curve or starting_balance <= 0:
        return None, None

    # Sort by time and extract balances
    sorted_curve = sorted(equity_curve, key=lambda x: _safe_float(x.get("time", 0), 0))
    if len(sorted_curve) < 2:
        return None, None

    # Calculate daily returns from equity curve
    # Group by day to get one return per day
    daily_values: dict = {}
    for point in sorted_curve:
        ts_ms = _safe_float(point.get("time", 0), 0)
        if ts_ms <= 0:
            continue
        balance = _safe_float(point.get("balance", 0), 0)
        if balance <= 0:
            continue
        # Convert ms timestamp to date
        try:
            day = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date()
        except (TypeError, ValueError):
            continue
        # Use the last balance value for each day
        daily_values[day] = balance

    if len(daily_values) < 2:
        return None, None

    # Sort days and calculate returns
    sorted_days = sorted(daily_values.keys())
    returns = []
    prev_balance = starting_balance
    for day in sorted_days:
        balance = daily_values[day]
        if prev_balance > 0:
            ret = (balance - prev_balance) / prev_balance
            returns.append(ret)
        prev_balance = balance

    if len(returns) < 2:
        return None, None

    # Calculate Sharpe and Sortino
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    std = math.sqrt(variance)
    downside = [r for r in returns if r < 0]
    down_dev = (
        math.sqrt(sum(r * r for r in downside) / len(returns)) if downside else 0.0
    )
    sharpe = (mean / std * math.sqrt(365)) if std > 0 else 0.0
    sortino = (mean / down_dev * math.sqrt(365)) if down_dev > 0 else 0.0
    return float(sharpe), float(sortino)


def _merge_wallet_equity_curves(long_curve: list, short_curve: list) -> list:
    """Merge wallet equity curves from long and short legs for hedge mode.

    按并集时间轴对齐：每个时间点取两腿各自最近一次采样值（前值填充），
    时间轴从两腿最早时间开始；某一腿尚未开始时按其首个采样值回填，
    避免同时间求和导致时间戳不一致时整段缺失一条腿。

    Args:
        long_curve: Equity curve from long leg [{time, balance}]
        short_curve: Equity curve from short leg [{time, balance}]

    Returns:
        Merged equity curve [{time, balance}] with combined balances
    """
    if not isinstance(long_curve, list):
        long_curve = []
    if not isinstance(short_curve, list):
        short_curve = []

    def _normalized(curve: list) -> list[tuple[float, float]]:
        points: dict[float, float] = {}
        for point in curve:
            if not isinstance(point, dict):
                continue
            ts = _safe_float(point.get("time", 0), 0)
            balance = _safe_float(point.get("balance", 0), 0)
            if ts > 0 and math.isfinite(balance):
                points[ts] = balance
        return sorted(points.items())

    long_points = _normalized(long_curve)
    short_points = _normalized(short_curve)
    if not long_points and not short_points:
        return []
    if not long_points:
        return [{"time": ts, "balance": round(b, 4)} for ts, b in short_points]
    if not short_points:
        return [{"time": ts, "balance": round(b, 4)} for ts, b in long_points]

    timestamps = sorted({ts for ts, _ in long_points} | {ts for ts, _ in short_points})
    start_ts = timestamps[0]

    def _aligned(points: list[tuple[float, float]]) -> list[float]:
        values: list[float] = []
        idx = 0
        current = points[0][1]
        for ts in timestamps:
            while idx < len(points) and points[idx][0] <= ts:
                current = points[idx][1]
                idx += 1
            # ts 落在首点之前时，回填首个采样值
            values.append(current)
        return values

    long_values = _aligned(long_points)
    short_values = _aligned(short_points)
    return [
        {"time": ts, "balance": round(lv + sv, 4)}
        for ts, lv, sv in zip(timestamps, long_values, short_values)
    ]


def _parse_summary(data: dict) -> dict:
    """
    把 freqtrade backtest-result-*.json 解析成前端统一结构。

    freqtrade 2026.x 结构：
      data["strategy"]["<策略名>"] = { ...所有指标... }
      data["strategy_comparison"] = [ {...} ]
      data["strategy"]["<策略名>"]["trades"] = [ ... ]
      data["strategy"]["<策略名>"]["exit_reason_summary"] = [ {key, trades, ...}, ... ]
    """
    if not isinstance(data, dict):
        data = {}

    # ── 1. 取出真实策略对象（兼容新旧两种结构）──
    strategy = _extract_strategy_payload(data)

    # ── 2. trades 从 strategy 里取（新版）或 data 里取（旧版）──
    trades = strategy.get("trades") or data.get("trades") or []

    # ── 3. 按 pair 聚合 ──
    pair_stats = []
    pair_map = {}

    for t in trades:
        pair = t.get("pair", "UNKNOWN")
        profit_ratio = _safe_float(t.get("profit_ratio"))
        profit_abs = _safe_float(t.get("profit_abs"))
        duration = _safe_float(t.get("trade_duration"), 0.0)

        if pair not in pair_map:
            pair_map[pair] = {
                "pair": pair,
                "trades": 0,
                "total_profit_pct": 0.0,
                "total_profit_usdt": 0.0,
                "total_duration_min": 0.0,
                "wins": 0,
                "losses": 0,
            }

        s = pair_map[pair]
        s["trades"] += 1
        s["total_profit_pct"] += profit_ratio * 100
        s["total_profit_usdt"] += profit_abs
        s["total_duration_min"] += duration
        if profit_abs > 0:
            s["wins"] += 1
        elif profit_abs < 0:
            s["losses"] += 1

    for s in pair_map.values():
        n = s["trades"]
        s["avg_profit_pct"] = round(s["total_profit_pct"] / n, 2) if n else 0
        s["avg_duration_min"] = round(s["total_duration_min"] / n, 1) if n else 0
        s["win_rate"] = round(s["wins"] / n * 100, 1) if n else 0
        s["total_profit_pct"] = round(s["total_profit_pct"], 2)
        s["total_profit_usdt"] = round(s["total_profit_usdt"], 2)
        pair_stats.append(s)

    # ── 4. summary：优先从 strategy 里取（新版），fallback 到 data ──
    def _pick(*keys, src=None, default=None):
        """从 strategy 里按顺序找第一个非 None 的 key"""
        src = src if src is not None else strategy
        for k in keys:
            if k in src and src[k] is not None:
                return src[k]
        return default

    total_trades = _safe_int(_pick("total_trades", default=data.get("total_trades")), 0)

    wallet = strategy.get("wallet_stats") if isinstance(strategy.get("wallet_stats"), dict) else {}

    def _wallet_value(key):
        """Return a wallet/equity-curve metric if present, else None."""
        if key in wallet and wallet.get(key) is not None:
            return _safe_float(wallet.get(key), 0.0)
        return None

    winrate_raw = _safe_float(_pick("winrate", "win_rate"), 0.0)
    # freqtrade stores winrate as a ratio in [0, 1]; tolerate old files that stored percent.
    win_rate = winrate_raw * 100.0 if winrate_raw <= 1 else winrate_raw

    # Prefer the wallet (mark-to-market) drawdown: freqtrade now captures
    # unrealized PnL of open futures trades into the wallet curve, so
    # wallet_stats.max_drawdown_account includes floating losses.
    # Fall back to the trade-based realized drawdown for older result files.
    wallet_dd = _wallet_value("max_drawdown_account")
    if wallet_dd is not None:
        max_drawdown = wallet_dd * 100.0
    else:
        # Relative account drawdown is bounded by 1, so this also tolerates old percent values.
        dd_raw = _safe_float(_pick("max_drawdown_account", "max_drawdown"), 0.0)
        max_drawdown = dd_raw * 100.0 if dd_raw <= 1 else dd_raw

    starting_balance_value = _safe_float(
        _pick("starting_balance", default=data.get("starting_balance")), 0.0
    )
    final_balance_value = _safe_float(
        _pick("final_balance", default=data.get("final_balance")), 0.0
    )
    start_value = _pick("backtest_start", default=data.get("backtest_start"))
    end_value = _pick("backtest_end", default=data.get("backtest_end"))

    # freqtrade stores cagr as a ratio and it can legitimately exceed 1 (annualized > 100%).
    # Never use a "<=1 means already percent" heuristic here - always convert to percent.
    cagr_field = _pick("cagr")
    if cagr_field is not None:
        cagr = _safe_float(cagr_field, 0.0) * 100.0
    else:
        # Fallback for older result files: recompute from balances and backtest duration.
        cagr_days = _safe_int(_pick("backtest_days"), 0)
        if cagr_days <= 0 and start_value and end_value:
            try:
                cagr_days = max(1, (
                    datetime.fromisoformat(str(end_value))
                    - datetime.fromisoformat(str(start_value))
                ).days)
            except (TypeError, ValueError):
                cagr_days = 0
        if cagr_days > 0 and starting_balance_value > 0 and final_balance_value >= 0:
            cagr = (
                (final_balance_value / starting_balance_value)
                ** (365.0 / cagr_days) - 1.0
            ) * 100.0
        else:
            cagr = 0.0

    # Standard Calmar ratio = annualized return / max drawdown.
    calmar = (cagr / max_drawdown) if max_drawdown > 0 else 0.0

    # Use the wallet equity curve for Sharpe/Sortino only when it reconciles with the
    # official final balance. Otherwise fall back to the realized daily equity curve.
    wallet_end = _wallet_value("end_balance")
    wallet_reconciled = bool(
        wallet_end is not None
        and starting_balance_value > 0
        and abs(wallet_end - final_balance_value)
        <= max(1.0, abs(final_balance_value) * 0.01)
    )
    daily_sharpe, daily_sortino = _daily_trade_ratios(
        trades, starting_balance_value, start_value, end_value
    )

    # Realized-only Sharpe/Sortino (based on closed trades, no floating PnL)
    sharpe_realized = daily_sharpe
    sortino_realized = daily_sortino

    # Mark-to-market Sharpe/Sortino (based on wallet curve, includes floating PnL)
    sharpe_value = None
    sortino_value = None
    if wallet_reconciled:
        ws_sharpe = _wallet_value("sharpe")
        ws_sortino = _wallet_value("sortino")
        if ws_sharpe is not None and ws_sharpe != -100.0:
            sharpe_value = ws_sharpe
        if ws_sortino is not None and ws_sortino != -100.0:
            sortino_value = ws_sortino
    if sharpe_value is None and daily_sharpe is not None:
        sharpe_value = daily_sharpe
    if sortino_value is None and daily_sortino is not None:
        sortino_value = daily_sortino
    if sharpe_value is None:
        sharpe_value = _safe_float(_pick("sharpe", default=data.get("sharpe")), 0.0)
    if sortino_value is None:
        sortino_value = _safe_float(_pick("sortino", default=data.get("sortino")), 0.0)
    # freqtrade's -100.0 sentinel means "undefined / insufficient data".
    if sharpe_value == -100.0:
        sharpe_value = 0.0
    if sortino_value == -100.0:
        sortino_value = 0.0

    # profit_total 是比率（0~1），要 *100 变百分数
    profit_total_ratio = _safe_float(_pick("profit_total"), 0.0)
    total_profit_pct = profit_total_ratio * 100

    # 绝对盈亏：profit_total_abs（新版叫法）或 absolute_profit（旧版）
    absolute_profit = _safe_float(_pick("profit_total_abs", "absolute_profit"), 0.0)

    profit_factor_value = _safe_float(
        _pick("profit_factor", default=data.get("profit_factor")), 0.0
    )
    summary_wins = _safe_int(_pick("wins"), 0)
    summary_losses = _safe_int(_pick("losses"), 0)
    profit_factor_infinite = bool(
        profit_factor_value == 0.0 and summary_losses == 0 and summary_wins > 0
    )

    summary = {
        "backtest_start": _pick("backtest_start", default=data.get("backtest_start")),
        "backtest_end": _pick("backtest_end", default=data.get("backtest_end")),
        "starting_balance": starting_balance_value,
        "final_balance": final_balance_value,
        "absolute_profit": absolute_profit,
        "total_profit_pct": round(total_profit_pct, 2),
        "total_trades": total_trades,
        "max_open_trades": _safe_int(_pick("max_open_trades", default=data.get("max_open_trades")), 0),
        "win_rate": round(win_rate, 2),
        "profit_factor": profit_factor_value,
        "profit_factor_infinite": profit_factor_infinite,
        "sharpe": sharpe_value,
        "sortino": sortino_value,
        "sharpe_realized": sharpe_realized,
        "sortino_realized": sortino_realized,
        "calmar": round(calmar, 2),
        "cagr": round(cagr, 2),
        "max_drawdown": round(max_drawdown, 2),
        "best_pair": _first_not_none(_pick("best_pair"), data.get("best_pair")),
        "worst_pair": _first_not_none(_pick("worst_pair"), data.get("worst_pair")),
        "best_trade_pct": _safe_float(_pick("best_trade", default=data.get("best_trade")), 0.0),
        "worst_trade_pct": _safe_float(_pick("worst_trade", default=data.get("worst_trade")), 0.0),
    }

    # best_pair / worst_pair 在新版是 dict，需要取 key
    if isinstance(summary["best_pair"], dict):
        summary["best_pair"] = summary["best_pair"].get("key")
    if isinstance(summary["worst_pair"], dict):
        summary["worst_pair"] = summary["worst_pair"].get("key")

    # ── 5. 退出原因统计 ──
    # 新版：strategy["exit_reason_summary"] 是 list[{key, trades, profit_total_abs, ...}]
    exit_reasons = []
    ers_raw = strategy.get("exit_reason_summary") or data.get("exit_reason_summary")

    if isinstance(ers_raw, list):
        for st in ers_raw:
            if not isinstance(st, dict):
                continue
            key = st.get("key")
            if not key or key == "TOTAL":
                continue
            trades_n = _safe_int(st.get("trades"), 0)
            wins = _safe_int(st.get("wins"), 0)
            losses = _safe_int(st.get("losses"), 0)
            exit_reasons.append({
                "reason": key,
                "exits": trades_n,
                "avg_profit_pct": round(_safe_float(st.get("profit_mean_pct"), 0.0), 2),
                "total_profit_usdt": round(_safe_float(st.get("profit_total_abs"), 0.0), 2),
                "total_profit_pct": round(_safe_float(st.get("profit_total_pct"), 0.0), 2),
                "avg_duration": st.get("duration_avg", ""),
                "wins": wins,
                "losses": losses,
                "win_rate": round(wins / trades_n * 100, 1) if trades_n else 0.0,
            })
    elif isinstance(ers_raw, dict):
        # 兼容旧版 dict 结构
        for reason, st in ers_raw.items():
            if not isinstance(st, dict):
                continue
            wins = _safe_int(st.get("wins"), 0)
            losses = _safe_int(st.get("losses"), 0)
            draws = _safe_int(st.get("draws"), 0)
            total = wins + losses + draws
            exit_reasons.append({
                "reason": reason,
                "exits": total,
                "avg_profit_pct": _safe_float(st.get("avg_profit"), 0.0) * 100,
                "total_profit_usdt": _safe_float(st.get("total_profit"), 0.0),
                "total_profit_pct": _safe_float(st.get("profit_pct"), 0.0),
                "avg_duration": st.get("avg_duration", ""),
                "wins": wins,
                "losses": losses,
                "win_rate": round(wins / total * 100, 1) if total else 0.0,
            })

    return {
        "summary": summary,
        "pairs": pair_stats,
        "exit_reasons": exit_reasons,
        "trades": trades,
    }


# ══════════════════════════════════════════════════════════════
# ★ 回测 TXT 报告
# ══════════════════════════════════════════════════════════════
def _report_number(value, digits: int = 4) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "是" if value else "否"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number != number or number in (float("inf"), float("-inf")):
        return "N/A"
    return f"{number:,.{digits}f}"


def _report_optional_number(value, digits: int = 4) -> str:
    if value is None or value == "":
        return "-"
    return _report_number(value, digits)


def _report_signed_number(value, digits: int = 6) -> str:
    """带符号金额：正数加 ``+``（如资金费收取），负数保留 ``-``（如资金费支付）。"""
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return _report_number(value, digits)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number != number or number in (float("inf"), float("-inf")):
        return "N/A"
    if number == 0:
        number = 0.0
    return f"{number:+,.{digits}f}"


def _report_fee_number(value, digits: int = 6) -> str:
    """手续费金额：统一以负数（``-``）显示成本。"""
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return _report_number(value, digits)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number != number or number in (float("inf"), float("-inf")):
        return "N/A"
    return f"-{abs(number):,.{digits}f}"


def _report_percent_value(value, digits: int = 2) -> str:
    """Format a value that is already expressed in percent."""
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value):.{digits}f}%"
    except (TypeError, ValueError):
        return str(value)


def _report_ratio_as_percent(value, digits: int = 2) -> str:
    """Format a freqtrade ratio field (0.019 -> 1.90%)."""
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return str(value)


def _report_price(value) -> str:
    if value is None or value == "":
        return "-"
    try:
        text = f"{float(value):.10f}".rstrip("0").rstrip(".")
        return text or "0"
    except (TypeError, ValueError):
        return str(value)


def _report_duration(minutes_value) -> str:
    try:
        minutes = float(minutes_value)
    except (TypeError, ValueError):
        return "-"
    if minutes != minutes or minutes in (float("inf"), float("-inf")):
        return "N/A"
    total_seconds = int(round(minutes * 60))
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    mins = (total_seconds % 3600) // 60
    secs = total_seconds % 60
    if days:
        return f"{days}天 {hours:02d}:{mins:02d}:{secs:02d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _report_trade_duration(trade: dict) -> str:
    start_ts = _safe_float(trade.get("open_timestamp"), None)
    end_ts = _safe_float(trade.get("close_timestamp"), None)
    if start_ts is not None and end_ts is not None and end_ts >= start_ts:
        return _report_duration((end_ts - start_ts) / 60000)
    return _report_duration(trade.get("trade_duration"))


def _report_timestamp_ms(value) -> str:
    try:
        return datetime.fromtimestamp(
            float(value) / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OSError, OverflowError):
        return "-"


def _report_bool_text(value) -> str:
    if value is None:
        return "-"
    return "是" if bool(value) else "否"


def _raw_group_row(row: dict, name_key: str = "key") -> dict:
    winrate = _safe_float(row.get("winrate"), None)
    win_rate = None
    if winrate is not None:
        # freqtrade stores winrate as a ratio in [0, 1]; tolerate old percent values.
        win_rate = winrate * 100.0 if winrate <= 1 else winrate
    wins = _safe_int(row.get("wins"), None)
    losses = _safe_int(row.get("losses"), None)
    win_text = None
    if wins is not None or losses is not None:
        win_text = f"{wins or 0}/{losses or 0}"
    profit_factor = _safe_float(row.get("profit_factor"), None)
    # freqtrade reports 0.0 when there are no losing trades, which really means
    # "infinite / undefined". Mark it so the report does not display a misleading 0.00.
    profit_factor_infinite = bool(
        profit_factor == 0.0
        and (losses or 0) == 0
        and (wins or 0) > 0
    )
    return {
        "name": row.get(name_key) or "-",
        "trades": _safe_int(row.get("trades"), 0),
        "avg_profit_pct": _safe_float(row.get("profit_mean_pct"), None),
        "total_profit_usdt": _safe_float(row.get("profit_total_abs"), None),
        "total_profit_pct": _safe_float(row.get("profit_total_pct"), None),
        "avg_duration": row.get("duration_avg") or "-",
        "win_rate": win_rate,
        "win_text": win_text,
        "profit_factor": profit_factor,
        "profit_factor_infinite": profit_factor_infinite,
    }


def _report_profit_factor(row: dict, digits: int = 2) -> str:
    if row.get("profit_factor_infinite"):
        return "∞"
    return _report_optional_number(row.get("profit_factor"), digits)


def _parsed_pair_row(row: dict) -> dict:
    trades_count = _safe_int(row.get("trades"), 0)
    avg_profit_pct = _safe_float(row.get("avg_profit_pct"), None)
    total_profit_pct = None
    if avg_profit_pct is not None:
        total_profit_pct = avg_profit_pct * trades_count
    return {
        "name": row.get("pair") or "-",
        "trades": trades_count,
        "avg_profit_pct": avg_profit_pct,
        "total_profit_usdt": _safe_float(row.get("total_profit_usdt"), None),
        "total_profit_pct": total_profit_pct,
        "avg_duration": row.get("avg_duration") or "-",
        "win_rate": _safe_float(row.get("win_rate"), None),
        "win_text": None,
        "profit_factor": None,
    }


def _normalized_pair_rows(strategy: dict, parsed: dict) -> list[dict]:
    raw_rows = strategy.get("results_per_pair")
    if isinstance(raw_rows, list) and raw_rows:
        return [
            _raw_group_row(row)
            for row in raw_rows
            if isinstance(row, dict)
            and str(row.get("key")) != "TOTAL"
            and _safe_int(row.get("trades"), 0) > 0
        ]
    return [
        _parsed_pair_row(row)
        for row in (parsed.get("pairs") or [])
        if isinstance(row, dict)
    ]


def _normalized_enter_tag_rows(strategy: dict) -> list[dict]:
    raw_rows = strategy.get("results_per_enter_tag")
    if not isinstance(raw_rows, list):
        return []
    return [
        _raw_group_row(row)
        for row in raw_rows
        if isinstance(row, dict)
        and str(row.get("key")) != "TOTAL"
        and _safe_int(row.get("trades"), 0) > 0
    ]


def _normalized_exit_rows(strategy: dict, parsed: dict) -> list[dict]:
    raw_rows = strategy.get("exit_reason_summary")
    if isinstance(raw_rows, list) and raw_rows:
        return [
            _raw_group_row(row)
            for row in raw_rows
            if isinstance(row, dict) and str(row.get("key")) != "TOTAL"
        ]
    rows = []
    for row in (parsed.get("exit_reasons") or []):
        if not isinstance(row, dict):
            continue
        wins = _safe_int(row.get("wins"), None)
        losses = _safe_int(row.get("losses"), None)
        win_text = None
        if wins is not None or losses is not None:
            win_text = f"{wins or 0}/{losses or 0}"
        rows.append({
            "name": row.get("reason") or "-",
            "trades": _safe_int(row.get("exits"), 0),
            "avg_profit_pct": _safe_float(row.get("avg_profit_pct"), None),
            "total_profit_usdt": _safe_float(row.get("total_profit_usdt"), None),
            "total_profit_pct": _safe_float(row.get("total_profit_pct"), None),
            "avg_duration": row.get("avg_duration") or "-",
            "win_rate": _safe_float(row.get("win_rate"), None),
            "win_text": win_text,
            "profit_factor": None,
        })
    return rows


def _normalized_left_open_rows(strategy: dict) -> list[dict]:
    raw_rows = strategy.get("left_open_trades")
    if not isinstance(raw_rows, list):
        return []
    return [
        _raw_group_row(row)
        for row in raw_rows
        if isinstance(row, dict) and str(row.get("key")) != "TOTAL"
    ]


def _append_group_stats(lines: list[str], title: str, rows: list[dict],
                        name_label: str = "名称") -> None:
    lines.extend(["", title, "-" * 72])
    if not rows:
        lines.append("无记录")
        return

    lines.append(
        f"{name_label} | 笔数 | 平均收益% | 总收益USDT | 总收益% | "
        "平均持仓 | 胜率 | 胜/负 | Profit Factor"
    )
    lines.append("-" * 110)
    for row in rows:
        lines.append(
            " | ".join([
                str(row.get("name") or "-"),
                _report_number(row.get("trades"), 0),
                _report_percent_value(row.get("avg_profit_pct"), 2),
                _report_optional_number(row.get("total_profit_usdt"), 2),
                _report_percent_value(row.get("total_profit_pct"), 2),
                str(row.get("avg_duration") or "-"),
                _report_percent_value(row.get("win_rate"), 1),
                str(row.get("win_text") or "-"),
                _report_profit_factor(row),
            ])
        )


def _append_overview(lines: list[str], parsed: dict, strategy: dict) -> None:
    summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {}
    lines.extend(["", "【核心指标（与页面一致）】", "-" * 72])
    items = [
        ("回测区间", f"{summary.get('backtest_start') or '-'} ~ {summary.get('backtest_end') or '-'}"),
        ("初始资金", f"{_report_number(summary.get('starting_balance'), 2)} USDT"),
        ("结束资金", f"{_report_number(summary.get('final_balance'), 2)} USDT"),
        ("绝对收益", f"{_report_number(summary.get('absolute_profit'), 2)} USDT"),
        ("总收益率", _report_percent_value(summary.get("total_profit_pct"), 2)),
        ("年化收益 CAGR", _report_percent_value(summary.get("cagr"), 2)),
        ("交易次数", _report_number(summary.get("total_trades"), 0)),
        ("胜率", _report_percent_value(summary.get("win_rate"), 2)),
        ("最大回撤（浮盈计算）", _report_percent_value(summary.get("max_drawdown"), 2)),
        ("Sharpe（浮盈计算）", _report_number(summary.get("sharpe"), 2)),
        ("Sharpe（实盈计算）", _report_number(summary.get("sharpe_realized"), 2)),
        ("Sortino（浮盈计算）", _report_number(summary.get("sortino"), 2)),
        ("Sortino（实盈计算）", _report_number(summary.get("sortino_realized"), 2)),
        ("Profit Factor", "∞" if summary.get("profit_factor_infinite") else _report_number(summary.get("profit_factor"), 2)),
        ("最佳交易对", summary.get("best_pair") or "-"),
        ("最差交易对", summary.get("worst_pair") or "-"),
    ]
    for label, value in items:
        lines.append(f"- {label}: {value}")

    if not strategy:
        return

    wallet = strategy.get("wallet_stats") if isinstance(strategy.get("wallet_stats"), dict) else {}
    win_count = _safe_int(strategy.get("wins"), 0)
    loss_count = _safe_int(strategy.get("losses"), 0)
    # freqtrade returns a default 100.0 expectancy ratio when there are no losing trades.
    expectancy_ratio_text = (
        "∞"
        if loss_count == 0 and win_count > 0
        else _report_number(strategy.get("expectancy_ratio"), 4)
    )
    # wallet_stats is mark-to-market (includes unrealized PnL); prefer it over
    # the strategy-level realized-only drawdown fields.
    max_drawdown_abs = wallet.get("max_drawdown_abs")
    if max_drawdown_abs is None:
        max_drawdown_abs = strategy.get("max_drawdown_abs")
    drawdown_start = wallet.get("drawdown_start") or strategy.get("drawdown_start")
    drawdown_end = wallet.get("drawdown_end") or strategy.get("drawdown_end")
    drawdown_duration = wallet.get("drawdown_duration") or strategy.get("drawdown_duration")
    if hasattr(drawdown_duration, "total_seconds"):
        drawdown_duration = _report_duration(drawdown_duration.total_seconds() / 60.0)

    strategy_trades = strategy.get("trades")
    total_fees = 0.0
    total_funding = 0.0
    if isinstance(strategy_trades, list):
        for t in strategy_trades:
            if not isinstance(t, dict):
                continue
            total_fees += _trade_orders_fee_usdt(t)
            total_funding += _safe_float(t.get("funding_fees"), 0.0)

    lines.extend(["", "【扩展指标（Freqtrade 原始结果）】", "-" * 72])
    extended_items = [
        ("总成交量", f"{_report_number(strategy.get('total_volume'), 2)} USDT"),
        ("累计手续费", f"{_report_fee_number(total_fees, 4)} USDT"),
        ("累计资金费", f"{_report_signed_number(total_funding, 6)} USDT"),
        ("多头交易数", _report_number(strategy.get("trade_count_long"), 0)),
        ("空头交易数", _report_number(strategy.get("trade_count_short"), 0)),
        ("平均每笔收益率", _report_ratio_as_percent(strategy.get("profit_mean"))),
        ("中位数每笔收益率", _report_ratio_as_percent(strategy.get("profit_median"))),
        ("期望值 Expectancy", f"{_report_number(strategy.get('expectancy'), 4)} USDT"),
        ("期望比率 Expectancy Ratio", expectancy_ratio_text),
        # Standard Calmar (annualized return / max drawdown) computed in the parser.
        ("Calmar", _report_number(summary.get("calmar"), 2)),
        ("SQN", _report_number(strategy.get("sqn"), 2)),
        ("最大回撤金额（浮盈计算）", f"{_report_number(max_drawdown_abs, 2)} USDT"),
    ]
    if wallet:
        extended_items.extend([
            ("钱包最高余额（含浮动盈亏）", f"{_report_number(wallet.get('high_balance'), 2)} USDT"),
            ("钱包最低余额（含浮动盈亏）", f"{_report_number(wallet.get('low_balance'), 2)} USDT"),
            ("回撤起止", f"{drawdown_start or '-'} ~ {drawdown_end or '-'}"),
            ("回撤持续时间", drawdown_duration or "-"),
        ])
    for label, value in extended_items:
        lines.append(f"- {label}: {value}")


def _order_fee_usdt(order: dict, trade: dict) -> float:
    """单笔订单手续费（USDT）。

    freqtrade 回测中 order.cost = 数量 × 价格 × (1 + 费率)，
    因此 单笔手续费 = cost - 数量 × safe_price；
    cost 缺失时退回用 trade 级 fee_open/fee_close 费率估算。
    """
    if not isinstance(order, dict):
        return 0.0
    amount = _safe_float(order.get("amount"), 0.0)
    price = _safe_float(order.get("safe_price"), 0.0)
    if amount <= 0 or price <= 0:
        return 0.0
    notional = amount * price
    cost = _safe_float(order.get("cost"), 0.0)
    fee = cost - notional if cost > 0 else None
    if fee is None or fee < -1e-9:
        rate = (
            _safe_float(trade.get("fee_open"), 0.0)
            if order.get("ft_is_entry")
            else _safe_float(trade.get("fee_close"), 0.0)
        )
        fee = notional * rate
    return max(0.0, fee)


def _trade_orders_fee_usdt(trade: dict) -> float:
    """按订单明细累计手续费（USDT）。"""
    orders = trade.get("orders")
    if not isinstance(orders, list):
        return 0.0
    return sum(_order_fee_usdt(order, trade) for order in orders)


def _trade_order_realized_pnls(trade: dict) -> list:
    """按加权均价法估算每笔订单的已实现盈亏（USDT，不含资金费）。

    返回与 orders 等长的列表：开仓单为 None，退出单为估算收益。
    各退出单收益之和 ≈ profit_abs - funding_fees - 剩余持仓浮盈，
    与 freqtrade 的逐笔口径可能有尾差，仅供明细参考。
    """
    orders = trade.get("orders")
    if not isinstance(orders, list) or not orders:
        return []
    sign = -1.0 if trade.get("is_short") else 1.0

    entries = [
        o for o in orders
        if isinstance(o, dict) and o.get("ft_is_entry")
    ]
    entry_qty = sum(_safe_float(o.get("amount"), 0.0) for o in entries)
    entry_fee = sum(_order_fee_usdt(o, trade) for o in entries)

    pos_qty = 0.0
    avg_price = 0.0
    results = [None] * len(orders)
    for i, order in enumerate(orders):
        if not isinstance(order, dict):
            continue
        amount = _safe_float(order.get("amount"), 0.0)
        price = _safe_float(order.get("safe_price"), 0.0)
        if amount <= 0 or price <= 0:
            continue
        if order.get("ft_is_entry"):
            new_qty = pos_qty + amount
            if new_qty > 0:
                avg_price = (avg_price * pos_qty + price * amount) / new_qty
            pos_qty = new_qty
            continue
        if pos_qty <= 0:
            results[i] = 0.0
            continue
        closed = min(amount, pos_qty)
        gross = sign * closed * (price - avg_price)
        exit_fee = _order_fee_usdt(order, trade)
        entry_fee_share = (
            entry_fee * (closed / entry_qty) if entry_qty > 0 else 0.0
        )
        results[i] = gross - exit_fee - entry_fee_share
        pos_qty -= closed
    return results


def _trade_true_margins(trade: dict):
    """从订单明细重算真实的初始保证金与峰值保证金（USDT）。

    - 初始保证金 = 首笔开仓单名义价值 / 杠杆；
    - 最大保证金 = 逐笔成交后净持仓名义价值（按该笔成交价盯市）/ 杠杆 的峰值，
      平仓会释放保证金，与 freqtrade 的 max_stake_amount（累计投入口径）不同。

    返回 (initial_margin, max_margin)；订单缺失或无法解析时对应项为 None。
    注意：峰值仅在订单成交时刻采样，成交间隔内的价格漂移不计入。
    """
    leverage = _safe_float(trade.get("leverage"), 1.0) or 1.0
    orders = trade.get("orders")
    if not isinstance(orders, list) or not orders:
        return None, None

    is_short = bool(trade.get("is_short"))
    entry_side = "sell" if is_short else "buy"

    def _sorted_key(order):
        ts = _safe_float(order.get("order_filled_timestamp"), 0.0)
        return ts if ts > 0 else float("inf")

    sorted_orders = sorted(
        (o for o in orders if isinstance(o, dict)),
        key=_sorted_key,
    )

    net_qty = 0.0
    initial_margin = None
    max_margin = 0.0
    for order in sorted_orders:
        amount = _safe_float(order.get("amount"), 0.0)
        price = _safe_float(order.get("safe_price"), 0.0)
        if amount <= 0 or price <= 0:
            continue
        is_entry = order.get("ft_is_entry")
        if is_entry is None:
            is_entry = str(order.get("ft_order_side") or "").lower() == entry_side
        net_qty += amount if is_entry else -amount
        margin = abs(net_qty) * price / leverage
        if is_entry and initial_margin is None:
            initial_margin = amount * price / leverage
        if margin > max_margin:
            max_margin = margin

    return initial_margin, (max_margin if max_margin > 0 else None)


def _append_trade_details(lines: list[str], trades: list) -> None:
    lines.extend(["", "【逐笔交易明细】", "-" * 72])
    if not trades:
        lines.append("无交易记录")
        return

    known_trade_keys = {
        "pair", "stake_amount", "max_stake_amount", "amount", "open_date",
        "close_date", "open_rate", "close_rate", "fee_open", "fee_close",
        "trade_duration", "profit_ratio", "profit_abs", "exit_reason",
        "initial_stop_loss_abs", "initial_stop_loss_ratio", "stop_loss_abs",
        "stop_loss_ratio", "min_rate", "max_rate", "is_open", "enter_tag",
        "leverage", "is_short", "open_timestamp", "close_timestamp", "orders",
        "funding_fees", "weekday", "hedge_side", "hedge_bot_id", "hedge_label",
    }
    known_order_keys = {
        "amount", "safe_price", "ft_order_side", "order_filled_timestamp",
        "ft_is_entry", "ft_order_tag", "cost",
    }

    for index, trade in enumerate(trades, 1):
        if not isinstance(trade, dict):
            continue
        direction = "空" if trade.get("is_short") else "多"
        status = "未平仓" if trade.get("is_open") else "已平仓"
        initial_margin, peak_margin = _trade_true_margins(trade)
        lines.extend([
            "",
            "=" * 72,
            f"交易 #{index}",
            "=" * 72,
            f"交易对: {trade.get('pair') or '-'}",
            f"方向: {direction} ({'SHORT' if trade.get('is_short') else 'LONG'})",
            *([f"对冲腿: {trade.get('hedge_label') or trade.get('hedge_side') or '-'}"] if trade.get("hedge_side") else []),
            f"状态: {status}",
            f"入场时间: {trade.get('open_date') or _report_timestamp_ms(trade.get('open_timestamp'))}",
            f"平仓时间: {trade.get('close_date') or _report_timestamp_ms(trade.get('close_timestamp'))}",
            f"持仓时长: {_report_trade_duration(trade)}",
            f"杠杆: {_report_number(trade.get('leverage'), 2)}x",
            f"入场标签: {trade.get('enter_tag') or '-'}",
            f"退出原因: {trade.get('exit_reason') or '-'}",
            f"开仓价: {_report_price(trade.get('open_rate'))}",
            f"平仓价: {_report_price(trade.get('close_rate'))}",
            f"成交数量: {_report_number(trade.get('amount'), 8)}",
            f"初始保证金: {_report_number(initial_margin if initial_margin is not None else trade.get('stake_amount'), 4)} USDT",
            f"最大保证金: {_report_number(peak_margin if peak_margin is not None else trade.get('max_stake_amount'), 4)} USDT",
            f"开仓手续费率: {_report_ratio_as_percent(trade.get('fee_open'), 4)}",
            f"平仓手续费率: {_report_ratio_as_percent(trade.get('fee_close'), 4)}",
            f"手续费合计: {_report_fee_number(_trade_orders_fee_usdt(trade), 6)} USDT",
            f"资金费: {_report_signed_number(trade.get('funding_fees'), 6)} USDT",
            f"收益率: {_report_ratio_as_percent(trade.get('profit_ratio'), 4)}",
            f"绝对收益: {_report_number(trade.get('profit_abs'), 4)} USDT",
            f"初始止损(绝对值/比例): {_report_number(trade.get('initial_stop_loss_abs'), 6)} / {_report_number(trade.get('initial_stop_loss_ratio'), 4)}",
            f"止损(绝对值/比例): {_report_number(trade.get('stop_loss_abs'), 6)} / {_report_number(trade.get('stop_loss_ratio'), 4)}",
            f"最低/最高价: {_report_price(trade.get('min_rate'))} / {_report_price(trade.get('max_rate'))}",
        ])

        extra_trade = {
            key: value
            for key, value in trade.items()
            if key not in known_trade_keys and value is not None
        }
        if extra_trade:
            lines.append(
                "其他字段: " + json.dumps(extra_trade, ensure_ascii=False, default=str)
            )

        orders = trade.get("orders")
        if isinstance(orders, list) and orders:
            order_pnls = _trade_order_realized_pnls(trade)
            lines.append(f"订单明细（共 {len(orders)} 笔）:")
            if any(p is not None for p in order_pnls):
                lines.append("  （退出单「收益」为按加权均价估算的已实现盈亏，不含资金费）")
            for order_index, order in enumerate(orders, 1):
                if not isinstance(order, dict):
                    continue
                side_text = {"buy": "买入", "sell": "卖出"}.get(
                    str(order.get("ft_order_side") or "").lower(),
                    str(order.get("ft_order_side") or "-"),
                )
                kind_text = "开仓单" if order.get("ft_is_entry") else "退出单"
                pnl_text = ""
                if order_index - 1 < len(order_pnls) and order_pnls[order_index - 1] is not None:
                    pnl_text = f" | 收益={_report_number(order_pnls[order_index - 1], 4)} USDT"
                lines.append(
                    f"  #{order_index} | {_report_timestamp_ms(order.get('order_filled_timestamp'))} | "
                    f"{side_text} | {kind_text} | 标签={order.get('ft_order_tag') or '-'} | "
                    f"价格={_report_price(order.get('safe_price'))} | "
                    f"数量={_report_number(order.get('amount'), 8)} | "
                    f"成本={_report_number(order.get('cost'), 4)} USDT{pnl_text}"
                )
                extra_order = {
                    key: value
                    for key, value in order.items()
                    if key not in known_order_keys and value is not None
                }
                if extra_order:
                    lines.append(
                        "      其他字段: "
                        + json.dumps(extra_order, ensure_ascii=False, default=str)
                    )
        else:
            lines.append("订单明细: 无")


_CFG_MISSING = object()
_GRID_KEY_HINTS = {
    "grid_count", "max_open_grids", "spacing_algo", "grid_mode",
    "tp_per_grid_pct", "start_mode", "smart_range_mode", "lower_price",
    "upper_price", "dynamic_step_enable", "add_size_decay_enable",
    "add_cooldown_minutes", "pair_margin_limit_enable",
    "total_margin_limit_enable", "elastic_slots", "pair_tp_enabled",
    "time_stop", "stop_below_lower", "stop_above_upper",
    "restart_after_all_tp", "adaptive_range_enable", "trailing_up",
    "trailing_down", "dynamic_amount_enable", "trend_filter",
    "scanner_volume_top_n", "scanner_mcap_top_n", "scanner_target_long",
    "scanner_target_short", "scanner_accumulate", "scanner_optimal_min_score",
    "scanner_per_round_batch", "scanner_swap_min_score_gain",
    "scanner_evict_stale_rounds", "scanner_evict_hysteresis",
    "dynamic_whitelist", "dynamic_whitelist_interval_hours",
    "hedge_joint_switch", "hedge_tp_switch",
    "hedge_pair_tp_enabled", "hedge_pair_tp_mode", "hedge_pair_tp_ratio",
    "hedge_pair_tp_amount", "hedge_pair_tp_switch",
    "hedge_portfolio_tp_enabled", "hedge_portfolio_tp_mode",
    "hedge_portfolio_tp_ratio", "hedge_portfolio_tp_amount",
    "hedge_portfolio_tp_switch",
}


def _cfg_get(mapping, path: str, default=_CFG_MISSING):
    cur = mapping
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def _cfg_bool_text(value) -> str:
    if value is _CFG_MISSING or value is None:
        return "-"
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return "启用"
        if low in ("0", "false", "no", "off", ""):
            return "未启用"
    return "启用" if bool(value) else "未启用"


def _cfg_num(value, digits: int = 4) -> str:
    if value is _CFG_MISSING or value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "启用" if value else "未启用"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return str(value)
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.{digits}f}".rstrip("0").rstrip(".") or "0"


def _cfg_value(value) -> str:
    if value is _CFG_MISSING or value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "启用" if value else "未启用"
    if isinstance(value, (int, float)):
        return _cfg_num(value)
    if isinstance(value, (list, tuple)):
        items = [_cfg_value(item) for item in value]
        return ", ".join(item for item in items if item != "-") or "-"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return str(value)


def _cfg_pct(value) -> str:
    if value is _CFG_MISSING or value is None or value == "":
        return "-"
    return f"{_cfg_num(value)}%"


def _cfg_switch_with_value(grid, enable_key: str, value_key: str, suffix: str = "") -> str:
    enabled = _cfg_get(grid, enable_key)
    if enabled is _CFG_MISSING:
        return "-"
    text = _cfg_bool_text(enabled)
    if bool(enabled):
        value = _cfg_get(grid, value_key)
        if value is not _CFG_MISSING and value is not None and value != "":
            text += f" ({_cfg_num(value)}{suffix})"
    return text


def _cfg_extract_grid(value) -> dict:
    if not isinstance(value, dict):
        return {}
    if isinstance(value.get("grid"), dict):
        return value["grid"]
    inner = value.get("config")
    if isinstance(inner, dict) and isinstance(inner.get("grid"), dict):
        return inner["grid"]
    grid_config = value.get("gridConfig")
    if isinstance(grid_config, dict):
        if isinstance(grid_config.get("grid"), dict):
            return grid_config["grid"]
        return grid_config
    return value


def _cfg_extract_params(config: dict, side: str | None = None) -> dict:
    custom = (config or {}).get("custom_params") if isinstance(config, dict) else {}
    if not isinstance(custom, dict):
        return {}
    if isinstance(custom.get("config"), dict):
        return custom["config"]
    if side and isinstance(custom.get(side), dict):
        return custom[side]
    for key in ("longConfig", "shortConfig", "gridConfig", "grid"):
        if isinstance(custom.get(key), dict):
            return custom[key]
    return {}


def _cfg_effective_params_by_side(config: dict, mode: str, side: str | None = None) -> dict:
    custom = (config or {}).get("custom_params") if isinstance(config, dict) else {}
    if not isinstance(custom, dict):
        custom = {}
    if mode == "hedge":
        result = {}
        for leg in custom.get("hedge_legs") or []:
            if not isinstance(leg, dict):
                continue
            leg_side = str(leg.get("side") or "").lower()
            leg_custom = leg.get("custom_params") if isinstance(leg.get("custom_params"), dict) else {}
            params = {}
            if isinstance(leg_custom.get("config"), dict):
                params = leg_custom["config"]
            else:
                for key in ("gridConfig", "grid", "longConfig", "shortConfig"):
                    if isinstance(leg_custom.get(key), dict):
                        params = leg_custom[key]
                        break
            result[leg_side] = params
        return result
    return {"__single__": _cfg_extract_params(config, side)}


def _cfg_effective_top_by_side(config: dict, mode: str) -> dict:
    if mode != "hedge":
        return {}
    custom = (config or {}).get("custom_params") if isinstance(config, dict) else {}
    if not isinstance(custom, dict):
        return {}
    result = {}
    for leg in custom.get("hedge_legs") or []:
        if not isinstance(leg, dict):
            continue
        leg_side = str(leg.get("side") or "").lower()
        top = leg.get("config") or leg.get("top_level") or {}
        result[leg_side] = top if isinstance(top, dict) else {}
    return result


def _cfg_looks_like_grid(grid: dict) -> bool:
    return isinstance(grid, dict) and any(key in grid for key in _GRID_KEY_HINTS)


def _cfg_grid_rows(configured_grid: dict, effective_grid: dict) -> list[dict]:
    def row(label: str, getter):
        return {
            "label": label,
            "configured": getter(configured_grid if isinstance(configured_grid, dict) else {}),
            "effective": getter(effective_grid if isinstance(effective_grid, dict) else {}),
            "note": "",
        }

    def bounds(grid):
        if not grid:
            return "-"
        lower = _cfg_get(grid, "lower_price")
        upper = _cfg_get(grid, "upper_price")
        try:
            valid = float(lower) > 0 and float(upper) > 0
        except (TypeError, ValueError):
            valid = False
        if valid:
            return f"{_cfg_num(lower)} ~ {_cfg_num(upper)}"
        return "扫描器决定"

    def pair_tp(grid):
        enabled = _cfg_get(grid, "pair_tp_enabled")
        if enabled is _CFG_MISSING:
            return "-"
        text = _cfg_bool_text(enabled)
        if bool(enabled):
            mode = str(_cfg_get(grid, "pair_tp_mode", "ratio") or "ratio").lower()
            if mode == "amount":
                text += f" (金额 {_cfg_num(_cfg_get(grid, 'pair_tp_amount'))} USDT)"
            else:
                text += f" (比例 {_cfg_pct(_cfg_get(grid, 'pair_tp_ratio'))})"
        return text

    def trailing(grid):
        up = _cfg_get(grid, "trailing_up")
        down = _cfg_get(grid, "trailing_down")
        if up is _CFG_MISSING and down is _CFG_MISSING:
            return "-"
        return f"上 {_cfg_bool_text(up)} / 下 {_cfg_bool_text(down)}"

    def range_stops(grid):
        below = _cfg_get(grid, "stop_below_lower")
        above = _cfg_get(grid, "stop_above_upper")
        if below is _CFG_MISSING and above is _CFG_MISSING:
            return "-"
        return f"下沿 {_cfg_bool_text(below)} / 上沿 {_cfg_bool_text(above)}"

    def scanner_top_n(grid):
        volume = _cfg_get(grid, "scanner_volume_top_n")
        mcap = _cfg_get(grid, "scanner_mcap_top_n")
        if volume is _CFG_MISSING and mcap is _CFG_MISSING:
            return "-"
        return f"成交量 {_cfg_value(volume)} / 市值 {_cfg_value(mcap)}"

    def scanner_targets(grid):
        long_target = _cfg_get(grid, "scanner_target_long")
        short_target = _cfg_get(grid, "scanner_target_short")
        if long_target is _CFG_MISSING and short_target is _CFG_MISSING:
            return "-"
        return f"多 {_cfg_value(long_target)} / 空 {_cfg_value(short_target)}"

    def minutes(grid):
        value = _cfg_get(grid, "add_cooldown_minutes")
        return "-" if value is _CFG_MISSING or value is None or value == "" else f"{_cfg_num(value)} 分钟"

    def optimal_score(grid):
        if isinstance(grid, dict) and bool(grid.get("hedge_mode")):
            value = grid.get("hedge_optimal_min_score")
            if value is None:
                value = grid.get("scanner_optimal_min_score")
            return _cfg_value(value)
        return _cfg_value(_cfg_get(grid, "scanner_optimal_min_score"))

    def _tp_text(grid, prefix, label):
        if not isinstance(grid, dict) or grid.get(f"{prefix}_enabled") is None:
            return "-"
        if not grid.get(f"{prefix}_enabled"):
            return "未启用"
        mode = str(grid.get(f"{prefix}_mode") or "ratio").lower()
        if mode == "ratio":
            return f"启用（{_cfg_num(grid.get(f'{prefix}_ratio'))}%）"
        return f"启用（{_cfg_num(grid.get(f'{prefix}_amount'))} USDT）"

    def hedge_pair_tp(grid):
        return _tp_text(grid, "hedge_pair_tp", "单币对冲止盈")

    def hedge_portfolio_tp(grid):
        return _tp_text(grid, "hedge_portfolio_tp", "对冲组合止盈")

    def hedge_portfolio_sl(grid):
        if not isinstance(grid, dict) or grid.get("hedge_portfolio_sl_enabled") is None:
            return "-"
        if not grid.get("hedge_portfolio_sl_enabled"):
            return "未启用"
        mode = str(grid.get("hedge_portfolio_sl_mode") or "ratio").lower()
        if mode == "ratio":
            return f"启用（{_cfg_num(grid.get('hedge_portfolio_sl_ratio'))}%）"
        return f"启用（{_cfg_num(grid.get('hedge_portfolio_sl_amount'))} USDT）"

    def hedge_leg_guard(grid, key, unit=""):
        if not isinstance(grid, dict) or grid.get(key) is None:
            return "-"
        try:
            num = float(grid.get(key))
        except (TypeError, ValueError):
            return _cfg_num(grid.get(key))
        if not math.isfinite(num):
            return _cfg_num(grid.get(key))
        return f"{_cfg_num(num)}{unit}" if num > 0 else "关闭"

    return [
        row("网格数量", lambda g: _cfg_value(_cfg_get(g, "grid_count"))),
        row("最大持仓网格", lambda g: _cfg_value(_cfg_get(g, "max_open_grids"))),
        row("间距算法", lambda g: _cfg_value(_cfg_get(g, "spacing_algo"))),
        row("网格模式", lambda g: _cfg_value(_cfg_get(g, "grid_mode"))),
        row("每格止盈", lambda g: _cfg_pct(_cfg_get(g, "tp_per_grid_pct"))),
        row("启动模式", lambda g: _cfg_value(_cfg_get(g, "start_mode"))),
        row("区间策略", lambda g: _cfg_value(_cfg_get(g, "smart_range_mode"))),
        row("网格区间", bounds),
        row("动态加仓步长", lambda g: _cfg_switch_with_value(g, "dynamic_step_enable", "dynamic_step_factor")),
        row("加仓金额衰减", lambda g: _cfg_switch_with_value(g, "add_size_decay_enable", "add_size_decay_factor")),
        row("加仓冷却", minutes),
        row("单交易对占用率", lambda g: _cfg_switch_with_value(g, "pair_margin_limit_enable", "pair_margin_ratio", "%")),
        row("全部持仓占用率", lambda g: _cfg_switch_with_value(g, "total_margin_limit_enable", "total_margin_ratio", "%")),
        row("弹性仓位", lambda g: _cfg_bool_text(_cfg_get(g, "elastic_slots.enable"))),
        row("单币止盈", pair_tp),
        row("超时释放", lambda g: _cfg_switch_with_value(g, "time_stop.enable", "time_stop.timeout_hours", "h")),
        row("区间止损", range_stops),
        row("平仓后入场", lambda g: _cfg_bool_text(_cfg_get(g, "restart_after_all_tp"))),
        row("自适应区间", lambda g: _cfg_bool_text(_cfg_get(g, "adaptive_range_enable"))),
        row("上下追踪", trailing),
        row("动态每格金额", lambda g: _cfg_bool_text(_cfg_get(g, "dynamic_amount_enable"))),
        row("趋势过滤", lambda g: _cfg_bool_text(_cfg_get(g, "trend_filter.enabled"))),
        row("扫描器 TopN", scanner_top_n),
        row("扫描目标数", scanner_targets),
        row("最优筛选", lambda g: _cfg_bool_text(_cfg_get(g, "scanner_accumulate"))),
        row("最优入选分", optimal_score),
        row("换币最小增益", lambda g: _cfg_value(_cfg_get(g, "scanner_swap_min_score_gain"))),
        row("未持仓淘汰轮数", lambda g: _cfg_value(_cfg_get(g, "scanner_evict_stale_rounds"))),
        row("滞回容差", lambda g: _cfg_value(_cfg_get(g, "scanner_evict_hysteresis"))),
        row("动态白名单", lambda g: _cfg_bool_text(_cfg_get(g, "dynamic_whitelist"))),
        row("定时刷新间隔(h)", lambda g: _cfg_value(_cfg_get(g, "dynamic_whitelist_interval_hours"))),
        row("单币对冲止盈", hedge_pair_tp),
        row("对冲组合止盈", hedge_portfolio_tp),
        row("对冲组合止损", hedge_portfolio_sl),
        row("止盈后换币", lambda g: _cfg_bool_text(
            g.get("hedge_tp_switch") if isinstance(g, dict) else None
        )),
        row("单腿浮亏止损(%)", lambda g: hedge_leg_guard(g, "hedge_leg_max_float_loss_ratio", "%")),
        row("单腿保证金上限(%)", lambda g: hedge_leg_guard(g, "hedge_leg_max_margin_ratio", "%")),
        row("逆势最长持有(h)", lambda g: hedge_leg_guard(g, "hedge_adverse_max_hold_hours", "h")),
        row("裸腿超时(分钟)", lambda g: hedge_leg_guard(g, "hedge_naked_leg_max_minutes", "min")),
        row("净敞口带", lambda g: hedge_leg_guard(g, "hedge_net_exposure_band")),
    ]


def _cfg_dca_rows(configured_params: dict, effective_params: dict) -> list[dict]:
    def ps(params):
        if not isinstance(params, dict):
            return {}
        pair_switch = params.get("pair_switch")
        return pair_switch if isinstance(pair_switch, dict) else params

    def row(label: str, getter):
        return {
            "label": label,
            "configured": getter(ps(configured_params)),
            "effective": getter(ps(effective_params)),
            "note": "",
        }

    def top_n(params):
        volume = _cfg_get(params, "scanner_volume_top_n")
        mcap = _cfg_get(params, "scanner_mcap_top_n")
        if volume is _CFG_MISSING and mcap is _CFG_MISSING:
            return "-"
        return f"成交量 {_cfg_value(volume)} / 市值 {_cfg_value(mcap)}"

    def targets(params):
        long_target = _cfg_get(params, "scanner_target_long")
        short_target = _cfg_get(params, "scanner_target_short")
        if long_target is _CFG_MISSING and short_target is _CFG_MISSING:
            return "-"
        return f"多 {_cfg_value(long_target)} / 空 {_cfg_value(short_target)}"

    return [
        row("交易对切换模式", lambda p: _cfg_value(_cfg_get(p, "mode"))),
        row("动态白名单", lambda p: _cfg_bool_text(_cfg_get(p, "dynamic_whitelist"))),
        row("定时刷新间隔(h)", lambda p: _cfg_value(_cfg_get(p, "dynamic_whitelist_interval_hours"))),
        row("扫描器 TopN", top_n),
        row("扫描目标数", targets),
        row("最优筛选", lambda p: _cfg_bool_text(_cfg_get(p, "scanner_accumulate"))),
        row("最优入选分", lambda p: _cfg_value(_cfg_get(p, "scanner_optimal_min_score"))),
        row("换币最小增益", lambda p: _cfg_value(_cfg_get(p, "scanner_swap_min_score_gain"))),
        row("未持仓淘汰轮数", lambda p: _cfg_value(_cfg_get(p, "scanner_evict_stale_rounds"))),
        row("滞回容差", lambda p: _cfg_value(_cfg_get(p, "scanner_evict_hysteresis"))),
    ]


def _cfg_bot_pairs_text(bot: dict) -> str:
    pairs = bot.get("pair") if isinstance(bot, dict) else []
    if isinstance(pairs, str):
        try:
            pairs = json.loads(pairs)
        except (TypeError, ValueError):
            pairs = []
    names = []
    for item in pairs or []:
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name:
            names.append(name)
    return ", ".join(names) if names else "-"


def _cfg_side_cn(side: str | None) -> str:
    return {"long": "多", "short": "空"}.get(str(side or "").lower(), str(side or ""))


def _build_strategy_config_summary(
    *,
    mode: str,
    strategy: str,
    side: str | None = None,
    legs: list[dict] | None = None,
    effective_config: dict | None = None,
    hedge: dict | None = None,
) -> dict:
    """Build a compact configured-vs-effective strategy config summary."""
    mode = "hedge" if str(mode).lower() == "hedge" else "single"
    legs = [leg for leg in (legs or []) if isinstance(leg, dict)]
    effective_config = effective_config if isinstance(effective_config, dict) else {}
    hedge = hedge if isinstance(hedge, dict) else {}
    custom = effective_config.get("custom_params") if isinstance(effective_config.get("custom_params"), dict) else {}
    combo = custom.get("hedge_combo") if isinstance(custom.get("hedge_combo"), dict) else {}

    def configured_join(getter) -> str:
        parts = []
        for leg in legs:
            value = getter(leg)
            if value is _CFG_MISSING or value is None or value == "":
                continue
            text = _cfg_value(value)
            if text == "-":
                continue
            if mode == "hedge":
                text = f"{_cfg_side_cn(leg.get('side'))} {text}"
            parts.append(text)
        return " / ".join(parts) if parts else "-"

    def bot_of(leg: dict) -> dict:
        return leg.get("bot") if isinstance(leg.get("bot"), dict) else {}

    def configured_capital() -> str:
        values = []
        for leg in legs:
            value = _safe_float(bot_of(leg).get("capital"), None)
            if value is not None:
                values.append(value)
        if not values:
            return "-"
        if mode == "hedge" and len(values) > 1:
            return " + ".join(_cfg_num(value) for value in values) + f" = {_cfg_num(sum(values))}"
        return _cfg_num(values[0])

    def configured_stake(leg: dict) -> str:
        grid = leg.get("configured_grid") if isinstance(leg.get("configured_grid"), dict) else {}
        amount_per_grid = _cfg_get(grid, "amount_per_grid")
        try:
            positive = float(amount_per_grid) > 0
        except (TypeError, ValueError):
            positive = False
        if positive:
            return _cfg_num(amount_per_grid)
        if grid:
            return "自动(资金/网格数)"
        return _cfg_value(bot_of(leg).get("stakeAmount"))

    def configured_pairs() -> str:
        parts = []
        for leg in legs:
            text = _cfg_bot_pairs_text(bot_of(leg))
            if text != "-":
                parts.append(f"{_cfg_side_cn(leg.get('side'))} {text}" if mode == "hedge" else text)
        return " / ".join(parts) if parts else "-"

    exchange = effective_config.get("exchange") if isinstance(effective_config.get("exchange"), dict) else {}
    whitelist = exchange.get("pair_whitelist") if isinstance(exchange.get("pair_whitelist"), list) else []
    scanner_active = bool(
        isinstance(custom.get("historical_scanner_universe"), list)
        or (mode == "hedge" and bool(hedge.get("switch_enabled")))
    )

    def effective_pairs() -> str:
        if not whitelist:
            return "-"
        if scanner_active or len(whitelist) > 3:
            return f"扫描器 {len(whitelist)} 个候选"
        return ", ".join(str(pair) for pair in whitelist)

    pairs_note = ""
    if mode == "hedge" and hedge.get("switch_enabled"):
        pairs_note = "换币模式使用扫描器候选，非固定单币"
    elif scanner_active:
        pairs_note = "扫描器模式"

    effective_top = _cfg_effective_top_by_side(effective_config, mode)
    has_leg_top = any(
        bool(effective_top.get(str(leg.get("side") or "").lower()))
        for leg in legs
    )

    def effective_join_top(key: str, fallback_key: str | None = None) -> str:
        fallback_key = fallback_key or key
        if mode != "hedge":
            return _cfg_value(effective_config.get(fallback_key))
        parts = []
        for leg in legs:
            leg_side = str(leg.get("side") or "").lower()
            top = effective_top.get(leg_side) or {}
            if key in top:
                parts.append(f"{_cfg_side_cn(leg_side)} {_cfg_value(top.get(key))}")
        if parts:
            return " / ".join(parts)
        return _cfg_value(effective_config.get(fallback_key))

    rows = [
        {
            "label": "交易模式",
            "configured": configured_join(lambda leg: bot_of(leg).get("tradingMode")),
            "effective": _cfg_value(effective_config.get("trading_mode")),
            "note": "",
        },
        {
            "label": "保证金模式",
            "configured": configured_join(lambda leg: bot_of(leg).get("marginMode")),
            "effective": _cfg_value(effective_config.get("margin_mode")),
            "note": "",
        },
        {
            "label": "初始资金/钱包",
            "configured": configured_capital(),
            "effective": _cfg_value(effective_config.get("dry_run_wallet")),
            "note": "两腿共享钱包合计" if mode == "hedge" else "",
        },
        {
            "label": "杠杆",
            "configured": configured_join(lambda leg: bot_of(leg).get("leverage")),
            "effective": effective_join_top("leverage"),
            "note": "",
        },
        {
            "label": "每格金额",
            "configured": configured_join(configured_stake),
            "effective": effective_join_top("stake_amount"),
            "note": "" if (mode != "hedge" or has_leg_top) else "合并配置取多腿顶层值",
        },
        {
            "label": "最大持仓数(全局)",
            "configured": configured_join(lambda leg: bot_of(leg).get("maxOpenTrades")),
            "effective": _cfg_value(effective_config.get("max_open_trades")),
            "note": "单腿按各自配置" if mode == "hedge" else "",
        },
        {
            "label": "position_stacking",
            "configured": "关（两腿独立）" if mode == "hedge" else "关（默认）",
            "effective": _cfg_bool_text(effective_config.get("position_stacking", False)),
            "note": "回测强制开启" if mode == "hedge" else "",
        },
        {
            "label": "交易对模式",
            "configured": configured_pairs(),
            "effective": effective_pairs(),
            "note": pairs_note,
        },
    ]

    if mode == "hedge":
        def _leg_grid_value(key, default=None):
            for leg in legs:
                grid = leg.get("configured_grid")
                if isinstance(grid, dict) and grid.get(key) is not None:
                    return grid.get(key)
            return default

        def _configured_tp_text(prefix):
            enabled = bool(_leg_grid_value(f"{prefix}_enabled", False))
            mode_val = str(_leg_grid_value(f"{prefix}_mode", "amount") or "amount").lower()
            if not enabled:
                return "关闭"
            if mode_val == "ratio":
                return f"开启（{_cfg_num(_leg_grid_value(f'{prefix}_ratio', 0))}%）"
            return f"开启（{_cfg_num(_leg_grid_value(f'{prefix}_amount', 0))} USDT）"

        def _effective_tp_text(prefix, enabled_fallback=None):
            enabled = combo.get(f"{prefix}_enabled", enabled_fallback)
            if not enabled:
                return "关闭"
            mode_val = str(combo.get(f"{prefix}_mode") or "amount").lower()
            if mode_val == "ratio":
                return f"开启（{_cfg_num(combo.get(f'{prefix}_ratio'))}%）"
            return f"开启（{_cfg_num(combo.get(f'{prefix}_amount'))} USDT）"

        configured_tp_switch = configured_join(
            lambda leg: (leg.get("configured_grid") or {}).get("hedge_tp_switch")
            if isinstance(leg.get("configured_grid"), dict) else None
        )
        rows.extend([
            {
                "label": "最大对冲对数",
                "configured": configured_join(lambda leg: bot_of(leg).get("maxOpenTrades")),
                "effective": _cfg_value(hedge.get("max_pairs")),
                "note": "两腿并集交易对数上限（= 每腿 maxOpenTrades）；每对含多/空两腿，资金按 N 对均摊",
            },
            {
                "label": "单币对冲止盈",
                "configured": _configured_tp_text("hedge_pair_tp"),
                "effective": _effective_tp_text("pair_tp", hedge.get("pair_tp_enabled")),
                "note": "同一交易对多空合并本轮净利；仅双腿同时持仓时触发",
            },
            {
                "label": "止盈后换币",
                "configured": configured_tp_switch,
                "effective": _cfg_bool_text(
                    combo.get(
                        "tp_switch",
                        hedge.get(
                            "tp_switch",
                            combo.get(
                                "pair_tp_switch",
                                hedge.get("pair_tp_switch"),
                            ),
                        ),
                    )
                ),
                "note": "单币/组合止盈达标平仓后是否轮换交易对（共用）",
            },
            {
                "label": "对冲组合止盈",
                "configured": _configured_tp_text("hedge_portfolio_tp"),
                "effective": _effective_tp_text(
                    "portfolio_tp", hedge.get("portfolio_tp_enabled")
                ),
                "note": "整组所有交易对合并本轮净利（多对下会全平，建议作兜底）",
            },
            {
                "label": "对冲组合止损",
                "configured": _configured_tp_text("hedge_portfolio_sl"),
                "effective": _effective_tp_text(
                    "portfolio_sl", hedge.get("portfolio_sl_enabled")
                ),
                "note": "整组本轮亏损达阈值 → 全平（尾部兜底，不换币）",
            },
            {
                "label": "裸腿超时(分钟)",
                "configured": _cfg_value(_leg_grid_value("hedge_naked_leg_max_minutes")),
                "effective": _cfg_value(
                    combo.get("naked_leg_max_minutes", hedge.get("naked_leg_max_minutes"))
                ),
                "note": "同一交易对仅单腿持仓超时 → 平掉裸腿（强制配对）",
            },
            {
                "label": "净敞口带",
                "configured": _cfg_value(_leg_grid_value("hedge_net_exposure_band")),
                "effective": _cfg_value(
                    combo.get("net_exposure_band", hedge.get("net_exposure_band"))
                ),
                "note": "超带禁止超重侧继续加仓（单腿状态敞口=1）",
            },
            {
                "label": "旧联合止盈目标 (USDT)",
                "configured": _cfg_value(hedge.get("target_profit")),
                "effective": _cfg_value(combo.get("target_profit", hedge.get("target_profit"))),
                "note": "旧外部 combo 目标（组合止盈金额兜底）",
            },
            {
                "label": "单币对冲止盈平仓",
                "configured": _cfg_bool_text(_leg_grid_value("hedge_pair_tp_enabled")),
                "effective": _cfg_bool_text(hedge.get("pair_tp_enabled")),
                "note": "仅双腿同时持仓且本轮净利达标时平该对",
            },
            {
                "label": "对冲组合止盈平仓",
                "configured": _cfg_bool_text(
                    _leg_grid_value("hedge_portfolio_tp_enabled")
                ),
                "effective": _cfg_bool_text(hedge.get("portfolio_tp_enabled")),
                "note": "整组本轮净利达标时全平",
            },
        ])

    groups = [{"key": "global", "title": "全局配置", "rows": rows}]
    effective_params = _cfg_effective_params_by_side(effective_config, mode, side)

    for index, leg in enumerate(legs):
        leg_side = str(leg.get("side") or ("long" if mode == "hedge" else side or "")).lower()
        params_key = leg_side if mode == "hedge" else "__single__"
        eff_params = effective_params.get(params_key)
        if not isinstance(eff_params, dict):
            eff_params = {}
        eff_grid = eff_params.get("grid") if isinstance(eff_params.get("grid"), dict) else eff_params
        configured_grid = leg.get("configured_grid")
        if not isinstance(configured_grid, dict):
            configured_grid = _cfg_extract_grid(bot_of(leg).get("gridConfig"))
        configured_params = leg.get("configured_params") if isinstance(leg.get("configured_params"), dict) else {}

        if _cfg_looks_like_grid(configured_grid) or _cfg_looks_like_grid(eff_grid):
            leg_rows = _cfg_grid_rows(configured_grid, eff_grid)
            title = "网格参数"
        else:
            leg_rows = _cfg_dca_rows(configured_params, eff_params)
            title = "策略参数"
        if mode == "hedge":
            label = str(leg.get("label") or leg_side or "leg")
            title = f"{_cfg_side_cn(leg_side)}腿 ({label}) {title}"
        groups.append({
            "key": f"leg_{leg_side}_{index}",
            "title": title,
            "rows": leg_rows,
        })

    return {"mode": mode, "strategy": strategy, "groups": groups}


def _format_strategy_config_lines(strategy_config) -> list[str]:
    """策略配置节：只显示实际生效的具体值（配置值已在回测结果/前端展示）。"""
    if not isinstance(strategy_config, dict):
        return []
    groups = strategy_config.get("groups")
    if not isinstance(groups, list) or not groups:
        return []
    lines = ["", "【策略配置】", "-" * 72]
    for group in groups:
        if not isinstance(group, dict):
            continue
        rows = group.get("rows")
        if not isinstance(rows, list) or not rows:
            continue
        lines.append(f"[{group.get('title') or '策略配置'}]")
        for row in rows:
            if not isinstance(row, dict):
                continue
            label = row.get("label") or "-"
            effective = row.get("effective") or "-"
            note = row.get("note") or ""
            line = f"- {label}: {effective}"
            if note:
                line += f"（{note}）"
            lines.append(line)
    return lines


def _build_backtest_report_text(job) -> str:
    parsed = job.result if isinstance(job.result, dict) else {}
    if not parsed:
        raise ValueError("回测结果为空")

    summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {}
    config = parsed.get("config") if isinstance(parsed.get("config"), dict) else {}
    result_file_name = parsed.get("result_file")

    raw_data = None
    strategy = {}
    if isinstance(result_file_name, str) and result_file_name:
        candidate = (
            FREQTRADE_DIR
            / "user_data"
            / "backtest_results"
            / Path(result_file_name).name
        )
        if candidate.is_file():
            raw_data = _read_backtest_result_json(candidate)
            if isinstance(raw_data, dict):
                strategy = _extract_strategy_payload(raw_data)

    parsed_trades = parsed.get("trades") if isinstance(parsed.get("trades"), list) else []
    raw_trades = strategy.get("trades") if isinstance(strategy, dict) else None
    trades = raw_trades if isinstance(raw_trades, list) else parsed_trades
    report_timerange = config.get("timerange") or (
        f"{summary.get('backtest_start') or '-'} ~ {summary.get('backtest_end') or '-'}"
    )

    lines = [
        "=" * 72,
        "Freqtrade 回测详细报告",
        "=" * 72,
        f"报告生成时间(UTC): {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}",
        f"机器人 ID: {job.bot_id}",
        f"回测任务 ID: {job.job_id}",
        f"回测方向: {config.get('side') or '-'}",
        f"策略: {config.get('strategy') or '-'}",
        f"K线周期: {config.get('timeframe') or '-'}",
        f"回测区间: {report_timerange}",
        f"结果文件: {Path(result_file_name).name if isinstance(result_file_name, str) and result_file_name else '-'}",
    ]

    hedge_meta = parsed.get("hedge") if isinstance(parsed.get("hedge"), dict) else {}
    if hedge_meta:
        switch_enabled = bool(
            hedge_meta.get("switch_enabled", hedge_meta.get("joint_switch"))
        )
        combo_close_enabled = bool(hedge_meta.get("combo_close_enabled"))
        pair_tp_enabled = bool(hedge_meta.get("pair_tp_enabled"))
        portfolio_tp_enabled = bool(hedge_meta.get("portfolio_tp_enabled"))
        portfolio_sl_enabled = bool(hedge_meta.get("portfolio_sl_enabled"))
        max_pairs = _report_number(hedge_meta.get("max_pairs"), 0)

        def _tp_desc(prefix, enabled_flag, label):
            if not enabled_flag:
                return f"{label}: 关闭"
            mode_val = str(hedge_meta.get(f"{prefix}_mode") or "amount").lower()
            if mode_val == "ratio":
                return (
                    f"{label}: 开启（"
                    f"{_report_number(hedge_meta.get(f'{prefix}_ratio'), 2)}%）"
                )
            return (
                f"{label}: 开启（"
                f"{_report_number(hedge_meta.get(f'{prefix}_amount'), 2)} USDT）"
            )

        if switch_enabled:
            mode_text = f"共享钱包多对双腿（最多 {max_pairs} 对）+ 两级止盈 + 换币仿真"
            switch_text = "已启用"
        elif combo_close_enabled:
            mode_text = f"共享钱包多对双腿（最多 {max_pairs} 对）+ 两级止盈平仓（不换币）"
            switch_text = "未启用"
        else:
            mode_text = "共享钱包双腿固定单币（不模拟止盈/换币）"
            switch_text = "未启用"
        lines.extend([
            "",
            "【对冲回测】",
            "-" * 72,
            "- 模式: 单策略共享钱包多对双腿（同一钱包/时钟/风险敞口，非两次回测合并）",
            f"- 执行模式: {mode_text}",
            f"- 最大对冲对数: {max_pairs}（两腿并集交易对数上限 = 每腿 maxOpenTrades；资金按 N 对均摊）",
            f"- {_tp_desc('pair_tp', pair_tp_enabled, '单币对冲止盈')}（仅双腿同时持仓时触发）",
            f"- {_tp_desc('portfolio_tp', portfolio_tp_enabled, '对冲组合止盈')}",
            f"- {_tp_desc('portfolio_sl', portfolio_sl_enabled, '对冲组合止损')}",
            f"- 止盈后换币: {'已启用' if hedge_meta.get('tp_switch', hedge_meta.get('pair_tp_switch')) else '未启用'}",
            f"- 裸腿超时: {_report_number(hedge_meta.get('naked_leg_max_minutes'), 0)} 分钟；"
            f"净敞口带: {_report_number(hedge_meta.get('net_exposure_band'), 2)}",
            f"- 单币对冲止盈平仓: {'已启用' if pair_tp_enabled else '未启用'}",
            f"- 对冲组合止盈平仓: {'已启用' if portfolio_tp_enabled else '未启用'}",
            f"- 临时配置回测: {'是（草稿配置，未创建机器人）' if hedge_meta.get('temporary') else '否'}",
            f"- 对冲组: {hedge_meta.get('group_name') or hedge_meta.get('group_id') or '-'}",
            (
                f"- 交易对: 扫描换币（最多 {max_pairs} 对，每轮换币见下方事件）"
                if hedge_meta.get("switch_enabled") or hedge_meta.get("pair_mode") == "switch_scan"
                else f"- 固定交易对: {hedge_meta.get('pair') or '-'}"
            ),
        ])
        for leg in hedge_meta.get("legs") or []:
            if not isinstance(leg, dict):
                continue
            leg_summary = leg.get("summary") if isinstance(leg.get("summary"), dict) else {}
            lines.append(
                f"- {leg.get('label') or leg.get('side') or '-'}: "
                f"{_report_number(leg.get('total_trades', leg_summary.get('total_trades')), 0)} 笔，"
                f"绝对收益 {_report_number(leg.get('absolute_profit', leg_summary.get('absolute_profit')), 2)} USDT"
            )
        replay = hedge_meta.get("combo_replay")
        if isinstance(replay, dict):
            pair_cnt = _report_number(replay.get("pair_trigger_count"), 0)
            naked_cnt = _report_number(replay.get("naked_timeout_count"), 0)
            portfolio_cnt = _report_number(replay.get("portfolio_trigger_count"), 0)
            portfolio_sl_cnt = _report_number(replay.get("portfolio_sl_count"), 0)
            lines.append(
                f"- 两级止盈/兜底仿真: 单对止盈 {pair_cnt} 次 / 裸腿超时 {naked_cnt} 次 / "
                f"组合止盈 {portfolio_cnt} 次 / 组合止损 {portfolio_sl_cnt} 次"
                f"（合计 {_report_number(replay.get('trigger_count'), 0)} 次，"
                f"最多 {_report_number(replay.get('max_pairs'), max_pairs)} 对）"
            )
            replay_note = replay.get("note")
            if replay_note:
                lines.append(f"  · 说明: {replay_note}")
            for semantic in (replay.get("live_semantics") or [])[:10]:
                if semantic:
                    lines.append(f"  · 仿真差异: {semantic}")
            for event in (replay.get("events") or [])[:20]:
                if not isinstance(event, dict):
                    continue
                legs_state = event.get("legs") or {}
                long_state = legs_state.get("long") or {}
                short_state = legs_state.get("short") or {}
                switch_pair = event.get("switch_pair")
                switch_note = (
                    f"换币至 {switch_pair}"
                    if switch_pair
                    else ("换币关闭，保持原币" if event.get("switch_enabled") is False else "未换币")
                )
                subtype = str(event.get("subtype") or "")
                if event.get("level") == "pair":
                    label = "裸腿超时" if subtype == "naked_timeout" else "单对止盈"
                    lines.append(
                        f"  · #{_report_number(event.get('index'), 0)} "
                        f"{_report_timestamp_ms(event.get('timestamp'))} "
                        f"{label} {event.get('pair') or '-'} | "
                        f"本轮利润 {_report_number(event.get('round_profit'), 2)} USDT | "
                        f"{switch_note}"
                    )
                    continue
                pf_label = "组合止损" if subtype == "stop_loss" else "组合止盈"
                lines.append(
                    f"  · #{_report_number(event.get('index'), 0)} "
                    f"{_report_timestamp_ms(event.get('timestamp'))} "
                    f"{pf_label} | 本轮利润 {_report_number(event.get('round_profit'), 2)} USDT | "
                    f"多腿 {'空仓' if long_state.get('flat') else '持仓'} "
                    f"({long_state.get('current_pair') or '-'}) | "
                    f"空腿 {'空仓' if short_state.get('flat') else '持仓'} "
                    f"({short_state.get('current_pair') or '-'}) | "
                    f"{switch_note}"
                )

    strategy_config = config.get("strategy_config")
    if isinstance(strategy_config, dict):
        lines.extend(_format_strategy_config_lines(strategy_config))

    _append_overview(lines, parsed, strategy)
    _append_group_stats(
        lines,
        "【按交易对统计】",
        _normalized_pair_rows(strategy, parsed),
        "交易对",
    )
    enter_tag_rows = _normalized_enter_tag_rows(strategy)
    if enter_tag_rows:
        _append_group_stats(lines, "【入场标签统计】", enter_tag_rows, "入场标签")
    _append_group_stats(
        lines,
        "【退出原因统计】",
        _normalized_exit_rows(strategy, parsed),
        "退出原因",
    )
    lines.append("- 说明: force_exit 为回测结束时未平仓位的强制平仓")
    left_open_rows = _normalized_left_open_rows(strategy)
    if left_open_rows:
        _append_group_stats(
            lines,
            "【回测结束时仍持仓交易汇总】",
            left_open_rows,
            "交易对",
        )
    _append_trade_details(lines, trades)

    lines.extend([
        "",
        "=" * 72,
        "报告结束",
        "=" * 72,
    ])
    return "\n".join(lines) + "\n"


# ══════════════════════════════════════════════════════════════
# ★ 同步回测接口
# ══════════════════════════════════════════════════════════════
