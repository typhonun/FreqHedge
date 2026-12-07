# ══════════════════════════════════════════════════════════════
# 文件顶部：只定义一次
# ══════════════════════════════════════════════════════════════
import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import re
import time
import zipfile
import pandas as pd
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.services.config_service import ConfigService
from app.services import backtest_job
from app.services.backtest_job import (
    create_job,
    get_job,
    get_job_logs,
    run_job_async,
    run_pipeline_async,
)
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
            funding_tf = "8h"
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
_backtest_preflight_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, dict]] = {}
_backtest_market_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_backtest_exchange_data_cache: dict[tuple[str, str], tuple[float, dict, dict]] = {}


def _backtest_market_preflight(
    exchange_name: str, trading_mode: str, pairs: list[str]
) -> tuple[set[str], dict[str, str]]:
    """Keep only active markets supported by the backtest exchange and leverage data."""
    cache_key = (exchange_name.lower(), trading_mode, tuple(sorted(set(pairs))))
    cached = _backtest_preflight_cache.get(cache_key)
    if cached and time.time() - cached[0] < 300:
        return cached[1]["valid"], cached[1]["excluded"]

    exchange_key = (exchange_name.lower(), trading_mode)
    exchange_data = _backtest_exchange_data_cache.get(exchange_key)
    exchange_data_is_current = bool(
        exchange_data and time.time() - exchange_data[0] < 300
    )
    futures = trading_mode != "spot"
    try:
        import ccxt

        exchange_class = getattr(ccxt, exchange_name.lower())
        market_type = "spot" if trading_mode == "spot" else "future"
        exchange = exchange_class({
            "enableRateLimit": True,
            "options": {"defaultType": market_type},
        })
        if exchange_data_is_current:
            markets, tiers = exchange_data[1], exchange_data[2]
        else:
            market_data = _backtest_market_cache.get(exchange_key)
            if market_data and time.time() - market_data[0] < 300:
                markets = market_data[1]
            else:
                markets = exchange.load_markets()
                _backtest_market_cache[exchange_key] = (time.time(), markets)
            tiers = {}
            if futures and exchange_name.lower() == "binance":
                tiers_path = (
                    FREQTRADE_DIR / "freqtrade" / "exchange"
                    / "binance_leverage_tiers.json"
                )
                with tiers_path.open(encoding="utf-8") as file:
                    tiers = json.load(file)
            elif futures:
                cached_tiers_path = (
                    FREQTRADE_DIR / "user_data" / "data" / exchange_name.lower()
                    / "futures" / "leverage_tiers_USDT.json"
                )
                if cached_tiers_path.is_file():
                    cached_tiers = json.loads(
                        cached_tiers_path.read_text(encoding="utf-8")
                    )
                    updated = cached_tiers.get("updated")
                    cache_is_current = True
                    if updated:
                        updated_at = datetime.fromisoformat(
                            str(updated).replace("Z", "+00:00")
                        )
                        if updated_at.tzinfo is None:
                            updated_at = updated_at.replace(tzinfo=timezone.utc)
                        cache_is_current = (
                            datetime.now(timezone.utc) - updated_at
                            < timedelta(weeks=4)
                        )
                    if cache_is_current:
                        tiers = cached_tiers.get("data", cached_tiers)
                exchange_has = getattr(exchange, "has", {}) or {}
                if not tiers and exchange_has.get("fetchLeverageTiers"):
                    tiers = exchange.fetch_leverage_tiers()

        if not isinstance(tiers, dict):
            tiers = {}
        exchange_has = getattr(exchange, "has", {}) or {}
        if (
            futures
            and exchange_name.lower() != "binance"
            and exchange_has.get("fetchMarketLeverageTiers")
        ):
            for pair in pairs:
                market = markets.get(pair)
                if (
                    pair not in tiers
                    and market
                    and market.get("swap")
                    and market.get("linear")
                ):
                    tiers[pair] = exchange.fetch_market_leverage_tiers(pair)
        _backtest_exchange_data_cache[exchange_key] = (
            time.time(), markets, tiers
        )
    except Exception as exc:
        raise HTTPException(
            503, f"无法验证交易所市场或杠杆档位，请稍后重试：{exchange_name}: {exc}"
        ) from exc

    valid: set[str] = set()
    excluded: dict[str, str] = {}
    for pair in set(pairs):
        market = markets.get(pair)
        if not isinstance(market, dict):
            excluded[pair] = "交易所不存在此市场（可能是股指/杠杆代币）"
            continue
        if market.get("active") is False:
            excluded[pair] = "交易市场已下架或暂停"
            continue
        if futures:
            if not (
                market.get("contract") is True
                and market.get("swap") is True
                and market.get("linear") is True
                and market.get("quote") == "USDT"
                and market.get("settle") == "USDT"
            ):
                excluded[pair] = "不是活跃的 USDT 线性永续合约（股指/杠杆代币不支持）"
                continue
            pair_tiers = tiers.get(pair)
            if not isinstance(pair_tiers, list) or not pair_tiers:
                excluded[pair] = "Freqtrade 无此交易对的杠杆档位"
                continue
        elif market.get("spot") is not True:
            excluded[pair] = "不是可用的现货市场"
            continue
        valid.add(pair)

    _backtest_preflight_cache[cache_key] = (
        time.time(),
        {"valid": valid, "excluded": excluded},
    )
    return valid, excluded


