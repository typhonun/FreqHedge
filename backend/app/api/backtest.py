# ══════════════════════════════════════════════════════════════
# 文件顶部：只定义一次
# ══════════════════════════════════════════════════════════════
import json
import shutil
import subprocess
import tempfile
import re
import time
import zipfile
import pandas as pd
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.services.config_service import ConfigService
from app.services import backtest_job
from app.services.backtest_job import create_job, run_job_async, get_job
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService
from app.core.strategy_registry import strategy_class
from config.settings import FREQTRADE_DIR

router = APIRouter()

# ══════════════════════════════════════════════════════════════
# 基础工具
# ══════════════════════════════════════════════════════════════
def _parse_timerange(timerange: str) -> tuple:
    if "-" not in timerange:
        return timerange, timerange
    start, end = timerange.split("-", 1)
    return start or "", end or ""


def _timerange_to_ts(timerange: str):
    start_s, end_s = _parse_timerange(timerange)
    if not start_s or not end_s:
        return None
    try:
        start_dt = datetime.strptime(start_s, "%Y%m%d")
        end_dt = datetime.strptime(end_s, "%Y%m%d").replace(hour=23, minute=59, second=59)
        return (int(start_dt.timestamp()), int(end_dt.timestamp()))
    except Exception:
        return None


def _tf_to_seconds(tf: str) -> int:
    if not tf:
        return 3600
    unit = tf[-1].lower()
    try:
        n = int(tf[:-1])
    except Exception:
        return 3600
    return {"m": 60, "h": 3600, "d": 86400, "w": 604800}.get(unit, 3600) * n


def _get_data_dir(exchange_name: str = "binance",
                  trading_mode: str = "futures") -> Path:
    return (
        FREQTRADE_DIR / "user_data" / "data" /
        exchange_name / trading_mode
    )


def _pair_to_filename(pair: str) -> str:
    return pair.replace("/", "_").replace(":", "_")


def _get_local_range(pair: str, timeframe: str,
                     data_dir: Path,
                     candle_type: Optional[str] = None) -> Optional[tuple]:
    stem = _pair_to_filename(pair)
    suffix = candle_type or data_dir.name
    fname = f"{stem}-{timeframe}-{suffix}.feather"
    fpath = data_dir / fname

    if not fpath.exists():
        return None

    try:
        df = pd.read_feather(fpath, columns=["date"])
        if df.empty:
            return None
        start = int(df["date"].iloc[0].timestamp())
        end = int(df["date"].iloc[-1].timestamp())
        return (start, end)
    except Exception as e:
        print(f"[check] read feather failed {fpath}: {e}")
        return None


def _merge_feather_files(pair: str, timeframe: str, data_dir: Path):
    stem = _pair_to_filename(pair)
    fname = f"{stem}-{timeframe}-{data_dir.name}.feather"
    fpath = data_dir / fname
    bak_path = data_dir / f"{fname}.bak"

    # 如果两个都不存在，直接返回
    if not fpath.exists() and not bak_path.exists():
        return

    try:
        import pandas as pd
        dfs = []

        # 1. 读取备份的旧数据
        if bak_path.exists():
            try:
                dfs.append(pd.read_feather(bak_path))
            except Exception as e:
                print(f"[merge] 读取备份文件失败 {bak_path}: {e}")

        # 2. 读取刚下载的新数据
        if fpath.exists():
            try:
                dfs.append(pd.read_feather(fpath))
            except Exception as e:
                print(f"[merge] 读取新数据失败 {fpath}: {e}")

        if not dfs:
            return

        # 3. 合并、排序、去重
        df = pd.concat(dfs, ignore_index=True)
        df = df.sort_values('date')
        df = df.drop_duplicates(subset=['date'], keep='last')

        # 4. 重新写入文件
        df.reset_index(drop=True).to_feather(fpath)
        print(f"[merge] 已合并数据: {fname}, 总行数: {len(df)}")

        # 5. 清理备份文件
        if bak_path.exists():
            bak_path.unlink()

    except Exception as e:
        print(f"[merge] 合并数据失败 {fpath}: {e}")
        # 如果合并彻底挂了，把备份文件还原回去，防止数据丢失
        if bak_path.exists() and not fpath.exists():
            bak_path.rename(fpath)
            print(f"[merge] 恢复备份文件: {fname}")


# ══════════════════════════════════════════════════════════════
# 本地数据检查 + 缓存
# ══════════════════════════════════════════════════════════════
_check_cache = {}


def _check_local_data(pairs: list,
                      timeframes: list,
                      timerange: str,
                      exchange_name: str = "binance",
                      trading_mode: str = "futures",
                      include_funding: bool = False) -> dict:
    key = (
        ",".join(sorted(pairs)),
        ",".join(sorted(timeframes)),
        timerange,
        exchange_name,
        trading_mode,
        include_funding,
    )
    now = time.time()
    if key in _check_cache and now - _check_cache[key][0] < 5:
        return _check_cache[key][1]

    target = _timerange_to_ts(timerange)
    if target is None:
        return {"all_covered": False, "details": [], "missing_ranges": [timerange]}

    req_start, req_end = target
    data_dir = _get_data_dir(exchange_name, trading_mode)

    details = []
    all_covered = True
    missing_ranges = set()

    for pair in pairs:
        for tf in timeframes:
            local = _get_local_range(pair, tf, data_dir)
            covered = False

            if local is not None:
                # 容差保留 1 小时，应对 5m/30m 首尾边界
                tol = max(_tf_to_seconds(tf), 3600)

                # 1. 检查开头缺口：如果要求的开始时间早于本地开始时间
                if req_start < local[0] - tol:
                    gap_start = datetime.fromtimestamp(req_start).strftime('%Y%m%d')
                    gap_end = datetime.fromtimestamp(local[0] - tol).strftime('%Y%m%d')
                    missing_ranges.add(f"{gap_start}-{gap_end}")
                else:
                    gap_start = None

                # 2. 检查结尾缺口：如果要求的结束时间晚于本地结束时间
                if req_end > local[1] + tol:
                    gap_start_end = datetime.fromtimestamp(local[1] + tol).strftime('%Y%m%d')
                    gap_end_end = datetime.fromtimestamp(req_end).strftime('%Y%m%d')
                    missing_ranges.add(f"{gap_start_end}-{gap_end_end}")
                else:
                    gap_end = None

                # 3. 判断是否全覆盖（只有两头都没缺口才算全覆盖）
                if (req_start >= local[0] - tol) and (req_end <= local[1] + tol):
                    covered = True
            else:
                missing_ranges.add(timerange)

            if not covered:
                all_covered = False

            details.append({
                "pair": pair, "tf": tf,
                "local": local, "covered": covered,
            })

        if include_funding and trading_mode == "futures":
            funding_tf = "1h"
            local = _get_local_range(pair, funding_tf, data_dir, "funding_rate")
            tolerance = max(_tf_to_seconds(funding_tf), 3600)
            covered = bool(
                local is not None
                and req_start >= local[0] - tolerance
                and req_end <= local[1] + tolerance
            )
            if not covered:
                all_covered = False
                missing_ranges.add(timerange)
            details.append({
                "pair": pair,
                "tf": funding_tf,
                "local": local,
                "covered": covered,
                "candle_type": "funding_rate",
            })

    result = {
        "all_covered": all_covered,
        "details": details,
        "missing_ranges": list(missing_ranges)
    }
    _check_cache[key] = (now, result)
    return result


def _local_data_gap_flags(local_check: dict, timerange: str) -> tuple[bool, bool]:
    target = _timerange_to_ts(timerange)
    if target is None:
        return True, True
    req_start, req_end = target
    missing_start = missing_end = False
    for detail in local_check.get("details", []):
        local = detail.get("local")
        tolerance = max(_tf_to_seconds(detail.get("tf", "")), 3600)
        if local is None:
            missing_start = missing_end = True
            continue
        missing_start |= req_start < local[0] - tolerance
        missing_end |= req_end > local[1] + tolerance
    return missing_start, missing_end


def _resolve_freqtrade_exe() -> str:
    candidates = [
        FREQTRADE_DIR / "venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR / ".venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR.parent / "venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR.parent / ".venv" / "Scripts" / "freqtrade.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)

    which = shutil.which("freqtrade")
    if which:
        return which

    raise FileNotFoundError(
        "找不到 freqtrade 可执行文件，尝试过：\n"
        + "\n".join(str(p) for p in candidates)
    )


try:
    FREQTRADE_EXE = _resolve_freqtrade_exe()
    print(f"[backtest] FREQTRADE_EXE = {FREQTRADE_EXE}")
except Exception as e:
    FREQTRADE_EXE = None
    print(f"[backtest] freqtrade exe 解析失败: {e}")


def _get_htf_timeframes(bot: dict, side: str = "long") -> list:
    try:
        key = "shortConfig" if side == "short" else "longConfig"
        cfg_raw = bot.get(key) or {}
        if isinstance(cfg_raw, str):
            import json as _json
            cfg_raw = _json.loads(cfg_raw) if cfg_raw else {}

        htf_cfg = (cfg_raw or {}).get("htf_trend_filter") or {}

        if not bool(htf_cfg.get("enable", False)):
            return []

        any_protect = any([
            bool(htf_cfg.get("protect_entry", False)),
            bool(htf_cfg.get("protect_dca", False)),
            bool(htf_cfg.get("protect_grid", False)),
            bool(htf_cfg.get("protect_rebuy", False)),
            bool(htf_cfg.get("protect_trend", False)),
        ])
        if not any_protect:
            return []

        tf = str(htf_cfg.get("timeframe", "4h")).lower()
        if tf in ("4h", "12h", "1d"):
            return [tf]
    except Exception as e:
        print(f"[backtest] _get_htf_timeframes failed: {e}")
    return ["4h"]


def _resolve_backtest_side(bot: dict, requested_side: str) -> str:
    if requested_side in ("long", "short"):
        return requested_side
    if requested_side != "both":
        raise HTTPException(400, "side 必须为 long 或 short")
    if (bot.get("strategyType") or "dca") != "grid":
        raise HTTPException(400, "回测每次只能选择一个方向")

    grid_config = bot.get("gridConfig") or {}
    if isinstance(grid_config, str):
        try:
            grid_config = json.loads(grid_config)
        except json.JSONDecodeError:
            grid_config = {}
    grid = grid_config.get("grid", {}) if isinstance(grid_config, dict) else {}
    hedge_side = grid.get("hedge_side") if isinstance(grid, dict) else None
    if hedge_side in ("long", "short"):
        return hedge_side
    if bool(bot.get("enableLong")):
        return "long"
    if bool(bot.get("enableShort")):
        return "short"
    raise HTTPException(400, "机器人未启用可回测的方向")