def _preflight_backtest_config(config_path: Path) -> tuple[Path, list[dict], list[Path]]:
    """Create an isolated backtest config with unsupported pairs removed."""
    config = ConfigService.read_json(config_path)
    exchange_config = config.get("exchange") or {}
    exchange_name = str(exchange_config.get("name") or "binance")
    trading_mode = str(config.get("trading_mode") or "futures").lower()
    whitelist = exchange_config.get("pair_whitelist") or []
    custom_params = config.get("custom_params") or {}
    scanner_universe = custom_params.get("historical_scanner_universe")
    candidates = list(whitelist)
    if isinstance(scanner_universe, list):
        candidates.extend(scanner_universe)
    candidates = list(
        dict.fromkeys(
            pair for pair in candidates if isinstance(pair, str) and pair
        )
    )
    if not candidates:
        raise HTTPException(400, "没有配置可回测的交易对。")

    valid, excluded_reasons = _backtest_market_preflight(
        exchange_name, trading_mode, candidates
    )
    filtered_whitelist = [pair for pair in whitelist if pair in valid]
    if not filtered_whitelist:
        shown = list(excluded_reasons.items())[:30]
        details = "; ".join(f"{pair}: {reason}" for pair, reason in shown)
        remaining = len(excluded_reasons) - len(shown)
        if remaining:
            details += f"; 另有 {remaining} 个交易对已过滤"
        raise HTTPException(400, f"没有可回测的有效交易对。已过滤：{details}")

    config.setdefault("exchange", {})["pair_whitelist"] = filtered_whitelist
    cleanup_paths = []
    if isinstance(scanner_universe, list):
        custom_params["historical_scanner_universe"] = [
            pair for pair in scanner_universe if pair in valid
        ]
        snapshot_path = custom_params.get("historical_scanner_snapshots")
        if isinstance(snapshot_path, str) and Path(snapshot_path).is_file():
            source = Path(snapshot_path)
            filtered_snapshot = source.with_name(
                f"{source.stem}_preflight_{os.getpid()}_{time.time_ns()}{source.suffix}"
            )
            try:
                filtered_lines = []
                for line in source.read_text(encoding="utf-8").splitlines():
                    snapshot = json.loads(line)
                    if isinstance(snapshot.get("pairs"), list):
                        snapshot["pairs"] = [
                            pair for pair in snapshot["pairs"] if pair in valid
                        ]
                    filtered_lines.append(json.dumps(snapshot, separators=(",", ":")))
                filtered_snapshot.write_text(
                    "\n".join(filtered_lines) + "\n", encoding="utf-8"
                )
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                raise HTTPException(400, f"历史交易对快照预检失败：{exc}") from exc
            custom_params["historical_scanner_snapshots"] = str(filtered_snapshot)
            cleanup_paths.append(filtered_snapshot)

    validated_config = config_path.with_name(
        f"{config_path.stem}_preflight_{os.getpid()}_{time.time_ns()}.json"
    )
    try:
        validated_config.write_text(
            json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(500, f"无法写入回测预检配置：{exc}") from exc
    cleanup_paths.append(validated_config)
    excluded = [
        {"pair": pair, "reason": reason}
        for pair, reason in excluded_reasons.items()
    ]
    return validated_config, excluded, cleanup_paths


def _backtest_universe_candidates(bot: dict, side: str | None = None) -> list[str]:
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
        market_data = _backtest_market_cache.get(cache_key)
        if market_data and time.time() - market_data[0] < 300:
            markets = market_data[1]
        else:
            markets = exchange.load_markets()
            _backtest_market_cache[cache_key] = (time.time(), markets)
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


def _filter_download_pairs(
    exchange_name: str, trading_mode: str, pairs: list[str]
) -> tuple[list[str], list[dict]]:
    valid, excluded_reasons = _backtest_market_preflight(
        exchange_name, trading_mode, pairs
    )
    filtered_pairs = list(dict.fromkeys(pair for pair in pairs if pair in valid))
    excluded = [
        {"pair": pair, "reason": reason}
        for pair, reason in sorted(excluded_reasons.items())
    ]
    if not filtered_pairs:
        details = "；".join(
            f"{item['pair']}（{item['reason']}）" for item in excluded[:12]
        )
        remaining = len(excluded) - min(len(excluded), 12)
        if remaining:
            details += f"；另有 {remaining} 个"
        raise HTTPException(400, f"没有可下载的有效交易对。已过滤：{details}")
    return filtered_pairs, excluded


def _backtest_universe_pairs(bot: dict, side: str | None = None) -> list[str]:
    pairs = _backtest_universe_candidates(bot, side)
    if _scanner_config(bot, side) is None:
        return pairs
    trading_mode = str(bot.get("tradingMode") or "futures").lower()
    filtered, _ = _filter_download_pairs("binance", trading_mode, pairs)
    return filtered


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


def _scanner_manifest_index_identity(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> dict:
    scanner = _scanner_config(bot, side) or {}
    return {
        "version": 2,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": str(bot.get("tradingMode") or "futures").lower(),
        "scanner": scanner,
        "filters": _scanner_filter_settings(bot, side) or {},
    }


def _scanner_manifest_index_path(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> Path:
    identity = _scanner_manifest_index_identity(
        bot, bot_id, side, timerange, timeframe
    )
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return (
        FREQTRADE_DIR
        / "user_data"
        / "backtest_results"
        / "historical_scanner"
        / f"{key}.index.json"
    )


def _write_scanner_manifest_index(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    manifest_path: Path,
) -> None:
    index_path = _scanner_manifest_index_path(
        bot, bot_id, side, timerange, timeframe
    )
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index = {
        "identity": _scanner_manifest_index_identity(
            bot, bot_id, side, timerange, timeframe
        ),
        "manifest_path": str(manifest_path),
    }
    temporary_index = index_path.with_suffix(".tmp")
    temporary_index.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporary_index, index_path)


def _scanner_manifest_context(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    candidate_pairs: list[str] | None = None,
) -> tuple[list[str], dict, Path, Path]:
    pairs = candidate_pairs or _backtest_universe_pairs(bot, side)
    trading_mode = str(bot.get("tradingMode") or "futures").lower()
    exchange_name = "binance"
    data_dir = _get_data_dir(exchange_name, trading_mode)
    scanner = _scanner_config(bot, side) or {}
    settings = _scanner_filter_settings(bot, side) or {}
    data_signature = []
    candle_specs = [("4h", trading_mode)]
    if trading_mode == "futures":
        candle_specs.append(("8h", "funding_rate"))
    for pair in pairs:
        stem = _pair_to_filename(pair)
        for tf, candle_type in candle_specs:
            path = data_dir / f"{stem}-{tf}-{candle_type}.feather"
            try:
                stat = path.stat()
                data_signature.append([path.name, stat.st_size, stat.st_mtime_ns])
            except OSError:
                data_signature.append([path.name, None, None])
    identity = {
        "version": 2,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": trading_mode,
        "scanner": scanner,
        "filters": settings,
        "pairs": pairs,
        "data": data_signature,
    }
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    root = FREQTRADE_DIR / "user_data" / "backtest_results" / "historical_scanner"
    return pairs, identity, root / f"{key}.json", root / f"{key}.jsonl"


def _load_scanner_manifest(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> dict | None:
    index_path = _scanner_manifest_index_path(
        bot, bot_id, side, timerange, timeframe
    )
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if index.get("identity") != _scanner_manifest_index_identity(
        bot, bot_id, side, timerange, timeframe
    ):
        return None
    manifest_path = Path(index.get("manifest_path", ""))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    candidate_pairs = manifest.get("candidate_pairs")
    if not isinstance(candidate_pairs, list):
        return None
    _, identity, expected_path, snapshots_path = _scanner_manifest_context(
        bot, bot_id, side, timerange, timeframe, candidate_pairs
    )
    if (
        manifest.get("identity") != identity
        or manifest_path != expected_path
        or manifest.get("snapshot_path") != str(snapshots_path)
        or not isinstance(manifest.get("selected_union"), list)
        or not snapshots_path.exists()
    ):
        return None
    return manifest


def _precompute_historical_scanner(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    prepared_timerange: str | None = None,
    progress_callback=None,
) -> dict:
    _require_historic_market_cap_support(bot, side)
    pairs, identity, manifest_path, snapshots_path = _scanner_manifest_context(
        bot, bot_id, side, timerange, timeframe
    )
    if manifest_path.exists() and snapshots_path.exists():
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if cached.get("identity") == identity:
                _write_scanner_manifest_index(
                    bot, bot_id, side, timerange, timeframe, manifest_path
                )
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    if str(FREQTRADE_DIR) not in sys.path:
        sys.path.insert(0, str(FREQTRADE_DIR))
    if str(bot.get("tradingMode") or "futures").lower() == "futures":
        from user_data.strategies.HistoricalScanner import (
            historical_funding_rates,
            select_historical_candidates,
        )
    else:
        from user_data.strategies.HistoricalScanner import select_historical_candidates

        historical_funding_rates = None

    data_dir = _get_data_dir(
        "binance", str(bot.get("tradingMode") or "futures").lower()
    )
    candle_type = data_dir.name
    frames = {}
    funding_frames = {}
    for pair in pairs:
        stem = _pair_to_filename(pair)
        candle_path = data_dir / f"{stem}-4h-{candle_type}.feather"
        try:
            frame = pd.read_feather(candle_path)
        except (OSError, ValueError):
            continue
        if not frame.empty:
            frames[pair] = frame
        if historical_funding_rates is not None:
            funding_path = data_dir / f"{stem}-8h-funding_rate.feather"
            try:
                funding_frame = pd.read_feather(funding_path)
            except (OSError, ValueError):
                continue
            if not funding_frame.empty:
                funding_frames[pair] = funding_frame
    if not frames:
        raise HTTPException(
            400,
            "筛选阶段没有可用的 4h 历史数据，请先检查交易所下载日志和候选市场数据覆盖。",
        )

    scanner = _scanner_config(bot, side) or {}
    settings = _scanner_filter_settings(bot, side) or {}
    hedge = bool(scanner.get("hedge_mode"))
    direction = "SHORT" if side == "short" else "LONG"
    target_key = "scanner_target_short" if side == "short" else "scanner_target_long"
    try:
        if hedge:
            target_count = max(
                int(scanner.get("scanner_target_long", 0) or 0),
                int(scanner.get("scanner_target_short", 0) or 0),
            )
        else:
            target_count = int(scanner.get(target_key, 0) or 0)
    except (TypeError, ValueError):
        target_count = 0
    if target_count <= 0:
        target_count = max(1, int(bot.get("maxOpenTrades", 1) or 1))

    start_text, end_text = _parse_timerange(prepared_timerange or timerange)
    start = datetime.strptime(start_text, "%Y%m%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(end_text, "%Y%m%d").replace(
        hour=23, minute=59, second=59, tzinfo=timezone.utc
    )
    step_seconds = 4 * 60 * 60
    step = timedelta(seconds=step_seconds)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    first_step = ((int((start - epoch).total_seconds()) + step_seconds - 1) // step_seconds) * step_seconds
    cursor = epoch + timedelta(seconds=first_step)
    total_snapshots = max(
        0,
        int((end - cursor).total_seconds() // step_seconds) + 1,
    )
    snapshots = []
    selected_union = set()
    selection_cache = {}
    processed_snapshots = 0
    while cursor <= end:
        as_of = pd.Timestamp(cursor)
        cutoff = as_of.floor("4h").isoformat()
        if cutoff not in selection_cache:
            rates = (
                historical_funding_rates(funding_frames, as_of)
                if historical_funding_rates is not None
                else {}
            )
            selected = select_historical_candidates(
                frames,
                as_of,
                volume_top_n=settings.get("volume_top_n", 200),
                target_count=target_count,
                direction=direction,
                hedge=hedge,
                funding_rates=rates,
            )
            selection_cache[cutoff] = selected
            selected_union.update(selected)
        selected = selection_cache[cutoff]
        snapshots.append(
            json.dumps(
                {"timestamp": as_of.isoformat(), "pairs": selected},
                separators=(",", ":"),
            )
        )
        processed_snapshots += 1
        if progress_callback is not None:
            progress_callback(processed_snapshots, total_snapshots)
        cursor += step
    if not selected_union:
        raise HTTPException(
            400,
            "所选回测区间内多因子筛选没有选出可交易对，无法准备交易周期数据。",
        )

    snapshots_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_snapshots = snapshots_path.with_suffix(".jsonl.tmp")
    temporary_snapshots.write_text("\n".join(snapshots) + "\n", encoding="utf-8")
    os.replace(temporary_snapshots, snapshots_path)
    manifest = {
        "version": 2,
        "identity": identity,
        "source": "local Freqtrade feather cache (4h OHLCV; optional historical funding)",
        "candidate_pairs": pairs,
        "candidate_count": len(pairs),
        "available_4h_count": len(frames),
        "missing_4h_count": len(pairs) - len(frames),
        "available_funding_count": len(funding_frames),
        "missing_funding_count": (
            max(0, len(pairs) - len(funding_frames))
            if historical_funding_rates is not None
            else 0
        ),
        "selected_union": sorted(selected_union),
        "snapshot_count": len(snapshots),
        "snapshot_path": str(snapshots_path),
        "market_cap_filter": "disabled" if not settings.get("mcap_top_n") else "unsupported",
    }
    temporary_manifest = manifest_path.with_suffix(".json.tmp")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporary_manifest, manifest_path)
    _write_scanner_manifest_index(
        bot, bot_id, side, timerange, timeframe, manifest_path
    )
    return manifest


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


def _prepare_backtest_config(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str | None = None,
    timeframe: str | None = None,
    require_scanner_manifest: bool = False,
) -> Path:
    """Create an isolated scanner backtest config without widening the live whitelist."""
    ConfigService.generate_configs(bot_id, _build_config_for_backtest(bot))
    live_config_path = _require_config_path(bot, bot_id, side)
    if _scanner_config(bot, side) is None:
        return live_config_path

    config = ConfigService.read_json(live_config_path)
    manifest = None
    if timerange and timeframe:
        manifest = _load_scanner_manifest(
            bot, bot_id, side, timerange, timeframe
        )
    if require_scanner_manifest and manifest is None:
        raise HTTPException(
            400,
            "动态白名单筛选数据尚未准备好或配置已变化，请先按当前区间和周期重新下载数据。",
        )
    exchange_config = config.setdefault("exchange", {})
    exchange_config["pair_whitelist"] = (
        manifest["selected_union"]
        if manifest
        else _backtest_universe_pairs(bot, side)
    )
    custom_params = config.setdefault("custom_params", {})
    if manifest:
        custom_params["historical_scanner_universe"] = manifest["candidate_pairs"]
        custom_params["historical_scanner_snapshots"] = manifest["snapshot_path"]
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

    timerange = req.timerange or _default_timerange()
    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        timerange=timerange,
        timeframe=req.timeframe,
        require_scanner_manifest=_scanner_config(bot, side) is not None,
    )
    config_path, _, cleanup_paths = _preflight_backtest_config(config_path)
    print(f"[backtest] config_path = {config_path}, exists = {config_path.exists()}")

    cfg_dict = ConfigService.read_json(config_path)
    strategy = cfg_dict.get("strategy")
    if not strategy:
        strategy_type = bot.get("strategyType") or "dca"
        strategy = strategy_class(strategy_type, side)
    if not strategy:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, f"无法确定策略类名: bot={bot_id}, side={req.side}")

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
        finally:
            for path in cleanup_paths:
                path.unlink(missing_ok=True)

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


def _download_artifact_path(
    pair: str, timeframe: str, data_dir: Path, candle_type: str | None = None
) -> Path:
    suffix = candle_type or data_dir.name
    return data_dir / f"{_pair_to_filename(pair)}-{timeframe}-{suffix}.feather"


def _task_file_signature(task: dict, data_dir: Path) -> tuple | None:
    path = _download_artifact_path(
        task["pair"], task["timeframe"], data_dir, task.get("candle_type")
    )
    try:
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None


def _make_download_tasks(
    pairs: list[str],
    timeframes: list[str],
    data_dir: Path,
    timerange: str,
    include_funding: bool = False,
) -> list[dict]:
    target = _timerange_to_ts(timerange)
    if target is None:
        raise HTTPException(400, f"无效的下载区间：{timerange}")
    req_start, req_end = target
    tasks = []
    specs = [(pair, tf, None) for pair in pairs for tf in timeframes]
    if include_funding:
        specs.extend((pair, "8h", "funding_rate") for pair in pairs)
    for pair, timeframe, candle_type in specs:
        local = _get_local_range(pair, timeframe, data_dir, candle_type)
        tolerance = max(_tf_to_seconds(timeframe), 3600)
        covered = bool(
            local
            and req_start >= local[0] - tolerance
            and req_end <= local[1] + tolerance
        )
        task = {
            "pair": pair,
            "timeframe": timeframe,
            "candle_type": candle_type,
            "covered": covered,
        }
        task["baseline"] = _task_file_signature(task, data_dir)
        tasks.append(task)
    return tasks


def _task_progress_probe(tasks: list[dict], data_dir: Path, label: str):
    last_checked = 0.0
    last_result = (0, len(tasks), f"{label}（0/{len(tasks)} 个数据文件）")

    def probe():
        nonlocal last_checked, last_result
        now = time.time()
        if now - last_checked < 2:
            return last_result
        completed = _count_completed_tasks(tasks, data_dir)
        last_checked = now
        last_result = (
            completed,
            len(tasks),
            f"{label}（{completed}/{len(tasks)} 个数据文件）",
        )
        return last_result

    return probe


def _count_completed_tasks(tasks: list[dict], data_dir: Path) -> int:
    completed = 0
    for task in tasks:
        if task["covered"]:
            completed += 1
            continue
        current = _task_file_signature(task, data_dir)
        if current is not None and current != task["baseline"]:
            completed += 1
    return completed


def _build_download_command(
    config_path: Path,
    pairs: list[str],
    timeframe: str,
    timerange: str,
    trading_mode: str,
    prepend: bool = False,
    candle_types: list[str] | None = None,
) -> list[str]:
    cmd = [
        FREQTRADE_EXE,
        "download-data",
        "--config",
        str(config_path),
        "--pairs",
        *pairs,
        "-t",
        timeframe,
        "--trading-mode",
        trading_mode,
        "--timerange",
        timerange,
    ]
    if candle_types:
        cmd.extend(["--candle-types", *candle_types])
    if prepend:
        cmd.append("--prepend")
    return cmd


def _run_scanner_download(
    run_command,
    config_path: Path,
    data_dir: Path,
    tasks: list[dict],
    timerange: str,
    trading_mode: str,
    stage: str,
    candle_types: list[str] | None = None,
) -> tuple[bool, str]:
    if not tasks:
        return True, ""
    target = _timerange_to_ts(timerange)
    if target is None:
        return False, f"无效的下载区间：{timerange}"
    req_start, req_end = target
    pairs_by_tf: dict[str, set[str]] = {}
    prepend_by_tf: dict[str, set[str]] = {}
    update_by_tf: dict[str, set[str]] = {}
    for task in tasks:
        local = _get_local_range(
            task["pair"],
            task["timeframe"],
            data_dir,
            task.get("candle_type"),
        )
        tolerance = max(_tf_to_seconds(task["timeframe"]), 3600)
        if local is not None and req_start >= local[0] - tolerance and req_end <= local[1] + tolerance:
            continue
        tf = task["timeframe"] if task.get("candle_type") is None else "4h"
        pairs_by_tf.setdefault(tf, set()).add(task["pair"])
        if local is not None and req_start < local[0] - tolerance:
            prepend_by_tf.setdefault(tf, set()).add(task["pair"])
        if local is not None and req_end > local[1] + tolerance:
            update_by_tf.setdefault(tf, set()).add(task["pair"])

    for tf, pending_pairs in pairs_by_tf.items():
        prepend_pairs = prepend_by_tf.get(tf, set())
        full_pairs = pending_pairs - prepend_pairs
        if full_pairs:
            result = run_command(
                _build_download_command(
                    config_path,
                    sorted(full_pairs),
                    tf,
                    timerange,
                    trading_mode,
                    candle_types=candle_types,
                ),
                str(FREQTRADE_DIR),
                f"{stage}：下载 {tf} 新增/尾部数据",
            )
            if not result.get("success"):
                return False, result.get("error") or result.get("stdout", "")[-3000:]
        if prepend_pairs:
            result = run_command(
                _build_download_command(
                    config_path,
                    sorted(prepend_pairs),
                    tf,
                    timerange,
                    trading_mode,
                    prepend=True,
                    candle_types=candle_types,
                ),
                str(FREQTRADE_DIR),
                f"{stage}：补齐 {tf} 历史前段",
            )
            if not result.get("success"):
                return False, result.get("error") or result.get("stdout", "")[-3000:]
        retry_pairs = {
            pair
            for pair in update_by_tf.get(tf, set())
            if pair in prepend_pairs
        }
        if retry_pairs:
            result = run_command(
                _build_download_command(
                    config_path,
                    sorted(retry_pairs),
                    tf,
                    timerange,
                    trading_mode,
                    candle_types=candle_types,
                ),
                str(FREQTRADE_DIR),
                f"{stage}：补齐 {tf} 历史尾段",
            )
            if not result.get("success"):
                return False, result.get("error") or result.get("stdout", "")[-3000:]
    return True, ""


@router.post("/{bot_id}/download-data")
async def download_data(bot_id: int, req: DownloadDataRequest):
    return await download_data_start(bot_id, req)


@router.post("/{bot_id}/download-data/start")
async def download_data_start(bot_id: int, req: DownloadDataRequest):
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")
    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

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
    scanner_mode = _scanner_config(bot, side) is not None
    candidates = _backtest_universe_candidates(bot, side)
    pairs, excluded_pairs = _filter_download_pairs(
        exchange_name, trading_mode, candidates
    )
    tf_list = _download_timeframes(bot, side, req.timeframe)
    for pair in pairs:
        for timeframe in set(tf_list) | ({"4h"} if scanner_mode else set()):
            _merge_feather_files(pair, timeframe, data_dir)

    if scanner_mode:
        screen_tasks = _make_download_tasks(
            pairs,
            ["4h"],
            data_dir,
            download_timerange,
            include_funding=trading_mode == "futures",
        )
        trade_timeframes = [tf for tf in tf_list if tf != "4h"]
        job = create_job(bot_id, kind="download")
        if excluded_pairs:
            job.append_log(
                f"[Preflight] 已过滤 {len(excluded_pairs)} 个不支持的交易对。\n"
                + "".join(
                    f"  {item['pair']}：{item['reason']}\n"
                    for item in excluded_pairs[:50]
                )
            )
        base_config = ConfigService.read_json(config_path)
        screen_config = config_path.with_name(
            f"{config_path.stem}_screen_{job.job_id}.json"
        )
        trade_config = config_path.with_name(
            f"{config_path.stem}_trade_{job.job_id}.json"
        )
        job.cleanup_paths.extend((screen_config, trade_config))
        screen_config_data = json.loads(json.dumps(base_config))
        screen_config_data.setdefault("exchange", {})["pair_whitelist"] = pairs
        ConfigService.write_json(screen_config, screen_config_data)

        def _scanner_pipeline(run_command):
            job.set_progress(
                "阶段 1/2：准备全市场 4h 筛选数据",
                0,
                len(screen_tasks),
                (0, 45),
                _task_progress_probe(screen_tasks, data_dir, "4h 筛选数据"),
            )
            ok, error = _run_scanner_download(
                run_command,
                screen_config,
                data_dir,
                screen_tasks,
                download_timerange,
                trading_mode,
                "阶段 1/2",
            )
            if not ok:
                return {"success": False, "error": error}

            job.set_progress(
                "按历史时点预计算多因子名单",
                0,
                1,
                (45, 50),
                lambda: (0, 1, "按历史时点预计算多因子名单"),
            )

            def _update_precompute_progress(current, total):
                job.set_progress(
                    "预计算历史白名单快照",
                    current,
                    total,
                    (45, 50),
                    lambda: (
                        current,
                        total,
                        f"预计算历史白名单快照（{current}/{total} 个时点）",
                    ),
                )

            manifest = _precompute_historical_scanner(
                bot,
                bot_id,
                side,
                req_timerange,
                req.timeframe,
                prepared_timerange=download_timerange,
                progress_callback=_update_precompute_progress,
            )
            job.append_log(
                "[HistoricalScanner] "
                f"候选市场 {manifest['candidate_count']} 个，"
                f"有效 4h 数据 {manifest['available_4h_count']} 个，"
                f"缺失 4h 数据 {manifest['missing_4h_count']} 个，"
                f"有效资金费率数据 {manifest['available_funding_count']} 个，"
                f"缺失资金费率数据 {manifest['missing_funding_count']} 个，"
                f"历史时点 {manifest['snapshot_count']} 个，"
                f"交易对并集 {len(manifest['selected_union'])} 个。\n"
            )
            job.set_progress(
                "历史名单预计算完成",
                1,
                1,
                (45, 50),
                lambda: (1, 1, "历史名单预计算完成"),
            )

            selected_pairs = manifest["selected_union"]
            trade_tasks = _make_download_tasks(
                selected_pairs,
                trade_timeframes,
                data_dir,
                download_timerange,
            )
            trade_config_data = json.loads(json.dumps(base_config))
            trade_config_data.setdefault("exchange", {})[
                "pair_whitelist"
            ] = selected_pairs
            ConfigService.write_json(trade_config, trade_config_data)
            job.set_progress(
                "阶段 2/2：准备历史入选交易对的回测周期数据",
                0,
                len(trade_tasks),
                (50, 95),
                _task_progress_probe(
                    trade_tasks, data_dir, "交易周期数据"
                ),
            )
            for timeframe in trade_timeframes:
                timeframe_tasks = [
                    task
                    for task in trade_tasks
                    if task["timeframe"] == timeframe
                ]
                ok, error = _run_scanner_download(
                    run_command,
                    trade_config,
                    data_dir,
                    timeframe_tasks,
                    download_timerange,
                    trading_mode,
                    "阶段 2/2",
                    candle_types=["futures"] if trading_mode == "futures" else None,
                )
                if not ok:
                    return {"success": False, "error": error}

            _check_cache.clear()
            screening_completed = _count_completed_tasks(screen_tasks, data_dir)
            trading_completed = _count_completed_tasks(trade_tasks, data_dir)
            job.append_log(
                "[DownloadSummary] "
                f"筛选阶段文件 {screening_completed}/{len(screen_tasks)}，"
                f"交易周期文件 {trading_completed}/{len(trade_tasks)}。\n"
            )
            return {
                "success": True,
                "skipped": False,
                "message": "两阶段动态白名单数据准备完成",
                "excluded_pairs": excluded_pairs,
                "candidate_count": manifest["candidate_count"],
                "available_4h_count": manifest["available_4h_count"],
                "missing_4h_count": manifest["missing_4h_count"],
                "available_funding_count": manifest["available_funding_count"],
                "missing_funding_count": manifest["missing_funding_count"],
                "selected_union_count": len(selected_pairs),
                "snapshot_count": manifest["snapshot_count"],
                "screening_files": len(screen_tasks),
                "screening_files_completed": screening_completed,
                "trading_files": len(trade_tasks),
                "trading_files_completed": trading_completed,
                "timerange": req_timerange,
            }

        run_pipeline_async(job, _scanner_pipeline)
        return {
            "job_id": job.job_id,
            "status": job.status,
            "skipped": False,
            "pipeline": "historical-screen-then-trade",
            "excluded_pairs": excluded_pairs,
        }

    local_check = _check_local_data(
        pairs,
        tf_list,
        download_timerange,
        exchange_name=exchange_name,
        trading_mode=trading_mode,
    )
    if local_check["all_covered"]:
        job = create_job(bot_id, kind="download")
        job.status = "success"
        job.stage = "已下载"
        job.percent = 100
        job.finished_at = time.time()
        job.elapsed = 0
        job.result = {
            "skipped": True,
            "message": "数据已完全覆盖，无需下载",
            "timerange": req_timerange,
            "excluded_pairs": excluded_pairs,
        }
        return {
            "job_id": job.job_id,
            "status": job.status,
            "skipped": True,
            "excluded_pairs": excluded_pairs,
        }

    job = create_job(bot_id, kind="download")
    if excluded_pairs:
        job.append_log(
            f"[Preflight] 已过滤 {len(excluded_pairs)} 个不支持的交易对。\n"
            + "".join(
                f"  {item['pair']}：{item['reason']}\n"
                for item in excluded_pairs[:50]
            )
        )
    download_tasks = _make_download_tasks(
        pairs, tf_list, data_dir, download_timerange
    )
    job.set_progress(
        "下载交易对 K 线数据",
        0,
        len(download_tasks),
        (0, 95),
        _task_progress_probe(download_tasks, data_dir, "下载数据"),
    )

    def _download_pipeline(run_command):
        ok, error = _run_scanner_download(
            run_command,
            config_path,
            data_dir,
            download_tasks,
            download_timerange,
            trading_mode,
            "下载数据",
            candle_types=["futures"] if trading_mode == "futures" else None,
        )
        if not ok:
            return {"success": False, "error": error}

        _check_cache.clear()
        for pair in pairs:
            for timeframe in tf_list:
                _merge_feather_files(pair, timeframe, data_dir)
        completed = _count_completed_tasks(download_tasks, data_dir)
        return {
            "success": True,
            "skipped": False,
            "message": "数据下载完成（仅补齐区间缺口）",
            "excluded_pairs": excluded_pairs,
            "downloaded_files": completed,
            "total_files": len(download_tasks),
            "timerange": req_timerange,
        }

    run_pipeline_async(job, _download_pipeline)
    return {
        "job_id": job.job_id,
        "status": job.status,
        "skipped": False,
        "excluded_pairs": excluded_pairs,
    }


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


@router.get("/{bot_id}/jobs/{job_id}/logs")
async def backtest_job_logs(bot_id: int, job_id: str, cursor: int = 0):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    return get_job_logs(job, cursor)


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

    timerange = req.timerange or _default_timerange()
    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        timerange=timerange,
        timeframe=req.timeframe,
        require_scanner_manifest=_scanner_config(bot, side) is not None,
    )
    config_path, excluded_pairs, cleanup_paths = _preflight_backtest_config(config_path)

    strategy_type = bot.get("strategyType") or "dca"
    strategy = strategy_class(strategy_type, side)
    if not strategy:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, f"未知策略类型: {strategy_type}/{side}")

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
    job.cleanup_paths.extend(cleanup_paths)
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
        "excluded_pairs": excluded_pairs,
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