def _scanner_config(bot: dict, side: str | None = None) -> dict | None:
    """Return the persisted scanner settings for this bot/side, if scanner mode is active."""
    strategy_type = bot.get("strategyType") or "dca"
    if strategy_type == "grid":
        config = bot.get("gridConfig") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except json.JSONDecodeError:
                return None
        grid = config.get("grid", {}) if isinstance(config, dict) else {}
        if not isinstance(grid, dict):
            return None
        try:
            lower = float(grid.get("lower_price", 0) or 0)
            upper = float(grid.get("upper_price", 0) or 0)
        except (TypeError, ValueError):
            lower = upper = 0
        has_scanner_bounds = (
            grid.get("smart_range_mode") and (lower <= 0 or upper <= 0)
        )
        scanner_enabled = (
            bool(grid.get("scanner_enabled"))
            if "scanner_enabled" in grid
            else bool(has_scanner_bounds)
        )
        if scanner_enabled or grid.get("dynamic_whitelist") or grid.get("hedge_mode"):
            return grid
        return None

    sides = [side] if side in ("long", "short") else ["long", "short"]
    for selected_side in sides:
        config = bot.get(f"{selected_side}Config") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except json.JSONDecodeError:
                continue
        pair_switch = config.get("pair_switch", {}) if isinstance(config, dict) else {}
        if isinstance(pair_switch, dict) and str(pair_switch.get("mode", "")).lower() == "scanner":
            return pair_switch
    return None


def _scanner_filter_settings(bot: dict, side: str | None = None) -> dict | None:
    config = _scanner_config(bot, side)
    if config is None:
        return None
    try:
        volume_top_n = int(config.get("scanner_volume_top_n", 200))
        mcap_top_n = int(config.get("scanner_mcap_top_n", 200))
    except (TypeError, ValueError):
        raise HTTPException(400, "扫描器 TopN 配置必须是整数")
    if volume_top_n < 0 or volume_top_n > 2000 or mcap_top_n < 0 or mcap_top_n > 2000:
        raise HTTPException(400, "扫描器 TopN 配置范围为 0 至 2000")
    return {"volume_top_n": volume_top_n, "mcap_top_n": mcap_top_n}


def _require_historic_market_cap_support(bot: dict, side: str) -> None:
    settings = _scanner_filter_settings(bot, side)
    if settings and settings["mcap_top_n"] > 0:
        raise HTTPException(
            400,
            "严格回测不支持启用市值 TopN：当前未配置历史市值数据源。"
            "请将市值 TopN 设为 0（关闭市值过滤）后再回测；不会使用当前市值排名替代历史排名。",
        )


_backtest_universe_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}


def _backtest_universe_pairs(bot: dict, side: str | None = None) -> list[str]:
    """Expand scanner backtests to the exchange market list without consulting tickers."""
    configured_pairs = [
        item.get("name") if isinstance(item, dict) else item
        for item in (bot.get("pair") or [])
    ]
    configured_pairs = [pair for pair in configured_pairs if isinstance(pair, str) and pair]
    if _scanner_config(bot, side) is None:
        return configured_pairs

    trading_mode = str(bot.get("tradingMode") or "futures").lower()
    cache_key = ("binance", trading_mode)
    cached = _backtest_universe_cache.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < 1800:
        return sorted(set(cached[1]) | set(configured_pairs))

    try:
        import ccxt

        market_type = "spot" if trading_mode == "spot" else "future"
        exchange = ccxt.binance({
            "enableRateLimit": True,
            "options": {"defaultType": market_type},
        })
        markets = exchange.load_markets()
    except Exception as exc:
        raise HTTPException(
            503,
            f"无法准备历史扫描器候选市场列表（未读取 ticker 排名）: {exc}",
        ) from exc

    pairs = []
    for symbol, market in (markets or {}).items():
        if not isinstance(market, dict):
            continue
        if trading_mode in ("future", "futures", "contract", "swap"):
            if market.get("linear") is True and market.get("quote") == "USDT":
                pairs.append(symbol)
        elif market.get("spot") is True and market.get("quote") == "USDT":
            pairs.append(symbol)

    if not pairs:
        raise HTTPException(503, "交易所未返回可用于历史扫描回放的 USDT 市场")
    pairs = sorted(set(pairs) | set(configured_pairs))
    _backtest_universe_cache[cache_key] = (now, pairs)
    return pairs


def _grid_range_warmup_days(bot: dict, side: str | None = None) -> int:
    scanner_warmup = 15 if _scanner_config(bot, side) else 0
    if (bot.get("strategyType") or "dca") != "grid":
        return scanner_warmup
    grid_config = bot.get("gridConfig") or {}
    if isinstance(grid_config, str):
        try:
            grid_config = json.loads(grid_config)
        except json.JSONDecodeError:
            return scanner_warmup
    grid = grid_config.get("grid", {}) if isinstance(grid_config, dict) else {}
    if not isinstance(grid, dict):
        return scanner_warmup
    mode_days = {"aggressive": 7, "moderate": 30, "conservative": 90}
    return max(scanner_warmup, mode_days.get(str(grid.get("smart_range_mode", "")).lower(), 0))


def _extend_timerange_start(timerange: str, days: int) -> str:
    if days <= 0:
        return timerange
    start, end = _parse_timerange(timerange)
    if not start or len(start) != 8:
        return timerange
    try:
        extended_start = datetime.strptime(start, "%Y%m%d") - timedelta(days=days)
    except ValueError:
        return timerange
    return f"{extended_start.strftime('%Y%m%d')}-{end}"


def _download_timeframes(bot: dict, side: str, timeframe: str) -> list[str]:
    timeframes = [timeframe, *_get_htf_timeframes(bot, side=side)]
    if _grid_range_warmup_days(bot, side):
        timeframes.append("1d")
    if _scanner_config(bot, side):
        timeframes.append("4h")
    return list(dict.fromkeys(tf for tf in timeframes if tf))


def _require_config_path(bot: dict, bot_id: int, side: str) -> Path:
    enable_long = bool(bot.get("enableLong", True))
    enable_short = bool(bot.get("enableShort", False))

    if side == "long" and not enable_long:
        raise HTTPException(400, "当前机器人未启用做多，无法使用 long 方向")
    if side == "short" and not enable_short:
        raise HTTPException(400, "当前机器人未启用做空，无法使用 short 方向")

    p = FREQTRADE_DIR / "user_data" / "bots" / str(bot_id) / f"config_bot{bot_id}_{side}.json"
    if not p.exists():
        raise HTTPException(400, f"配置文件不存在: {p}")
    return p


def _prepare_backtest_config(bot: dict, bot_id: int, side: str) -> Path:
    """Create an isolated scanner backtest config without widening the live whitelist."""
    ConfigService.generate_configs(bot_id, _build_config_for_backtest(bot))
    live_config_path = _require_config_path(bot, bot_id, side)
    if _scanner_config(bot, side) is None:
        return live_config_path

    config = ConfigService.read_json(live_config_path)
    exchange_config = config.setdefault("exchange", {})
    exchange_config["pair_whitelist"] = _backtest_universe_pairs(bot, side)
    for pairlist in config.get("pairlists", []):
        if isinstance(pairlist, dict) and pairlist.get("method") == "StaticPairList":
            pairlist["allow_inactive"] = True
    exchange_config["key"] = ""
    exchange_config["secret"] = ""
    exchange_config.pop("password", None)
    backtest_path = live_config_path.with_name(
        f"{live_config_path.stem}_backtest.json"
    )
    ConfigService.write_json(backtest_path, config)
    return backtest_path


class BacktestRequest(BaseModel):
    side: str = "long"
    timeframe: str = "30m"
    timerange: Optional[str] = None
    dry_run_wallet: float = 100.0
    auto_download: bool = True


def _default_timerange() -> str:
    from datetime import datetime, timedelta
    end = datetime.utcnow()
    start = end - timedelta(days=60)
    return f"{start.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"


def _run_freqtrade_download(config_path: Path,
                            timeframe: str,
                            timerange: Optional[str],
                            extra_timeframes: Optional[list] = None,
                            prepend: bool = False,
                            trading_mode: str = "futures") -> dict:
    if not FREQTRADE_EXE:
        return {"success": False, "stdout_tail": "", "stderr_tail": "freqtrade 可执行文件未找到"}

    tf_set = []
    for tf in [timeframe] + (extra_timeframes or []):
        if tf and tf not in tf_set:
            tf_set.append(tf)

    cmd = [
        FREQTRADE_EXE,
        "download-data",
        "--config", str(config_path),
        "-t", *tf_set,
        "--trading-mode", trading_mode,
    ]

    if timerange:
        start, end = _parse_timerange(timerange)
        if start and end:
            cmd += ["--timerange", f"{start}-{end}"]
    if prepend:
        cmd.append("--prepend")

    print(f"[backtest] download cmd = {' '.join(cmd)}")

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(FREQTRADE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
    except Exception as e:
        print(f"[backtest] download subprocess failed: {e}")
        return {
            "success": False,
            "stdout_tail": "",
            "stderr_tail": str(e),
        }

    ok = proc.returncode == 0
    if not ok:
        print(
            "[backtest] download-data failed:\n"
            f"stdout tail:\n{proc.stdout[-1500:]}\n"
            f"stderr tail:\n{proc.stderr[-1500:]}"
        )
    else:
        print("[backtest] download-data OK")

    return {
        "success": ok,
        "stdout_tail": proc.stdout[-1500:],
        "stderr_tail": proc.stderr[-1500:],
    }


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
                elif "Sortino (closed trades)" in k:
                    result["summary"]["sortino"] = float(v)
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

    return result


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


# ══════════════════════════════════════════════════════════════
# ★ 回测执行
# ══════════════════════════════════════════════════════════════
def _run_freqtrade_backtest(config_path: Path, strategy: str,
                            timeframe: str, timerange: str,
                            export_dir: Path) -> dict:
    if not FREQTRADE_EXE:
        raise RuntimeError("freqtrade 可执行文件未找到")

    started_at = time.time()   # ★ 函数开头记下启动时间
    cmd = [
        FREQTRADE_EXE,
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
            return _parse_summary(raw_json)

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
# ★ 结果解析（多版本字段兼容）
# ══════════════════════════════════════════════════════════════
def _safe_float(v, default=0.0) -> float:
    try:
        if v is None:
            return default
        if isinstance(v, str):
            v = v.replace("%", "").strip()
        return float(v)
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
    strategy_root = data.get("strategy", {}) or {}
    strategy = {}

    if isinstance(strategy_root, dict):
        # 结构 B（新）：strategy 下嵌套策略名
        # 过滤掉非 dict 的值和通用字段，找到真正带 trades 的那个
        for k, v in strategy_root.items():
            if isinstance(v, dict) and "trades" in v:
                strategy = v
                break
        # 结构 A（旧）：strategy 本身就是指标 dict
        if not strategy and "total_trades" in strategy_root:
            strategy = strategy_root

    # 兜底：从 strategy_comparison 里找
    if not strategy:
        sc = data.get("strategy_comparison") or []
        if isinstance(sc, list) and sc:
            strategy = sc[0] if isinstance(sc[0], dict) else {}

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

    winrate_raw = _safe_float(_pick("winrate", "win_rate"), 0.0)
    win_rate = winrate_raw * 100 if winrate_raw <= 1 else winrate_raw

    dd_raw = _safe_float(_pick("max_drawdown_account", "max_drawdown"), 0.0)
    max_drawdown = dd_raw * 100 if dd_raw <= 1 else dd_raw

    cagr_raw = _safe_float(_pick("cagr"), 0.0)
    cagr = cagr_raw * 100 if cagr_raw <= 1 else cagr_raw

    # profit_total 是比率（0~1），要 *100 变百分数
    profit_total_ratio = _safe_float(_pick("profit_total"), 0.0)
    total_profit_pct = profit_total_ratio * 100

    # 绝对盈亏：profit_total_abs（新版叫法）或 absolute_profit（旧版）
    absolute_profit = _safe_float(_pick("profit_total_abs", "absolute_profit"), 0.0)

    summary = {
        "backtest_start": _pick("backtest_start", default=data.get("backtest_start")),
        "backtest_end": _pick("backtest_end", default=data.get("backtest_end")),
        "starting_balance": _safe_float(_pick("starting_balance", default=data.get("starting_balance")), 0.0),
        "final_balance": _safe_float(_pick("final_balance", default=data.get("final_balance")), 0.0),
        "absolute_profit": absolute_profit,
        "total_profit_pct": round(total_profit_pct, 2),
        "total_trades": total_trades,
        "max_open_trades": _safe_int(_pick("max_open_trades", default=data.get("max_open_trades")), 0),
        "win_rate": round(win_rate, 2),
        "profit_factor": _safe_float(_pick("profit_factor", default=data.get("profit_factor")), 0.0),
        "sharpe": _safe_float(_pick("sharpe", default=data.get("sharpe")), 0.0),
        "sortino": _safe_float(_pick("sortino", default=data.get("sortino")), 0.0),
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
# ★ 同步回测接口
# ══════════════════════════════════════════════════════════════
@router.post("/{bot_id}/backtest")
async def run_backtest(bot_id: int, req: BacktestRequest):
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related = { {k: bot[k] for k in bot if 'xchange' in k or 'api' in k.lower() or 'key' in k.lower() or 'secret' in k.lower()} }")

    config_path = _prepare_backtest_config(bot, bot_id, side)
    print(f"[backtest] config_path = {config_path}, exists = {config_path.exists()}")

    cfg_dict = ConfigService.read_json(config_path)
    strategy = cfg_dict.get("strategy")
    if not strategy:
        strategy_type = bot.get("strategyType") or "dca"
        strategy = strategy_class(strategy_type, side)
    if not strategy:
        raise HTTPException(400, f"无法确定策略类名: bot={bot_id}, side={req.side}")

    timerange = req.timerange or _default_timerange()

    print(f"[backtest] auto_download flag = {req.auto_download} (ignored, use /download-data)")

    with tempfile.TemporaryDirectory() as tmp:
        export_dir = Path(tmp)
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            print("=" * 60)
            print(f"[debug] config = {config_path}")
            print(f"[debug] timeframe = {cfg.get('timeframe')}")
            print(f"[debug] max_open_trades = {cfg.get('max_open_trades')}")
            for key in ("longConfig", "shortConfig", "htf_trend_filter",
                        "entry", "htf_trend_filter_enable", "protect_entry"):
                if key in cfg:
                    print(f"[debug] {key} = {cfg[key]}")
            print("=" * 60)
        except Exception as _e:
            print(f"[debug] dump config failed: {_e}")

        try:
            raw = _run_freqtrade_backtest(
                config_path=config_path,
                strategy=strategy,
                timeframe=req.timeframe,
                timerange=timerange,
                export_dir=export_dir,
            )
        except Exception as e:
            raise HTTPException(500, str(e))

    result = raw
    result["config"] = {
        "side": side,
        "timeframe": req.timeframe,
        "timerange": timerange,
        "strategy": strategy,
    }
    return result


# ══════════════════════════════════════════════════════════════
# ★ 下载数据接口
# ══════════════════════════════════════════════════════════════
class DownloadDataRequest(BaseModel):
    side: str = "long"
    timeframe: str = "30m"
    timerange: Optional[str] = None


@router.post("/{bot_id}/download-data")
async def download_data(bot_id: int, req: DownloadDataRequest):
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    side = _resolve_backtest_side(bot, req.side)

    config_path = _prepare_backtest_config(bot, bot_id, side)

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    exchange_name = (cfg.get("exchange") or {}).get("name", "binance")
    trading_mode = cfg.get("trading_mode", "futures")

    timerange = req.timerange or _default_timerange()
    download_timerange = _extend_timerange_start(
        timerange, _grid_range_warmup_days(bot, side)
    )

    pairs = _backtest_universe_pairs(bot, side)
    tf_list = _download_timeframes(bot, side, req.timeframe)

    local_check = _check_local_data(
        pairs, tf_list, download_timerange,
        exchange_name=exchange_name,
        trading_mode=trading_mode,
        include_funding=_scanner_config(bot, side) is not None,
    )
    print(f"[download-data] 本地数据检查: all_covered={local_check['all_covered']}")
    for d in local_check["details"]:
        print(f"  {d['pair']:20s} {d['tf']:5s} local={d['local']} covered={d['covered']}")

    if local_check["all_covered"]:
        print("[download-data] ✅ 本地数据已覆盖，跳过下载")
        return {
            "success": True,
            "skipped": True,
            "message": "数据已下载",
            "bot_id": bot_id,
            "timeframe": req.timeframe,
            "timerange": timerange,
        }

    scanner_mode = _scanner_config(bot, side) is not None
    missing_start, missing_end = _local_data_gap_flags(local_check, download_timerange)
    if scanner_mode and missing_start:
        res = _run_freqtrade_download(
            config_path=config_path,
            timeframe=req.timeframe,
            timerange=download_timerange,
            extra_timeframes=_download_timeframes(bot, side, req.timeframe)[1:],
            prepend=True,
            trading_mode=trading_mode,
        )
        if res["success"] and missing_end:
            res = _run_freqtrade_download(
                config_path=config_path,
                timeframe=req.timeframe,
                timerange=download_timerange,
                extra_timeframes=_download_timeframes(bot, side, req.timeframe)[1:],
                trading_mode=trading_mode,
            )
    else:
        res = _run_freqtrade_download(
            config_path=config_path,
            timeframe=req.timeframe,
            timerange=download_timerange,
            extra_timeframes=_download_timeframes(bot, side, req.timeframe)[1:],
            trading_mode=trading_mode,
        )
    if not res["success"]:
        raise HTTPException(
            500,
            "数据下载失败：\n"
            + (res.get("stderr_tail") or res.get("stdout_tail") or "未知错误")
        )

    _check_cache.clear()

    return {
        "success": True,
        "skipped": False,
        "bot_id": bot_id,
        "timeframe": req.timeframe,
        "timerange": timerange,
    }


def _make_download_parse_fn(
    bot: dict, req_timeframe: str, req_timerange: str, side: str
):
    def _parse(stdout: str) -> dict:
        _check_cache.clear()  # 清空缓存

        pairs = _backtest_universe_pairs(bot, side)
        exchange_name = "binance"
        trading_mode = "futures"

        data_dir = _get_data_dir(exchange_name, trading_mode)
        if not pairs:
            return {"success": True, "skipped": False, "message": "下载完成"}

        local_ranges = []
        for p in pairs:
            local = _get_local_range(p, req_timeframe, data_dir)
            if local:
                import datetime
                s = datetime.datetime.fromtimestamp(local[0]).strftime('%Y-%m-%d %H:%M')
                e = datetime.datetime.fromtimestamp(local[1]).strftime('%Y-%m-%d %H:%M')
                local_ranges.append(f"{p} ({s} 至 {e})")

        msg = "数据下载完成"
        if local_ranges:
            msg += "。实际可用数据区间：" + ", ".join(local_ranges) + "。"

        return {
            "success": True,
            "skipped": False,
            "message": msg,
        }

    return _parse


@router.post("/{bot_id}/download-data/start")
async def download_data_start(bot_id: int, req: DownloadDataRequest):
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    side = _resolve_backtest_side(bot, req.side)

    config_path = _prepare_backtest_config(bot, bot_id, side)

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    exchange_name = (cfg.get("exchange") or {}).get("name", "binance")
    trading_mode = cfg.get("trading_mode", "futures")
    data_dir = _get_data_dir(exchange_name, trading_mode)

    req_timerange = req.timerange or _default_timerange()
    download_timerange = _extend_timerange_start(
        req_timerange, _grid_range_warmup_days(bot, side)
    )
    pairs = _backtest_universe_pairs(bot, side)
    tf_list = _download_timeframes(bot, side, req.timeframe)

    local_check = _check_local_data(
        pairs, tf_list, download_timerange,
        exchange_name=exchange_name,
        trading_mode=trading_mode,
        include_funding=_scanner_config(bot, side) is not None,
    )

    if local_check["all_covered"]:
        job = create_job(bot_id, kind="download")
        job.status = "success"
        job.stage = "已下载"
        job.percent = 100
        job.finished_at = time.time()
        job.elapsed = 0
        job.result = {"skipped": True, "message": "数据已完全覆盖，无需下载", "timerange": req_timerange}
        return {"job_id": job.job_id, "status": job.status, "skipped": True}

    scanner_mode = _scanner_config(bot, side) is not None
    missing_start, missing_end = _local_data_gap_flags(local_check, download_timerange)

    # ★ 核心修改：把旧文件重命名成 .bak 隐藏起来（而不是复制）
    # 这样 Freqtrade 就以为没有数据，才会老老实实下整个 req_timerange。
    if _scanner_config(bot, side) is None:
        for p in pairs:
            for tf in tf_list:
                stem = _pair_to_filename(p)
                fname = f"{stem}-{tf}-{data_dir.name}.feather"
                fpath = data_dir / fname
                if fpath.exists():
                    bak_path = data_dir / f"{fname}.bak"
                    if bak_path.exists():
                        bak_path.unlink()
                    # Preserve existing behavior for ordinary/manual bots.
                    fpath.replace(bak_path)
                    print(f"[download:start] 隐藏旧文件: {fname} -> .bak")

    # 强制用请求的完整时间段去下载
    cmd_timerange = download_timerange

    tf_set = tf_list
    cmd = [
        FREQTRADE_EXE,
        "download-data",
        "--config", str(config_path),
        "-t", *tf_set,
        "--trading-mode", trading_mode,
        "--timerange", cmd_timerange,
    ]
    if scanner_mode and missing_start:
        cmd.append("--prepend")

    print(f"[download:start] bot={bot_id} cmd={' '.join(cmd)}")
    job = create_job(bot_id, kind="download")

    # ★ 核心修改：在 _wrap_parse 外包一层容错，确保无论 Freqtrade 成功还是失败，都执行合并
    def _wrap_parse(stdout: str):
        if scanner_mode and missing_start and missing_end:
            update_result = _run_freqtrade_download(
                config_path=config_path,
                timeframe=req.timeframe,
                timerange=download_timerange,
                extra_timeframes=tf_list[1:],
                trading_mode=trading_mode,
            )
            if not update_result.get("success"):
                return {
                    "success": False,
                    "message": "前置历史已下载，但增量更新失败：" +
                    (update_result.get("stderr_tail") or update_result.get("stdout_tail") or ""),
                }
        try:
            result = _make_download_parse_fn(
                bot, req.timeframe, download_timerange, side
            )(stdout)
        except Exception as e:
            print(f"[download] 标准解析失败，尝试作为兜底错误处理: {e}")
            result = {"success": False, "message": "解析失败"}

        # Freqtrade incrementally merges scanner cache files itself; avoid rewriting the
        # entire multi-market universe after each refresh. Keep the legacy merge path for
        # ordinary/manual downloads that temporarily hide their cache files.
        if not scanner_mode:
            for p in pairs:
                for tf in tf_list:
                    _merge_feather_files(p, tf, data_dir)

        # 重新计算完整的真实区间返回给前端
        local_ranges = []
        for p in pairs:
            local = _get_local_range(p, req.timeframe, data_dir)
            if local:
                s = datetime.fromtimestamp(local[0]).strftime('%Y-%m-%d %H:%M')
                e = datetime.fromtimestamp(local[1]).strftime('%Y-%m-%d %H:%M')
                local_ranges.append(f"{p} ({s} 至 {e})")

        msg = "数据下载完成"
        if local_ranges:
            msg += "。实际可用数据区间：" + ", ".join(local_ranges) + "。"
        result["message"] = msg
        return result

    run_job_async(
        job=job,
        cmd=cmd,
        cwd=str(FREQTRADE_DIR),
        parse_result_fn=_wrap_parse,
    )

    return {"job_id": job.job_id, "status": job.status, "skipped": False}


@router.get("/{bot_id}/download-data/progress/{job_id}")
async def download_data_progress(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "download":
        raise HTTPException(400, "job 不是下载任务")

    finished = job.status in ("success", "failed", "cancelled")
    return job.to_public(include_result=finished)


@router.post("/{bot_id}/download-data/cancel/{job_id}")
async def download_data_cancel(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    job.cancel()
    return {"success": True, "job_id": job_id, "status": job.status}


def _get_exchange_account(bot: dict) -> dict:
    acct = bot.get("exchangeAccountJson")
    if isinstance(acct, str):
        try:
            acct = json.loads(acct)
        except Exception:
            acct = {}
    if not isinstance(acct, dict):
        acct = {}
    return {
        "exchange": acct.get("exchange") or "binance",
        "apiKey": acct.get("apiKey") or "",
        "apiSecret": acct.get("apiSecret") or "",
        "passphrase": acct.get("passphrase") or "",
    }


# ══════════════════════════════════════════════════════════════
# ★ 异步回测：start / progress / cancel
# ══════════════════════════════════════════════════════════════
def _build_config_for_backtest(bot: dict):
    return {
        "base": {
            "name": bot["name"],
            "pair": bot.get("pair") or [],
            "capital": bot["capital"],
            "stakeAmount": bot.get("stakeAmount", 10),
            "leverage": bot.get("leverage", 10),
            "maxOpenTrades": bot.get("maxOpenTrades", 3),
            "dryRun": bot.get("dryRun", True),
            "enableLong": bot.get("enableLong", True),
            "enableShort": bot.get("enableShort", False),
            "exchangeAccount": _get_exchange_account(bot),
            "strategyType": bot.get("strategyType") or "dca",
        },
        "risk": {
            "tp_enabled": bot.get("tp_enabled", False),
            "tp_mode": bot.get("tp_mode", "amount"),
            "tp_amount": bot.get("tp_amount", 0),
            "tp_ratio": bot.get("tp_ratio", 0),
            "sl_enabled": bot.get("sl_enabled", False),
            "sl_mode": bot.get("sl_mode", "amount"),
            "sl_amount": bot.get("sl_amount", 0),
            "sl_ratio": bot.get("sl_ratio", 0),
            "trail_enabled": bot.get("trail_enabled", False),
            "trail_mode": bot.get("trail_mode", "ratio"),
            "trail_activate_amount": bot.get("trail_activate_amount", 0),
            "trail_activate_ratio": bot.get("trail_activate_ratio", 0),
            "trail_drawdown_amount": bot.get("trail_drawdown_amount", 0),
            "trail_drawdown_ratio": bot.get("trail_drawdown_ratio", 0),
            "auto_stop_on_tp": bot.get("auto_stop_on_tp", True),
            "auto_stop_on_sl": bot.get("auto_stop_on_sl", True),
            "auto_stop_on_trail": bot.get("auto_stop_on_trail", True),
        },
        "longConfig": bot.get("longConfig"),
        "shortConfig": bot.get("shortConfig"),
        "gridConfig": bot.get("gridConfig"),
    }


def _make_parse_fn(started_at: float):
    """返回一个纯函数：stdout -> dict。started_at 用于过滤旧结果文件。"""

    def _parse_from_stdout(stdout: str) -> dict:
        result = None
        result_file = _find_latest_backtest_result()
        if result_file:
            # ★ 结果文件的 mtime 应该 >= 本次回测启动时间（允许 10s 时钟偏差）
            if result_file.stat().st_mtime < started_at - 10:
                age = time.time() - result_file.stat().st_mtime
                print(f"[backtest] 忽略旧结果文件（{age:.0f}s 前生成）：{result_file}")
                result_file = None

        if result_file:
            print(f"[backtest] result file = {result_file}")
            raw_json = _read_backtest_result_json(result_file)
            if raw_json is not None:
                try:
                    result = _parse_summary(raw_json)
                except Exception as e:
                    print(f"[backtest] json parse failed: {e}")

        if result is None:
            print("[backtest] 使用 stdout 解析")
            result = _parse_stdout_report(stdout)

        try:
            _cleanup_old_results(
                FREQTRADE_DIR / "user_data" / "backtest_results",
                keep=10,
            )
        except Exception as e:
            print(f"[cleanup] 失败（不影响回测结果）: {e}")

        return result

    return _parse_from_stdout


@router.post("/{bot_id}/backtest/start")
async def start_backtest(bot_id: int, req: BacktestRequest):
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related = { {k: bot[k] for k in bot if 'xchange' in k or 'api' in k.lower() or 'key' in k.lower() or 'secret' in k.lower()} }")

    enable_long = bool(bot.get("enableLong", True))
    enable_short = bool(bot.get("enableShort", False))
    if side == "long" and not enable_long:
        raise HTTPException(400, "当前机器人未启用做多，无法回测 long 方向")
    if side == "short" and not enable_short:
        raise HTTPException(400, "当前机器人未启用做空，无法回测 short 方向")

    config_path = _prepare_backtest_config(bot, bot_id, side)

    strategy_type = bot.get("strategyType") or "dca"
    strategy = strategy_class(strategy_type, side)
    if not strategy:
        raise HTTPException(400, f"未知策略类型: {strategy_type}/{side}")

    timerange = req.timerange or _default_timerange()

    cmd = [
        FREQTRADE_EXE,
        "backtesting",
        "--config", str(config_path),
        "--strategy", strategy,
        "-i", req.timeframe,
        "--timerange", timerange,
        "--cache", "day",
        "--export", "trades",
    ]

    print(f"[backtest:start] bot={bot_id} job cmd = {' '.join(cmd)}")

    started_at = time.time()
    job = create_job(bot_id)
    run_job_async(
        job=job,
        cmd=cmd,
        cwd=str(FREQTRADE_DIR),
        parse_result_fn=_make_parse_fn(started_at),  # ← 传入启动时间
    )

    return {
        "job_id": job.job_id,
        "status": job.status,
        "bot_id": bot_id,
    }


@router.get("/{bot_id}/backtest/progress/{job_id}")
async def backtest_progress(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")

    finished = job.status in ("success", "failed", "cancelled")
    return job.to_public(include_result=finished)


@router.post("/{bot_id}/backtest/cancel/{job_id}")
async def backtest_cancel(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    job.cancel()
    return {"success": True, "job_id": job_id, "status": job.status}