# ══════════════════════════════════════════════════════════════
# 文件顶部：只定义一次
# ══════════════════════════════════════════════════════════════
import io
import json
import copy
import hashlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import re
import threading
import time
import zipfile
import pandas as pd
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from app.services.config_service import ConfigService, BASE_TEMPLATE
from app.services import backtest_job
from app.services.backtest_job import (
    create_job,
    get_job,
    get_job_logs,
    list_jobs,
    run_job_async,
    run_pipeline_async,
)
from app.services.bot_manager import BotManager
from app.core.crypto import decrypt_secret
from app.core.strategy_registry import strategy_class
from app.core.strategy_registry import get_strategy
from app.core.defaults import trend_filter_master_enabled
from config.settings import FREQTRADE_DIR, BASE_DIR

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

    # 如果没有 .bak 备份文件，无需合并，直接返回，避免无效读取/写入
    if not bak_path.exists():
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
            funding_tf = FUNDING_RATE_TIMEFRAME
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

            mark_tf = MARK_PRICE_TIMEFRAME
            local = _get_local_range(pair, mark_tf, data_dir, "mark")
            tolerance = max(_tf_to_seconds(mark_tf), 3600)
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
                "tf": mark_tf,
                "local": local,
                "covered": covered,
                "candle_type": "mark",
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


def _require_futures_backtest(bot: dict) -> None:
    """回测与历史数据下载目前仅支持合约模式。"""
    if str(bot.get("tradingMode") or "futures").lower() == "spot":
        raise HTTPException(
            400,
            "暂不支持 spot 回测，请将机器人切换为合约模式后再回测。",
        )


_MCAP_SUPPLY_CACHE_PATH = (
    FREQTRADE_DIR / "user_data" / "data" / "coingecko_supplies.json"
)
_MCAP_SUPPLY_CACHE_TTL = timedelta(hours=24)


def _coingecko_symbol_candidates(base: str) -> list[str]:
    """币安 base -> CoinGecko symbol 候选，与实盘 GridScanner._coingecko_symbols 同规则。"""
    base = str(base or "").upper()
    candidates = [base]
    stripped = re.sub(r"^(\d+M|1000)", "", base)
    if stripped and stripped != base:
        candidates.append(stripped)
    return candidates


def _fetch_circulating_supplies() -> dict[str, float] | None:
    """拉取 CoinGecko circulating_supply {CG_SYMBOL: float}，磁盘缓存 24h。

    历史市值代理 = 历史价 x 当前流通供应量；供应量日级变化，24h 缓存足够。
    失败返回 None（调用方决定报错或降级）。
    """
    try:
        cached = json.loads(_MCAP_SUPPLY_CACHE_PATH.read_text(encoding="utf-8"))
        fetched_at = datetime.fromisoformat(
            str(cached.get("fetched_at", "")).replace("Z", "+00:00")
        )
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        supplies = cached.get("supplies")
        if (
            datetime.now(timezone.utc) - fetched_at < _MCAP_SUPPLY_CACHE_TTL
            and isinstance(supplies, dict)
            and supplies
        ):
            return {
                str(key).upper(): float(value)
                for key, value in supplies.items()
            }
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    try:
        import requests

        resp = requests.get(
            "https://api.coingecko.com/api/v3/coins/markets",
            params={
                "vs_currency": "usd",
                "order": "market_cap_desc",
                "per_page": 250,
                "page": 1,
                "sparkline": "false",
            },
            timeout=15,
        )
        resp.raise_for_status()
        supplies = {}
        for coin in resp.json():
            sym = str(coin.get("symbol") or "").upper()
            supply = coin.get("circulating_supply")
            if not sym or supply is None:
                continue
            try:
                value = float(supply)
            except (TypeError, ValueError):
                continue
            if value > 0:
                supplies.setdefault(sym, value)
        if not supplies:
            return None
        _MCAP_SUPPLY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _MCAP_SUPPLY_CACHE_PATH.write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "supplies": supplies,
                }
            ),
            encoding="utf-8",
        )
        return supplies
    except Exception:
        return None


def _pair_mcap_supplies(
    pairs: list[str], supplies: dict[str, float]
) -> dict[str, float]:
    """币安 pair -> circulating supply；查不到的 pair 不进映射（选币时按排名 ∞ 排除）。"""
    result = {}
    for pair in pairs:
        base = str(pair).split("/")[0].split(":")[0]
        for cand in _coingecko_symbol_candidates(base):
            supply = supplies.get(cand)
            if supply is not None:
                result[pair] = supply
                break
    return result


def _require_historic_market_cap_support(bot: dict, side: str) -> None:
    """市值 TopN 已启用时，确保历史市值代理数据（流通供应量）可用。

    回测使用「已收盘价 x 当前流通供应量」在永续全集内排名，与实盘
    CoinGecko 全球榜语义不同（永续内 proxy TopN），manifest 中有标注。
    """
    settings = _scanner_filter_settings(bot, side)
    if settings and settings["mcap_top_n"] > 0 and _fetch_circulating_supplies() is None:
        raise HTTPException(
            400,
            "历史市值代理数据（CoinGecko 流通供应量）获取失败，无法应用市值 TopN 过滤。"
            "请稍后重试或将市值 TopN 设为 0。",
        )


_backtest_universe_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}
_backtest_preflight_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, dict]] = {}
_backtest_market_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_backtest_exchange_data_cache: dict[tuple[str, str], tuple[float, dict, dict]] = {}
FUNDING_RATE_TIMEFRAME = "1h"
LEGACY_FUNDING_RATE_TIMEFRAME = "8h"
MARK_PRICE_TIMEFRAME = "1h"


def _backtest_row_budget() -> int:
    try:
        return int(os.getenv("DCATP_BACKTEST_ROW_BUDGET", "5000000") or 0)
    except (TypeError, ValueError):
        return 5000000


def _estimate_backtest_candles(timeframe: str | None, timerange: str | None) -> int:
    target = _timerange_to_ts(timerange) if timerange else None
    tf_seconds = _tf_to_seconds(timeframe or "1m")
    if target is None or tf_seconds <= 0:
        return 0
    start, end = target
    return max(1, (end - start) // tf_seconds + 1)


def _snapshot_pair_counts(snapshot_path) -> dict[str, int]:
    if not snapshot_path:
        return {}
    path = Path(snapshot_path)
    if not path.is_file():
        return {}
    counts: dict[str, int] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                snapshot = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 常规模式 pairs list；累积最优模式 scores dict（{symbol: score}）
            pairs = snapshot.get("pairs")
            if isinstance(pairs, list):
                for pair in pairs:
                    if isinstance(pair, str):
                        counts[pair] = counts.get(pair, 0) + 1
                continue
            scores = snapshot.get("scores")
            if isinstance(scores, dict):
                for pair in scores:
                    if isinstance(pair, str):
                        counts[pair] = counts.get(pair, 0) + 1
    except OSError:
        return {}
    return counts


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


def _preflight_backtest_config(
    config_path: Path,
    timerange: str | None = None,
    timeframe: str | None = None,
) -> tuple[Path, list[dict], list[Path]]:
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

    row_budget = _backtest_row_budget()
    cap_info = None
    if row_budget > 0 and timerange:
        candles = _estimate_backtest_candles(
            timeframe or config.get("timeframe"), timerange
        )
        if candles > 0:
            max_pairs = max(1, row_budget // candles)
            if len(filtered_whitelist) > max_pairs:
                snapshot_path = custom_params.get("historical_scanner_snapshots")
                counts = _snapshot_pair_counts(snapshot_path)
                order = {pair: index for index, pair in enumerate(filtered_whitelist)}
                ranked = sorted(
                    filtered_whitelist,
                    key=lambda pair: (-counts.get(pair, 0), order[pair]),
                )
                kept_set = set(ranked[:max_pairs])
                kept = [pair for pair in filtered_whitelist if pair in kept_set]
                for pair in filtered_whitelist:
                    if pair not in kept_set:
                        excluded_reasons[pair] = (
                            f"回测内存保护：预估单次回测超过行数预算 {row_budget}"
                        )
                cap_info = {
                    "original_pairs": len(filtered_whitelist),
                    "kept_pairs": len(kept),
                    "dropped_pairs": len(filtered_whitelist) - len(kept),
                    "candles_per_pair": candles,
                    "row_budget": row_budget,
                }
                print(
                    "[backtest] 回测内存保护：币种 "
                    f"{len(filtered_whitelist)} -> {len(kept)}，"
                    f"单币约 {candles} 根 K 线，行数预算 {row_budget}"
                )
                filtered_whitelist = kept

    config.setdefault("exchange", {})["pair_whitelist"] = filtered_whitelist
    cleanup_paths = []
    if cap_info is not None:
        config["custom_params"] = custom_params
        custom_params["backtest_pair_cap"] = cap_info
    allowed_pairs = set(filtered_whitelist)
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
                            pair for pair in snapshot["pairs"] if pair in allowed_pairs
                        ]
                    elif isinstance(snapshot.get("scores"), dict):
                        snapshot["scores"] = {
                            pair: score
                            for pair, score in snapshot["scores"].items()
                            if pair in allowed_pairs
                        }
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
            json.dumps(config, ensure_ascii=True, indent=2), encoding="utf-8"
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
    # 登记回测实际使用的数据文件，供保留策略判断"近期使用"。
    # universe 中未入选的对只需要 4h 筛选数据；入选对需要交易周期 + 4h/1d + 资金费。
    try:
        data_dir = _get_data_dir(exchange_name, trading_mode)
        mark_tf = str(timeframe or config.get("timeframe") or "").lower()
        trade_tfs = sorted({t for t in (mark_tf, "4h", "1d") if t})
        stems = _usage_stems_for(
            filtered_whitelist,
            trade_tfs,
            data_dir,
            include_funding=trading_mode == "futures",
        )
        whitelist_set = set(filtered_whitelist)
        universe_extra = [
            pair
            for pair in (scanner_universe or [])
            if isinstance(pair, str) and pair not in whitelist_set
        ]
        stems.extend(_usage_stems_for(universe_extra, ["4h"], data_dir))
        _note_data_usage(data_dir, stems)
    except Exception as exc:
        print(f"[data-usage] 回测登记失败（不影响回测）: {exc}")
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


def _grid_grid_config(bot: dict) -> dict:
    config = bot.get("gridConfig") or {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except json.JSONDecodeError:
            return {}
    grid = config.get("grid", {}) if isinstance(config, dict) else {}
    return grid if isinstance(grid, dict) else {}


def _bot_pairs(bot: dict) -> list[str]:
    pairs = [
        item.get("name") if isinstance(item, dict) else item
        for item in (bot.get("pair") or [])
    ]
    return list(dict.fromkeys(pair for pair in pairs if isinstance(pair, str) and pair))


def _combo_profit_groups() -> list[dict]:
    path = BASE_DIR / "backend" / "config" / "combo_profit.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    groups = data.get("groups") if isinstance(data, dict) else []
    return groups if isinstance(groups, list) else []


def _combo_group_for_bot_ids(bot_ids: set[int]) -> dict | None:
    ids = {int(bot_id) for bot_id in bot_ids}
    for group in _combo_profit_groups():
        if not isinstance(group, dict):
            continue
        if group.get("enabled") is False:
            continue
        group_ids = set()
        for item in group.get("bot_ids") or []:
            try:
                group_ids.add(int(item))
            except (TypeError, ValueError):
                continue
        if ids and ids <= group_ids:
            return group
    return None


def _hedge_peer_bot(bot: dict, bot_id: int) -> tuple[int | None, dict | None]:
    grid = _grid_grid_config(bot)
    peer_id = grid.get("hedge_peer_id")
    try:
        peer_id = int(peer_id) if peer_id not in (None, "") else None
    except (TypeError, ValueError):
        peer_id = None
    if peer_id and peer_id != bot_id:
        peer = BotManager.get(peer_id)
        if isinstance(peer, dict) and _grid_grid_config(peer).get("hedge_mode"):
            return peer_id, peer
    group = str(grid.get("hedge_group") or "").strip()
    my_side = str(grid.get("hedge_side") or "").lower()
    want_side = "short" if my_side == "long" else "long"
    for item in BotManager.list_all(include_draft=False):
        item_id = item.get("id") or item.get("bot_id")
        try:
            item_id = int(item_id)
        except (TypeError, ValueError):
            continue
        if item_id == bot_id:
            continue
        peer = BotManager.get(item_id)
        if not isinstance(peer, dict):
            continue
        peer_grid = _grid_grid_config(peer)
        if not peer_grid.get("hedge_mode"):
            continue
        if str(peer_grid.get("hedge_group") or "") != group:
            continue
        if str(peer_grid.get("hedge_side") or "").lower() != want_side:
            continue
        return item_id, peer
    return None, None


def _hedge_backtest_plan(bot: dict, bot_id: int) -> dict:
    """返回对冲回测/下载计划；非对冲返回 mode=single。"""
    grid = _grid_grid_config(bot)
    if not grid.get("hedge_mode"):
        return {"mode": "single"}
    peer_id, peer = _hedge_peer_bot(bot, bot_id)
    if peer is None:
        pairs = _bot_pairs(bot) or []
        return {
            "mode": "single",
            "hedge": {
                "bot_id": bot_id,
                "side": grid.get("hedge_side") or "long",
                "joint_switch": bool(grid.get("hedge_joint_switch", False)),
                "pair": pairs[0] if pairs else None,
                "missing_peer": True,
            },
        }

    my_side = str(grid.get("hedge_side") or "long").lower()
    peer_side = "short" if my_side == "long" else "long"
    legs = [
        {"bot_id": bot_id, "bot": bot, "side": my_side, "label": f"{bot.get('name') or bot_id}-{my_side}"},
        {"bot_id": peer_id, "bot": peer, "side": peer_side, "label": f"{peer.get('name') or peer_id}-{peer_side}"},
    ]
    both_switch = all(
        bool((_grid_grid_config(leg["bot"]).get("hedge_joint_switch", False)))
        for leg in legs
    )
    combo_group = _combo_group_for_bot_ids({leg["bot_id"] for leg in legs})
    target_profit = _safe_float((combo_group or {}).get("target_profit"), 0.0)
    combo_close_enabled = combo_group is not None and target_profit > 0
    switch_enabled = bool(combo_close_enabled and both_switch)
    if switch_enabled:
        mode_label = "joint_switch"
    elif combo_close_enabled:
        mode_label = "combo_close_only"
    else:
        mode_label = "fixed_shared"
    mode = "joint" if switch_enabled else "fixed"
    pair = _bot_pairs(bot) or _bot_pairs(peer) or []
    return {
        "mode": mode,
        "hedge": {
            "group_id": (combo_group or {}).get("id"),
            "group_name": (combo_group or {}).get("name"),
            "target_profit": target_profit if combo_close_enabled else 0.0,
            "pair": pair[0] if pair else None,
            "joint_switch": switch_enabled,
            "both_switch": both_switch,
            "combo_close_enabled": combo_close_enabled,
            "switch_enabled": switch_enabled,
            "mode_label": mode_label,
            "shared_wallet": True,
            "legs": legs,
        },
    }


def _grid_trend_filter_enabled(bot: dict) -> bool:
    """网格策略的趋势过滤（防逼空/防暴跌）是否开启；开启时回测需要 4h 数据。

    完全耦合：与 EMA 结构层共用同一总开关（任一子层开启即视为开启，
    与策略侧 _trend_filter_master_enabled 同口径）。
    """
    if (bot.get("strategyType") or "dca") != "grid":
        return False
    trend_cfg = _grid_grid_config(bot).get("trend_filter")
    return trend_filter_master_enabled(trend_cfg)


def _grid_ema_filter_enabled(bot: dict) -> bool:
    """网格策略的 EMA 结构过滤是否开启；EMA100@4h 需要约 17 天预热。

    完全耦合：随趋势过滤总开关一并启用，不再单独看 ema_enable。
    """
    return _grid_trend_filter_enabled(bot)


def _grid_daily_filter_enabled(bot: dict) -> bool:
    """网格策略的日线趋势过滤是否开启；EMA50@1d 需要约 90 天预热。

    完全耦合：随趋势过滤总开关一并启用，不再单独看 daily_enable。
    """
    return _grid_trend_filter_enabled(bot)


def _grid_range_warmup_days(bot: dict, side: str | None = None) -> int:
    # 多因子筛选回测需 150 根已收盘 4h（≈25 天）供 EMA100 预热，与实盘 limit=150 一致
    scanner_warmup = 26 if _scanner_config(bot, side) else 0
    # 趋势过滤依赖 4h 指标（动量窗口约 30~50 根 ≈ 5~9 天；EMA100 需 ≈17 天），
    # 日线 EMA50 需 ≈90 天预热，预留足够预热保证回测开局指标可用
    if _grid_ema_filter_enabled(bot):
        trend_warmup = 20
    else:
        trend_warmup = 15 if _grid_trend_filter_enabled(bot) else 0
    daily_warmup = 90 if _grid_daily_filter_enabled(bot) else 0
    if (bot.get("strategyType") or "dca") != "grid":
        return max(scanner_warmup, trend_warmup, daily_warmup)
    grid_config = bot.get("gridConfig") or {}
    if isinstance(grid_config, str):
        try:
            grid_config = json.loads(grid_config)
        except json.JSONDecodeError:
            return max(scanner_warmup, trend_warmup, daily_warmup)
    grid = grid_config.get("grid", {}) if isinstance(grid_config, dict) else {}
    if not isinstance(grid, dict):
        return max(scanner_warmup, trend_warmup, daily_warmup)
    mode_days = {"aggressive": 7, "moderate": 30, "conservative": 90}
    return max(
        scanner_warmup,
        trend_warmup,
        daily_warmup,
        mode_days.get(str(grid.get("smart_range_mode", "")).lower(), 0),
    )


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


def _download_timeframes(
    bot: dict, side: str, timeframe: str, scanner_active: bool | None = None
) -> list[str]:
    timeframes = [timeframe, *_get_htf_timeframes(bot, side=side)]
    if _grid_range_warmup_days(bot, side):
        timeframes.append("1d")
    if (_scanner_config(bot, side) is not None) if scanner_active is None else scanner_active:
        timeframes.append("4h")
    # 网格趋势过滤（防逼空/防暴跌）与 EMA 结构过滤依赖 4h K 线，需随回测周期一并下载
    if _grid_trend_filter_enabled(bot) or _grid_ema_filter_enabled(bot):
        timeframes.append("4h")
    return list(dict.fromkeys(tf for tf in timeframes if tf))


def _scanner_selection_identity(scanner) -> dict:
    """快照选币身份白名单：只收真正影响历史选币结果的字段。

    以前整份 grid 配置进哈希，改 time_stop/elastic_slots/趋势过滤等交易参数
    也会使快照失效并用当时数据重算，选币漂移导致历史回测不可复现。
    白名单须覆盖所有选币消费点（hedge/accumulate/targets/smart_range_mode
    与 filters 的 volume/mcap TopN）；smart_range_mode 本身只影响运行时
    区间边界计算（不进快照），保留进身份是保守做法，切换区间策略时最多
    多重算一次。新增任何影响选币的字段必须同步加进这里。
    """
    if not isinstance(scanner, dict):
        return {}

    def _int(key):
        try:
            return int(float(scanner.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _float(key):
        try:
            return float(scanner.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    return {
        "hedge_mode": bool(scanner.get("hedge_mode", False)),
        "scanner_enabled": bool(scanner.get("scanner_enabled", False)),
        "dynamic_whitelist": bool(scanner.get("dynamic_whitelist", False)),
        "dynamic_whitelist_interval_hours": _float("dynamic_whitelist_interval_hours"),
        "scanner_accumulate": bool(scanner.get("scanner_accumulate", False)),
        "scanner_target_long": _int("scanner_target_long"),
        "scanner_target_short": _int("scanner_target_short"),
        "smart_range_mode": str(scanner.get("smart_range_mode", "") or "").lower(),
    }


def _file_content_signature(path: Path) -> list:
    """数据文件内容签名 [文件名, 大小, sha256]；文件缺失时后两项为 None。

    以前只用 size+mtime，重下载修正同尺寸内容可能撞签名、反之同内容
    重下载又会白白失效。内容哈希保证签名只随真实数据变化。
    """
    try:
        stat = path.stat()
    except OSError:
        return [path.name, None, None]
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return [path.name, None, None]
    return [path.name, stat.st_size, digest.hexdigest()]


def _mcap_supply_cache_fetched_at() -> str | None:
    """读取 CoinGecko 供应量缓存的拉取时间（manifest 溯源用），无缓存返回 None。"""
    try:
        cached = json.loads(_MCAP_SUPPLY_CACHE_PATH.read_text(encoding="utf-8"))
        fetched_at = cached.get("fetched_at")
        return str(fetched_at) if fetched_at else None
    except (OSError, json.JSONDecodeError):
        return None


def _scanner_manifest_index_identity(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> dict:
    scanner = _scanner_config(bot, side) or {}
    scanner_identity = _scanner_selection_identity(scanner)
    return {
        "version": 3,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": str(bot.get("tradingMode") or "futures").lower(),
        "scanner": scanner_identity,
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
    scanner_identity = _scanner_selection_identity(scanner)
    settings = _scanner_filter_settings(bot, side) or {}
    data_signature = []
    # 4h 参与选币打分、1d 参与 smart_range 区间边界，两者内容变化都须使快照失效
    candle_specs = [("4h", trading_mode), ("1d", trading_mode)]
    for pair in pairs:
        stem = _pair_to_filename(pair)
        for tf, candle_type in candle_specs:
            path = data_dir / f"{stem}-{tf}-{candle_type}.feather"
            data_signature.append(_file_content_signature(path))
    if settings.get("mcap_top_n"):
        # 市值代理依赖流通供应量：用供应量值内容哈希进签名（非缓存文件 stat），
        # 缓存文件被重写但数值不变时不误失效，数值变化时必然失效重算。
        try:
            supplies_cached = json.loads(
                _MCAP_SUPPLY_CACHE_PATH.read_text(encoding="utf-8")
            ).get("supplies") or {}
        except (OSError, json.JSONDecodeError):
            supplies_cached = {}
        supplies_digest = hashlib.sha256(
            json.dumps(supplies_cached, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        data_signature.append([_MCAP_SUPPLY_CACHE_PATH.name, supplies_digest])
    identity = {
        "version": 3,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": trading_mode,
        "scanner": scanner_identity,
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


def _funding_data_signature(pairs: list[str], data_dir: Path, include_funding: bool) -> list:
    """资金费率 feather 文件指纹：funding 参与选币打分，数据更新须使快照复用失效。"""
    if not include_funding:
        return []
    signature = []
    for pair in pairs:
        stem = _pair_to_filename(pair)
        for tf in (LEGACY_FUNDING_RATE_TIMEFRAME, FUNDING_RATE_TIMEFRAME):
            path = data_dir / f"{stem}-{tf}-funding_rate.feather"
            signature.append(_file_content_signature(path))
    return signature


def _selection_store_path(selection_identity: dict) -> Path:
    """跨 timerange 的按 cutoff 选币结果存储路径。

    identity 只含选币相关字段（scanner/filters/方向/数量/数据指纹），
    不含 timerange/bot_id/策略参数——改区间或策略配置可复用，
    数据文件更新则整体失效重算。
    """
    key = hashlib.sha256(
        json.dumps(selection_identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return (
        FREQTRADE_DIR
        / "user_data"
        / "backtest_results"
        / "historical_scanner"
        / f"selections_{key}.json"
    )


def _load_selection_store(path: Path, selection_identity: dict) -> dict:
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if store.get("version") != 4 or store.get("identity") != selection_identity:
        return {}
    cutoffs = store.get("cutoffs")
    if not isinstance(cutoffs, dict):
        return {}
    # 值为 pairs list（常规模式）或 scores dict（累积最优模式 {symbol: score}）
    normalized = {}
    for cutoff, value in cutoffs.items():
        if isinstance(value, dict):
            normalized[str(cutoff)] = {
                str(sym): float(score)
                for sym, score in value.items()
                if isinstance(score, (int, float))
            }
        elif isinstance(value, list):
            normalized[str(cutoff)] = [
                str(pair) for pair in value if isinstance(pair, str)
            ]
    return normalized


def _save_selection_store(path: Path, selection_identity: dict, cutoffs: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {
                "version": 4,
                "identity": selection_identity,
                "cutoffs": cutoffs,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _load_scanner_market_data(
    pairs: list[str], data_dir: Path, candle_type: str, include_funding: bool
) -> tuple[dict, dict, dict]:
    """加载全市场 4h K 线与可选资金费率 feather，主进程与并行 worker 共用。"""
    frames = {}
    funding_frames_1h = {}
    funding_frames_8h = {}
    for pair in pairs:
        stem = _pair_to_filename(pair)
        candle_path = data_dir / f"{stem}-4h-{candle_type}.feather"
        try:
            frame = pd.read_feather(candle_path)
        except (OSError, ValueError):
            continue
        if not frame.empty:
            frames[pair] = frame
        if include_funding:
            funding_1h_path = (
                data_dir / f"{stem}-{FUNDING_RATE_TIMEFRAME}-funding_rate.feather"
            )
            funding_8h_path = (
                data_dir
                / f"{stem}-{LEGACY_FUNDING_RATE_TIMEFRAME}-funding_rate.feather"
            )
            loaded = False
            try:
                funding_frame = pd.read_feather(funding_1h_path)
                if not funding_frame.empty:
                    funding_frames_1h[pair] = funding_frame
                    loaded = True
            except (OSError, ValueError):
                pass
            if not loaded:
                try:
                    funding_frame = pd.read_feather(funding_8h_path)
                    if not funding_frame.empty:
                        funding_frames_8h[pair] = funding_frame
                except (OSError, ValueError):
                    pass
    return frames, funding_frames_1h, funding_frames_8h


# ── 预计算并行 worker（spawn 进程，各自独立加载数据，纯本地计算无 API 调用）──
_SCANNER_WORKER_FRAMES = None
_SCANNER_WORKER_FUNDING_1H = None
_SCANNER_WORKER_FUNDING_8H = None
_SCANNER_WORKER_PARAMS = None
_SCANNER_WORKER_HFR_PREPARED = None
_SCANNER_WORKER_SELECT = None
_SCANNER_WORKER_DIRECTION_SCORES = None
_SCANNER_WORKER_VIEWS = None
_SCANNER_WORKER_FV1H = None
_SCANNER_WORKER_FV8H = None


def _scanner_worker_init(
    data_dir: str,
    candle_type: str,
    pairs: list[str],
    include_funding: bool,
    params: dict,
) -> None:
    global _SCANNER_WORKER_FRAMES, _SCANNER_WORKER_FUNDING_1H
    global _SCANNER_WORKER_FUNDING_8H, _SCANNER_WORKER_PARAMS
    global _SCANNER_WORKER_SELECT, _SCANNER_WORKER_DIRECTION_SCORES
    global _SCANNER_WORKER_HFR_PREPARED
    global _SCANNER_WORKER_VIEWS, _SCANNER_WORKER_FV1H, _SCANNER_WORKER_FV8H
    if str(FREQTRADE_DIR) not in sys.path:
        sys.path.insert(0, str(FREQTRADE_DIR))
    # 确保 user_data.strategies 为最新同步版本（根目录 strategies/ 为事实来源）
    try:
        from app.core.strategy_sync import sync_strategies
        sync_strategies()
    except Exception:
        pass
    from user_data.strategies.HistoricalScanner import (
        historical_direction_scores,
        historical_funding_rates_prepared,
        prepare_scan_views,
        select_historical_candidates,
    )

    _SCANNER_WORKER_HFR_PREPARED = (
        historical_funding_rates_prepared if include_funding else None
    )
    _SCANNER_WORKER_SELECT = select_historical_candidates
    _SCANNER_WORKER_DIRECTION_SCORES = historical_direction_scores
    _SCANNER_WORKER_FRAMES, _SCANNER_WORKER_FUNDING_1H, _SCANNER_WORKER_FUNDING_8H = (
        _load_scanner_market_data(
            pairs, Path(data_dir), candle_type, include_funding
        )
    )
    _SCANNER_WORKER_VIEWS = prepare_scan_views(_SCANNER_WORKER_FRAMES)
    _SCANNER_WORKER_FV1H = (
        prepare_scan_views(
            _SCANNER_WORKER_FUNDING_1H,
            timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if include_funding
        else {}
    )
    _SCANNER_WORKER_FV8H = (
        prepare_scan_views(
            _SCANNER_WORKER_FUNDING_8H,
            timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if include_funding
        else {}
    )
    _SCANNER_WORKER_PARAMS = params


def _scanner_worker_select(task: tuple[str, str]) -> tuple[str, list[str]]:
    """计算单个 cutoff 的选币结果；与主进程顺序路径逐字同口径。"""
    cutoff, as_of_iso = task
    as_of = pd.Timestamp(as_of_iso)
    params = _SCANNER_WORKER_PARAMS
    rates = {}
    if _SCANNER_WORKER_HFR_PREPARED is not None:
        rates.update(
            _SCANNER_WORKER_HFR_PREPARED(
                _SCANNER_WORKER_FV8H,
                as_of,
                timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
            )
        )
        rates.update(
            _SCANNER_WORKER_HFR_PREPARED(
                _SCANNER_WORKER_FV1H,
                as_of,
                timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
            )
        )
    if params.get("accumulate"):
        # 累积最优：返回 {symbol: score} 分数表（top score_keep，>=35），
        # 白名单组装由策略侧按持仓钉住口径逐 cutoff 演化
        return cutoff, _SCANNER_WORKER_DIRECTION_SCORES(
            _SCANNER_WORKER_FRAMES,
            as_of,
            volume_top_n=params["volume_top_n"],
            direction=params["direction"],
            funding_rates=rates,
            mcap_top_n=params["mcap_top_n"],
            mcap_supplies=params["mcap_supplies"],
            prepared=_SCANNER_WORKER_VIEWS,
            min_score=35.0,
            keep=params.get("score_keep"),
        )
    selected = _SCANNER_WORKER_SELECT(
        _SCANNER_WORKER_FRAMES,
        as_of,
        volume_top_n=params["volume_top_n"],
        target_count=params["target_count"],
        direction=params["direction"],
        hedge=params["hedge"],
        funding_rates=rates,
        mcap_top_n=params["mcap_top_n"],
        mcap_supplies=params["mcap_supplies"],
        prepared=_SCANNER_WORKER_VIEWS,
    )
    return cutoff, selected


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
    # 确保 user_data.strategies 为最新同步版本（根目录 strategies/ 为事实来源）
    try:
        from app.core.strategy_sync import sync_strategies
        sync_strategies()
    except Exception:
        pass
    if str(bot.get("tradingMode") or "futures").lower() == "futures":
        from user_data.strategies.HistoricalScanner import (
            historical_direction_scores,
            historical_funding_rates,
            historical_funding_rates_prepared,
            prepare_scan_views,
            select_historical_candidates,
        )
    else:
        from user_data.strategies.HistoricalScanner import (
            historical_direction_scores,
            prepare_scan_views,
            select_historical_candidates,
        )

        historical_funding_rates = None
        historical_funding_rates_prepared = None

    data_dir = _get_data_dir(
        "binance", str(bot.get("tradingMode") or "futures").lower()
    )
    candle_type = data_dir.name
    frames, funding_frames_1h, funding_frames_8h = _load_scanner_market_data(
        pairs, data_dir, candle_type, historical_funding_rates is not None
    )
    if not frames:
        raise HTTPException(
            400,
            "筛选阶段没有可用的 4h 历史数据，请先检查交易所下载日志和候选市场数据覆盖。",
        )
    # 向量化预计算视图：每币一次性构建，逐 cutoff 走 searchsorted（结果与 pandas 路径一致）
    scan_views = prepare_scan_views(frames)
    funding_views_1h = (
        prepare_scan_views(
            funding_frames_1h,
            timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if historical_funding_rates is not None
        else {}
    )
    funding_views_8h = (
        prepare_scan_views(
            funding_frames_8h,
            timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if historical_funding_rates is not None
        else {}
    )

    scanner = _scanner_config(bot, side) or {}
    settings = _scanner_filter_settings(bot, side) or {}
    hedge = bool(scanner.get("hedge_mode"))
    direction = "SHORT" if side == "short" else "LONG"
    # 「累积最优」模式：逐 cutoff 只存分数表（top score_keep，>=35），
    # 白名单由策略侧按持仓钉住口径演化，与实盘 dynamic_whitelist_scan 同口径
    accumulate = bool(scanner.get("scanner_accumulate")) and not hedge
    try:
        accumulate_cap = max(1, int(bot.get("maxOpenTrades") or 1))
    except (TypeError, ValueError):
        accumulate_cap = 1
    score_keep = max(8, accumulate_cap * 2) if accumulate else 0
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

    mcap_top_n = int(settings.get("mcap_top_n", 0) or 0)
    mcap_supplies = None
    if mcap_top_n > 0:
        supplies = _fetch_circulating_supplies()
        if supplies is None:
            raise HTTPException(
                400,
                "历史市值代理数据（CoinGecko 流通供应量）获取失败，无法应用市值 TopN 过滤。"
                "请稍后重试或将市值 TopN 设为 0。",
            )
        mcap_supplies = _pair_mcap_supplies(pairs, supplies)

    selection_identity = {
        "version": 4,
        "side": identity["side"],
        "trading_mode": identity["trading_mode"],
        "scanner": identity["scanner"],
        "filters": identity["filters"],
        "pairs": sorted(pairs),
        "data": identity["data"],
        "funding_data": _funding_data_signature(
            pairs, data_dir, historical_funding_rates is not None
        ),
        "direction": direction,
        "hedge": hedge,
        "target_count": target_count,
        "accumulate": accumulate,
        "accumulate_cap": accumulate_cap if accumulate else 0,
        "score_keep": score_keep,
        "volume_top_n": settings.get("volume_top_n", 200),
        "mcap_top_n": mcap_top_n,
    }
    selection_store_path = _selection_store_path(selection_identity)
    stored_cutoffs = _load_selection_store(selection_store_path, selection_identity)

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
    steps = []
    cursor = epoch + timedelta(seconds=first_step)
    while cursor <= end:
        as_of = pd.Timestamp(cursor)
        steps.append((as_of, as_of.floor("4h").isoformat()))
        cursor += step

    pending = [
        (cutoff, as_of.isoformat())
        for as_of, cutoff in steps
        if cutoff not in stored_cutoffs
    ]

    def _compute_selection(as_of: pd.Timestamp) -> list[str]:
        rates = {}
        if historical_funding_rates_prepared is not None:
            rates.update(
                historical_funding_rates_prepared(
                    funding_views_8h,
                    as_of,
                    timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
                )
            )
            rates.update(
                historical_funding_rates_prepared(
                    funding_views_1h,
                    as_of,
                    timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
                )
            )
        if accumulate:
            return historical_direction_scores(
                frames,
                as_of,
                volume_top_n=settings.get("volume_top_n", 200),
                direction=direction,
                funding_rates=rates,
                mcap_top_n=mcap_top_n,
                mcap_supplies=mcap_supplies,
                prepared=scan_views,
                min_score=35.0,
                keep=score_keep,
            )
        return select_historical_candidates(
            frames,
            as_of,
            volume_top_n=settings.get("volume_top_n", 200),
            target_count=target_count,
            direction=direction,
            hedge=hedge,
            funding_rates=rates,
            mcap_top_n=mcap_top_n,
            mcap_supplies=mcap_supplies,
            prepared=scan_views,
        )

    if pending:
        worker_params = {
            "volume_top_n": settings.get("volume_top_n", 200),
            "target_count": target_count,
            "direction": direction,
            "hedge": hedge,
            "mcap_top_n": mcap_top_n,
            "mcap_supplies": mcap_supplies,
            "accumulate": accumulate,
            "score_keep": score_keep,
        }
        workers = min(
            int(os.getenv("DCATP_SCANNER_PRECOMPUTE_WORKERS", "4") or 4),
            os.cpu_count() or 1,
        )
        computed = {}
        done = 0
        if workers > 1 and len(pending) > 1:
            import multiprocessing

            try:
                context = multiprocessing.get_context("spawn")
                with context.Pool(
                    processes=workers,
                    initializer=_scanner_worker_init,
                    initargs=(
                        str(data_dir),
                        candle_type,
                        pairs,
                        historical_funding_rates is not None,
                        worker_params,
                    ),
                ) as pool:
                    for cutoff, selected in pool.imap_unordered(
                        _scanner_worker_select, pending, chunksize=4
                    ):
                        computed[cutoff] = selected
                        stored_cutoffs[cutoff] = selected
                        done += 1
                        if progress_callback is not None:
                            progress_callback(done, len(pending))
            except Exception as exc:
                print(
                    f"[HistoricalScanner] 并行预计算失败，回退顺序计算: {exc}"
                )
        for cutoff, as_of_iso in pending:
            if cutoff in computed:
                continue
            selected = _compute_selection(pd.Timestamp(as_of_iso))
            computed[cutoff] = selected
            stored_cutoffs[cutoff] = selected
            done += 1
            if progress_callback is not None:
                progress_callback(done, len(pending))

    snapshots = []
    selected_union = set()
    for as_of, cutoff in steps:
        selected = stored_cutoffs.get(cutoff, [])
        if accumulate:
            snapshots.append(
                json.dumps(
                    {"timestamp": as_of.isoformat(), "scores": selected},
                    separators=(",", ":"),
                )
            )
        else:
            snapshots.append(
                json.dumps(
                    {"timestamp": as_of.isoformat(), "pairs": selected},
                    separators=(",", ":"),
                )
            )
        # 累积模式 selected 为 {symbol: score} dict，update 取键即得币种集合
        selected_union.update(selected)
    if not selected_union:
        raise HTTPException(
            400,
            "所选回测区间内多因子筛选没有选出可交易对，无法准备交易周期数据。",
        )

    _save_selection_store(selection_store_path, selection_identity, stored_cutoffs)

    snapshots_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_snapshots = snapshots_path.with_suffix(".jsonl.tmp")
    temporary_snapshots.write_text("\n".join(snapshots) + "\n", encoding="utf-8")
    os.replace(temporary_snapshots, snapshots_path)
    manifest = {
        "version": 3,
        "identity": identity,
        "source": "local Freqtrade feather cache (4h OHLCV; optional historical funding)",
        "candidate_pairs": pairs,
        "candidate_count": len(pairs),
        "available_4h_count": len(frames),
        "missing_4h_count": len(pairs) - len(frames),
        "available_funding_count": len(
            set(funding_frames_1h) | set(funding_frames_8h)
        ),
        "missing_funding_count": (
            max(
                0,
                len(pairs) - len(set(funding_frames_1h) | set(funding_frames_8h)),
            )
            if historical_funding_rates is not None
            else 0
        ),
        "selected_union": sorted(selected_union),
        "snapshot_count": len(snapshots),
        "snapshot_path": str(snapshots_path),
        "market_cap_filter": (
            "proxy_price_x_supply_within_perp_universe"
            if settings.get("mcap_top_n")
            else "disabled"
        ),
        # 溯源/冻结：本次选币实际使用的流通供应量（pair→supply）随 manifest 落盘，
        # 配置准备阶段复用此冻结值而非重拉当前值，保证同快照可复现；
        # fetched_at 记录拉取时点（CoinGecko 缓存时间），供报告审计。
        "mcap_supplies": mcap_supplies or {},
        "mcap_supplies_fetched_at": _mcap_supply_cache_fetched_at() if mcap_top_n > 0 else None,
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
    scanner_manifest: dict | None = None,
    force_fixed_pairs: list[str] | None = None,
    disable_scanner: bool = False,
) -> Path:
    """Create an isolated scanner backtest config without widening the live whitelist."""
    _require_futures_backtest(bot)
    ConfigService.generate_configs(bot_id, _build_config_for_backtest(bot))
    live_config_path = _require_config_path(bot, bot_id, side)

    if force_fixed_pairs is not None:
        if not force_fixed_pairs:
            raise HTTPException(400, "对冲固定单币回测缺少可用交易对。")
        config = ConfigService.read_json(live_config_path)
        config.setdefault("exchange", {})["pair_whitelist"] = list(force_fixed_pairs)
        custom_params = config.setdefault("custom_params", {})
        custom_params.pop("historical_scanner_universe", None)
        custom_params.pop("historical_scanner_snapshots", None)
        custom_params.pop("historical_mcap_supplies", None)
        if disable_scanner:
            strategy_cfg = custom_params.get("config")
            if isinstance(strategy_cfg, dict):
                grid = strategy_cfg.get("grid") if isinstance(strategy_cfg.get("grid"), dict) else strategy_cfg
                if isinstance(grid, dict):
                    grid["scanner_enabled"] = False
                    grid["dynamic_whitelist"] = False
                    grid["hedge_mode"] = False
                    grid["pair_tp_enabled"] = False
            grid_cfg = custom_params.get("grid")
            if isinstance(grid_cfg, dict):
                grid_cfg["scanner_enabled"] = False
                grid_cfg["dynamic_whitelist"] = False
                grid_cfg["hedge_mode"] = False
                grid_cfg["pair_tp_enabled"] = False
        for pairlist in config.get("pairlists", []):
            if isinstance(pairlist, dict) and pairlist.get("method") == "StaticPairList":
                pairlist["allow_inactive"] = True
        exchange_config = config.setdefault("exchange", {})
        exchange_config["key"] = ""
        exchange_config["secret"] = ""
        exchange_config.pop("password", None)
        backtest_path = live_config_path.with_name(
            f"{live_config_path.stem}_fixed_backtest.json"
        )
        ConfigService.write_json(backtest_path, config)
        return backtest_path

    if _scanner_config(bot, side) is None:
        return live_config_path

    config = ConfigService.read_json(live_config_path)
    manifest = scanner_manifest
    if manifest is None and timerange and timeframe:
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
    else:
        custom_params.pop("historical_scanner_universe", None)
        custom_params.pop("historical_scanner_snapshots", None)
    # 市值 TopN 启用时注入流通供应量映射，供策略侧 fallback 重算路径。
    # 优先复用 manifest 冻结值（与预计算选币同一组供应量，跨缓存刷新也可复现）；
    # 仅旧 manifest 无冻结值时才拉当前 CoinGecko 缓存补齐。
    settings = _scanner_filter_settings(bot, side)
    if settings and settings["mcap_top_n"] > 0:
        supply_pairs = (
            manifest["candidate_pairs"]
            if manifest
            else exchange_config["pair_whitelist"]
        )
        frozen_supplies = manifest.get("mcap_supplies") if manifest else None
        if isinstance(frozen_supplies, dict) and frozen_supplies:
            custom_params["historical_mcap_supplies"] = {
                pair: frozen_supplies[pair]
                for pair in supply_pairs
                if pair in frozen_supplies
            }
        else:
            supplies = _fetch_circulating_supplies()
            custom_params["historical_mcap_supplies"] = (
                _pair_mcap_supplies(supply_pairs, supplies) if supplies else {}
            )
    else:
        custom_params.pop("historical_mcap_supplies", None)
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
    hedge_legs: Optional[list[dict]] = None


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
        curve = df.groupby("date")["total_quote"].sum().sort_index()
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

    # Create a dict to merge balances by timestamp
    merged: dict = {}

    for point in long_curve:
        ts = _safe_float(point.get("time", 0), 0)
        if ts > 0:
            merged[ts] = merged.get(ts, 0.0) + _safe_float(point.get("balance", 0), 0)

    for point in short_curve:
        ts = _safe_float(point.get("time", 0), 0)
        if ts > 0:
            merged[ts] = merged.get(ts, 0.0) + _safe_float(point.get("balance", 0), 0)

    # Convert back to list and sort by time
    result = [
        {"time": ts, "balance": round(balance, 4)}
        for ts, balance in sorted(merged.items())
    ]
    return result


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
        ("累计手续费", f"{_report_number(total_fees, 4)} USDT"),
        ("累计资金费", f"{_report_number(total_funding, 6)} USDT"),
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
            f"手续费合计: {_report_number(_trade_orders_fee_usdt(trade), 6)} USDT",
            f"资金费: {_report_number(trade.get('funding_fees'), 6)} USDT",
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
        if switch_enabled:
            mode_text = "共享钱包双腿 + 联合止盈平仓 + 换币仿真"
            switch_text = "已启用"
        elif combo_close_enabled:
            mode_text = "共享钱包双腿 + 联合止盈平仓（不换币）"
            switch_text = "未启用"
        else:
            mode_text = "共享钱包双腿固定单币（不模拟联合止盈/换币）"
            switch_text = "未启用"
        lines.extend([
            "",
            "【对冲回测】",
            "-" * 72,
            "- 模式: 单策略共享钱包双腿（同一钱包/时钟/风险敞口，非两次回测合并）",
            f"- 执行模式: {mode_text}",
            f"- 联合止盈换币: {switch_text}",
            f"- 联合止盈平仓: {'已启用' if combo_close_enabled else '未启用'}",
            f"- 临时配置回测: {'是（草稿配置，未创建机器人）' if hedge_meta.get('temporary') else '否'}",
            f"- 对冲组: {hedge_meta.get('group_name') or hedge_meta.get('group_id') or '-'}",
            f"- 固定交易对: {hedge_meta.get('pair') or '-'}",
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
            lines.append(
                f"- 联合止盈仿真: 目标 {_report_number(replay.get('target_profit'), 2)} USDT，"
                f"触发 {_report_number(replay.get('trigger_count'), 0)} 次"
            )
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
                lines.append(
                    f"  · #{_report_number(event.get('index'), 0)} "
                    f"{_report_timestamp_ms(event.get('timestamp'))} "
                    f"本轮利润 {_report_number(event.get('round_profit'), 2)} USDT | "
                    f"多腿 {'空仓' if long_state.get('flat') else '持仓'} "
                    f"({long_state.get('current_pair') or '-'}) | "
                    f"空腿 {'空仓' if short_state.get('flat') else '持仓'} "
                    f"({short_state.get('current_pair') or '-'}) | "
                    f"{switch_note}"
                )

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
@router.post("/{bot_id}/backtest")
async def run_backtest(bot_id: int, req: BacktestRequest):
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    # 对冲机器人：同步接口与 /backtest/start 行为一致，走双腿关联回测（返回 job 信息）
    timerange = req.timerange or _default_timerange()
    if req.hedge_legs:
        return _start_temp_hedge_backtest(bot_id, req, req.hedge_legs, timerange)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    if hedge_plan.get("mode") in ("fixed", "joint"):
        return _start_hedge_backtest(bot_id, req, hedge_plan, timerange)
    if (hedge_plan.get("hedge") or {}).get("missing_peer"):
        raise HTTPException(
            400,
            "未找到对冲对侧机器人。请先保存对冲组生成多空两个机器人，或重新打开页面后重试。",
        )

    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    # 仅记录 exchange 相关字段名（不含值），排查配置来源时用，不回吐任何密钥
    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related fields = {sorted(k for k in bot if 'xchange' in k or 'api' in k.lower())}")

    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        timerange=timerange,
        timeframe=req.timeframe,
        require_scanner_manifest=_scanner_config(bot, side) is not None,
    )
    config_path, _, cleanup_paths = _preflight_backtest_config(
        config_path, timerange=timerange, timeframe=req.timeframe
    )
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
    funding_timeframe: str | None = None,
) -> list[dict]:
    target = _timerange_to_ts(timerange)
    if target is None:
        raise HTTPException(400, f"无效的下载区间：{timerange}")
    req_start, req_end = target
    tasks = []
    specs = [(pair, tf, None) for pair in pairs for tf in timeframes]
    if include_funding:
        funding_tf = funding_timeframe or FUNDING_RATE_TIMEFRAME
        specs.extend((pair, funding_tf, "funding_rate") for pair in pairs)
        # freqtrade 回测计算资金费需要 mark 价格与 funding_rate 按 date 内连接，
        # 缺 mark 数据会导致 funding_fees 恒为 0。
        specs.extend((pair, MARK_PRICE_TIMEFRAME, "mark") for pair in pairs)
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
    _note_data_usage(
        data_dir,
        [
            _download_artifact_path(pair, tf, data_dir, candle_type).stem
            for pair, tf, candle_type in specs
        ],
    )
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


def _timerange_end_exclusive_ts(timerange: str):
    _, end_s = _parse_timerange(timerange)
    try:
        return int(datetime.strptime(end_s, "%Y%m%d").timestamp())
    except (TypeError, ValueError):
        return None


def _download_window_ranges(timerange: str, timeframe: str) -> list[str]:
    start_s, end_s = _parse_timerange(timerange)
    try:
        start_dt = datetime.strptime(start_s, "%Y%m%d")
        end_dt = datetime.strptime(end_s, "%Y%m%d")
    except (TypeError, ValueError):
        return [timerange]
    if end_dt <= start_dt:
        return [timerange]
    tf_seconds = _tf_to_seconds(timeframe)
    if tf_seconds <= 300:
        window_days = 30
    elif tf_seconds <= 3600:
        window_days = 90
    elif tf_seconds <= 8 * 3600:
        window_days = 180
    else:
        window_days = 365
    windows = []
    cursor = start_dt
    while cursor < end_dt:
        window_end = min(cursor + timedelta(days=window_days), end_dt)
        windows.append(
            f"{cursor.strftime('%Y%m%d')}-{window_end.strftime('%Y%m%d')}"
        )
        cursor = window_end
    return windows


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
    groups: dict[tuple[str, str | None], dict[str, set[str]]] = {}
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
        tf = task["timeframe"]
        candle_type = task.get("candle_type")
        bucket = groups.setdefault(
            (tf, candle_type),
            {"pending": set(), "prepend": set(), "local": {}},
        )
        bucket["pending"].add(task["pair"])
        bucket["local"][task["pair"]] = local
        if local is not None and req_start < local[0] - tolerance:
            bucket["prepend"].add(task["pair"])

    for (tf, candle_type), bucket in groups.items():
        pending_pairs = bucket["pending"]
        prepend_pairs = bucket["prepend"]
        local_map = bucket.get("local", {})
        group_candle_types = [candle_type] if candle_type else candle_types
        tolerance = max(_tf_to_seconds(tf), 3600)
        if prepend_pairs:
            result = run_command(
                _build_download_command(
                    config_path,
                    sorted(prepend_pairs),
                    tf,
                    timerange,
                    trading_mode,
                    prepend=True,
                    candle_types=group_candle_types,
                ),
                str(FREQTRADE_DIR),
                f"{stage}：补齐 {tf}{'/' + candle_type if candle_type else ''} 历史前段",
            )
            if not result.get("success"):
                return False, result.get("error") or result.get("stdout", "")[-3000:]

        for window in _download_window_ranges(timerange, tf):
            window_range = _timerange_to_ts(window)
            if window_range is None:
                continue
            window_start = window_range[0]
            window_end = _timerange_end_exclusive_ts(window)
            if window_end is None:
                continue
            window_pairs = []
            for pair in pending_pairs:
                local = local_map.get(pair)
                if local is None or local[1] < window_end - tolerance:
                    window_pairs.append(pair)
            if not window_pairs:
                continue
            result = run_command(
                _build_download_command(
                    config_path,
                    sorted(window_pairs),
                    tf,
                    window,
                    trading_mode,
                    candle_types=group_candle_types,
                ),
                str(FREQTRADE_DIR),
                f"{stage}：下载 {tf}{'/' + candle_type if candle_type else ''} "
                f"{window}（断点续传分片）",
            )
            if not result.get("success"):
                return False, result.get("error") or result.get("stdout", "")[-3000:]
            for pair in window_pairs:
                previous = local_map.get(pair)
                local_start = previous[0] if previous else window_start
                local_end = max(previous[1] if previous else window_start, window_end)
                local_map[pair] = (local_start, local_end)
    return True, ""


def _download_concurrency() -> int:
    """下载并发上限（同时运行的 freqtrade 子进程数）。

    每个 freqtrade 进程自带交易所限频，并行只放大请求速率、不改变请求内容；
    默认 2 保守起步，可用 DCATP_DOWNLOAD_WORKERS 调整（建议 <=3 防 429/418）。
    """
    try:
        return max(1, int(os.getenv("DCATP_DOWNLOAD_WORKERS", "2") or 2))
    except (TypeError, ValueError):
        return 2


def _shard_tasks_by_pair(tasks: list[dict], workers: int) -> list[list[dict]]:
    """按 pair 把下载任务轮询均分为 workers 片；每片写不同数据文件互不干扰。"""
    pair_order = list(dict.fromkeys(task["pair"] for task in tasks))
    if not pair_order:
        return []
    n = max(1, min(workers, len(pair_order)))
    shards = [set(pair_order[i::n]) for i in range(n)]
    return [
        [task for task in tasks if task["pair"] in shard]
        for shard in shards
        if shard
    ]


def _run_downloads_parallel(specs: list[dict], run_command) -> tuple[bool, str]:
    """并发执行多个 _run_scanner_download 任务（线程级，每任务一个 freqtrade 子进程）。

    specs 元素为 _run_scanner_download 的关键字参数（不含 run_command）。
    任一失败则返回首个错误；其余任务仍会跑完（子进程无法中途安全取消）。
    """
    specs = [spec for spec in specs if spec.get("tasks")]
    if not specs:
        return True, ""
    if len(specs) == 1:
        return _run_scanner_download(run_command, **specs[0])
    workers = min(_download_concurrency(), len(specs))
    if workers <= 1:
        for spec in specs:
            ok, error = _run_scanner_download(run_command, **spec)
            if not ok:
                return False, error
        return True, ""
    from concurrent.futures import ThreadPoolExecutor

    first_error = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(_run_scanner_download, run_command, **spec)
            for spec in specs
        ]
        for future in futures:
            try:
                ok, error = future.result()
            except Exception as exc:
                ok, error = False, str(exc)
            if not ok and first_error is None:
                first_error = error
    if first_error is not None:
        return False, first_error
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

    # 防止同一 bot 并发多个下载任务
    existing_downloads = [
        j for j in list_jobs(bot_id=bot_id)
        if j["kind"] == "download" and j["status"] in ("pending", "running")
    ]
    if existing_downloads:
        raise HTTPException(
            409,
            f"该机器人已有下载任务正在运行（job_id: {existing_downloads[0]['job_id']}），请等待完成或先取消。"
        )

    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    hedge = hedge_plan.get("hedge") or {}
    hedge_fixed_pair = None
    if hedge_plan.get("mode") == "fixed":
        hedge_fixed_pair = hedge.get("pair")
        if not hedge_fixed_pair:
            raise HTTPException(400, "对冲固定单币回测缺少可用交易对。")
    elif hedge.get("missing_peer"):
        hedge_fixed_pair = hedge.get("pair") or (
            (_bot_pairs(bot) or [None])[0]
        )
        if not hedge_fixed_pair:
            raise HTTPException(400, "对冲草稿回测缺少可用交易对，请先选择币种。")

    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        force_fixed_pairs=[hedge_fixed_pair] if hedge_fixed_pair else None,
        disable_scanner=bool(hedge_fixed_pair),
    )

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    exchange_name = (cfg.get("exchange") or {}).get("name", "binance")
    trading_mode = cfg.get("trading_mode", "futures")
    data_dir = _get_data_dir(exchange_name, trading_mode)

    req_timerange = req.timerange or _default_timerange()
    download_timerange = _extend_timerange_start(
        req_timerange, _grid_range_warmup_days(bot, side)
    )
    scanner_mode = _scanner_config(bot, side) is not None and not hedge_fixed_pair
    candidates = [hedge_fixed_pair] if hedge_fixed_pair else _backtest_universe_candidates(bot, side)
    pairs, excluded_pairs = _filter_download_pairs(
        exchange_name, trading_mode, candidates
    )
    tf_list = _download_timeframes(
        bot, side, req.timeframe, scanner_active=not hedge_fixed_pair
    )
    for pair in pairs:
        for timeframe in set(tf_list) | ({"4h"} if scanner_mode else set()):
            _merge_feather_files(pair, timeframe, data_dir)

    if scanner_mode:
        screen_tasks = _make_download_tasks(
            pairs,
            ["4h"],
            data_dir,
            download_timerange,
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
            screen_shards = _shard_tasks_by_pair(
                screen_tasks, _download_concurrency()
            )
            screen_specs = [
                {
                    "config_path": screen_config,
                    "data_dir": data_dir,
                    "tasks": shard,
                    "timerange": download_timerange,
                    "trading_mode": trading_mode,
                    "stage": (
                        f"阶段 1/2：4h 筛选数据（分片 {index + 1}/{len(screen_shards)}）"
                    ),
                    "candle_types": ["futures"] if trading_mode == "futures" else None,
                }
                for index, shard in enumerate(screen_shards)
            ]
            ok, error = _run_downloads_parallel(screen_specs, run_command)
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
                f"交易对并集 {len(manifest['selected_union'])} 个，"
                f"供应量冻结时点 {manifest.get('mcap_supplies_fetched_at') or '未启用市值过滤'}，"
                f"manifest {manifest.get('snapshot_path')}。\n"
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
            trade_specs = [
                {
                    "config_path": trade_config,
                    "data_dir": data_dir,
                    "tasks": [
                        task
                        for task in trade_tasks
                        if task["timeframe"] == timeframe
                    ],
                    "timerange": download_timerange,
                    "trading_mode": trading_mode,
                    "stage": f"阶段 2/2：{timeframe} 回测周期数据",
                    "candle_types": ["futures"] if trading_mode == "futures" else None,
                }
                for timeframe in trade_timeframes
            ]
            ok, error = _run_downloads_parallel(trade_specs, run_command)
            if not ok:
                return {"success": False, "error": error}

            funding_tasks = []
            funding_completed = 0
            if trading_mode == "futures":
                funding_tasks = _make_download_tasks(
                    selected_pairs,
                    [],
                    data_dir,
                    download_timerange,
                    include_funding=True,
                    funding_timeframe=FUNDING_RATE_TIMEFRAME,
                )
                if funding_tasks:
                    job.set_progress(
                        "阶段 2/2：准备历史入选交易对资金费率",
                        0,
                        len(funding_tasks),
                        (95, 98),
                        _task_progress_probe(
                            funding_tasks, data_dir, "资金费率数据"
                        ),
                    )
                    funding_shards = _shard_tasks_by_pair(
                        funding_tasks, _download_concurrency()
                    )
                    funding_specs = [
                        {
                            "config_path": trade_config,
                            "data_dir": data_dir,
                            "tasks": shard,
                            "timerange": download_timerange,
                            "trading_mode": trading_mode,
                            "stage": "阶段 2/2 资金费率",
                        }
                        for shard in funding_shards
                    ]
                    funding_ok, funding_error = _run_downloads_parallel(
                        funding_specs, run_command
                    )
                    funding_completed = _count_completed_tasks(
                        funding_tasks, data_dir
                    )
                    if not funding_ok:
                        job.append_log(
                            "[Funding] 入选交易对资金费率下载失败，已跳过；"
                            "回测继续，资金费率成本可能缺失。\n"
                            f"  原因：{funding_error}\n"
                        )
                    else:
                        job.append_log(
                            f"[Funding] 入选交易对资金费率 "
                            f"{funding_completed}/{len(funding_tasks)} 个文件就绪"
                            f"（{FUNDING_RATE_TIMEFRAME}）。\n"
                        )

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
                # 溯源：同一配置回放时可与历史报告对比候选池/入选集/数据签名是否漂移
                "candidate_pairs": manifest.get("candidate_pairs"),
                "selected_union": selected_pairs,
                "mcap_supplies_fetched_at": manifest.get("mcap_supplies_fetched_at"),
                "data_signature": (manifest.get("identity") or {}).get("data"),
                "screening_files": len(screen_tasks),
                "screening_files_completed": screening_completed,
                "trading_files": len(trade_tasks),
                "trading_files_completed": trading_completed,
                "funding_files": len(funding_tasks),
                "funding_files_completed": funding_completed,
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
        include_funding=trading_mode == "futures",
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
        # 数据已覆盖说明这些文件仍被需要，刷新使用时间避免被保留策略误删
        _note_data_usage(
            data_dir,
            _usage_stems_for(
                pairs,
                tf_list,
                data_dir,
                include_funding=trading_mode == "futures",
            ),
        )
        return {
            "job_id": job.job_id,
            "status": job.status,
            "skipped": True,
            "excluded_pairs": excluded_pairs,
        }

    job = create_job(bot_id, kind="download")
    if hedge.get("missing_peer"):
        job.append_log(
            "[HedgeDraft] 草稿对冲未找到对侧机器人，按固定单币共享钱包回测口径下载"
            "（固定交易对，不执行多因子全市场筛选）。\n"
        )
    if excluded_pairs:
        job.append_log(
            f"[Preflight] 已过滤 {len(excluded_pairs)} 个不支持的交易对。\n"
            + "".join(
                f"  {item['pair']}：{item['reason']}\n"
                for item in excluded_pairs[:50]
            )
        )
    download_tasks = _make_download_tasks(
        pairs,
        tf_list,
        data_dir,
        download_timerange,
        include_funding=trading_mode == "futures",
    )
    job.set_progress(
        "下载交易对 K 线数据",
        0,
        len(download_tasks),
        (0, 95),
        _task_progress_probe(download_tasks, data_dir, "下载数据"),
    )

    def _download_pipeline(run_command):
        tf_groups: dict[str, list[dict]] = {}
        for task in download_tasks:
            tf_groups.setdefault(task["timeframe"], []).append(task)
        specs = [
            {
                "config_path": config_path,
                "data_dir": data_dir,
                "tasks": tasks,
                "timerange": download_timerange,
                "trading_mode": trading_mode,
                "stage": f"下载数据（{timeframe}）",
                "candle_types": ["futures"] if trading_mode == "futures" else None,
            }
            for timeframe, tasks in tf_groups.items()
        ]
        ok, error = _run_downloads_parallel(specs, run_command)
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


@router.get("/{bot_id}/jobs")
async def list_bot_jobs(bot_id: int):
    """查询某 bot 当前所有任务（含运行中和最近 30 分钟内完成的）。"""
    jobs = list_jobs(bot_id=bot_id)
    now = time.time()
    active = [
        j for j in jobs
        if j["status"] in ("pending", "running")
        or (j.get("finished_at") and now - j["finished_at"] < 1800)
    ]
    # 按开始时间倒序，最新的在前
    active.sort(key=lambda j: j.get("started_at", 0), reverse=True)
    return {"jobs": active}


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
        "apiSecret": decrypt_secret(acct.get("apiSecret") or ""),
        "passphrase": decrypt_secret(acct.get("passphrase") or ""),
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


def _make_parse_fn(started_at: float, config: dict | None = None):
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
                except Exception as e:
                    print(f"[backtest] json parse failed: {e}")

        if result is None:
            print("[backtest] 使用 stdout 解析")
            result = _parse_stdout_report(stdout)

        result["result_file"] = result_file.name if result_file else None
        result["config"] = config or {}

        try:
            _cleanup_old_results(
                FREQTRADE_DIR / "user_data" / "backtest_results",
                keep=10,
            )
        except Exception as e:
            print(f"[cleanup] 失败（不影响回测结果）: {e}")

        return result

    return _parse_from_stdout


def _hedge_leg_public(leg: dict, result: dict | None = None) -> dict:
    item = {
        "bot_id": leg["bot_id"],
        "side": leg["side"],
        "label": leg.get("label"),
        "name": leg["bot"].get("name"),
    }
    if isinstance(result, dict):
        item["summary"] = result.get("summary")
        item["result_file"] = result.get("result_file")
        item["total_trades"] = (result.get("summary") or {}).get("total_trades")
        item["absolute_profit"] = (result.get("summary") or {}).get("absolute_profit")
    return item


def _prepare_hedge_joint_config(
    long_path: Path, short_path: Path, hedge: dict, report_path: Path
) -> Path:
    """以多腿扫描器配置为底，注入两腿 custom_params 与 combo 参数，生成 HedgeGridBacktest 合并配置。"""
    config = ConfigService.read_json(long_path)
    short_config = ConfigService.read_json(short_path)
    custom = config.setdefault("custom_params", {})
    long_custom = copy.deepcopy(custom)
    short_custom = copy.deepcopy(short_config.get("custom_params") or {})
    custom["hedge_legs"] = [
        {"side": "long", "custom_params": long_custom},
        {"side": "short", "custom_params": short_custom},
    ]
    try:
        target_profit = float(hedge.get("target_profit") or 0.0)
    except (TypeError, ValueError):
        target_profit = 0.0
    if not hedge.get("combo_close_enabled", target_profit > 0):
        target_profit = 0.0
    custom["hedge_combo"] = {
        "target_profit": target_profit,
        "group_name": hedge.get("group_name"),
        "report_path": str(report_path),
        "combo_close_enabled": bool(hedge.get("combo_close_enabled", target_profit > 0)),
        "switch_enabled": bool(hedge.get("switch_enabled", False)),
        "mode_label": hedge.get("mode_label") or "fixed_shared",
    }
    try:
        config["max_open_trades"] = int(config.get("max_open_trades") or 1) + int(
            short_config.get("max_open_trades") or 1
        )
    except (TypeError, ValueError):
        pass
    config["position_stacking"] = True
    try:
        config["dry_run_wallet"] = float(config.get("dry_run_wallet") or 0.0) + float(
            short_config.get("dry_run_wallet") or 0.0
        )
    except (TypeError, ValueError):
        pass
    config["strategy"] = "HedgeGridBacktest"
    out_path = long_path.with_name(f"{long_path.stem}_hedge_joint.json")
    ConfigService.write_json(out_path, config)
    return out_path


def _hedge_leg_split(result: dict, want_short: bool) -> dict:
    """从合并回测结果中按 is_short 拆出单腿视图（用于腿摘要展示）。"""
    trades = [
        t
        for t in ((result or {}).get("trades") or [])
        if isinstance(t, dict) and bool(t.get("is_short")) == want_short
    ]
    closed = [t for t in trades if not t.get("is_open")]
    profit = sum(_safe_float(t.get("profit_abs"), 0.0) for t in closed)
    wins = sum(1 for t in closed if _safe_float(t.get("profit_abs"), 0.0) > 0)
    n = len(closed)
    return {
        "trades": trades,
        "summary": {
            "total_trades": n,
            "absolute_profit": round(profit, 2),
            "win_rate": round(wins / n * 100, 1) if n else 0.0,
        },
    }


def _load_hedge_combo_report(report_path) -> dict | None:
    """读取 HedgeGridBacktest 策略写出的联合止盈仿真事件；文件不存在返回 None。"""
    if not report_path:
        return None
    try:
        data = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    events = []
    for index, event in enumerate(data.get("events") or [], 1):
        if not isinstance(event, dict):
            continue
        item = dict(event)
        item["index"] = index
        ts = item.get("timestamp")
        if ts:
            item["time"] = _report_timestamp_ms(ts)
        events.append(item)
    switch_enabled = bool(data.get("switch_enabled", True))
    combo_close_enabled = bool(data.get("combo_close_enabled", True))
    if switch_enabled:
        note = (
            "策略内联合止盈仿真：组合权益（两腿浮盈+已实现）触达目标时 combo_tp 强平，"
            "双腿空仓后按历史扫描排名换币；强平以市价单近似。"
        )
    elif combo_close_enabled:
        note = (
            "策略内联合止盈仿真：组合权益触达目标时 combo_tp 强平双腿；"
            "按配置不换币，平仓后继续在原交易对等待重新开仓。"
        )
    else:
        note = "联合止盈未启用，未触发平仓换币。"
    return {
        "target_profit": _safe_float(data.get("target_profit"), 0.0),
        "group_name": data.get("group_name"),
        "trigger_count": _safe_int(data.get("trigger_count"), len(events)),
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "events": events,
        "simulated": True,
        "note": note,
    }


def _finish_hedge_joint_result(
    combined: dict,
    legs: list[dict],
    hedge: dict,
    timeframe: str,
    timerange: str,
    report_path,
) -> dict:
    """合并单次 HedgeGridBacktest 回测结果为对冲展示结构。"""
    combined = combined if isinstance(combined, dict) else {}
    by_side = {leg["side"]: leg for leg in legs}
    leg_results = {
        "long": _hedge_leg_split(combined, False),
        "short": _hedge_leg_split(combined, True),
    }
    for trade in combined.get("trades") or []:
        if not isinstance(trade, dict):
            continue
        side = "short" if trade.get("is_short") else "long"
        leg_meta = by_side.get(side) or {}
        trade["hedge_side"] = side
        trade["hedge_bot_id"] = leg_meta.get("bot_id")
        trade["hedge_label"] = leg_meta.get("label")

    switch_enabled = bool(hedge.get("switch_enabled"))
    combo_close_enabled = bool(hedge.get("combo_close_enabled"))
    mode_label = hedge.get("mode_label") or ("joint_switch" if switch_enabled else "fixed_shared")
    if switch_enabled:
        note = (
            "单策略双向回测：多空两腿共享同一钱包/时钟/历史名单；"
            "联合止盈为策略内仿真（权益触发→combo_tp 强平→空仓后换币）。"
        )
    elif combo_close_enabled:
        note = (
            "单策略双向回测：多空两腿共享同一钱包/时钟/固定交易对；"
            "联合止盈为策略内仿真（权益触发→combo_tp 强平），按配置不换币。"
        )
    else:
        note = (
            "单策略双向回测：多空两腿共享同一钱包/时钟/固定交易对；"
            "未启用联合止盈，不模拟平仓换币。"
        )
    merge_meta = {
        "mode": mode_label,
        "execution_mode": "hedge_shared_wallet",
        "pair": hedge.get("pair"),
        "timeframe": timeframe,
        "timerange": timerange,
        "joint_switch": switch_enabled,
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "target_profit": hedge.get("target_profit") if combo_close_enabled else 0.0,
        "shared_wallet": True,
        "temporary": bool(hedge.get("temporary")),
        "simulated": True,
        "group_id": hedge.get("group_id"),
        "group_name": hedge.get("group_name"),
        "long": _hedge_leg_public(by_side.get("long") or legs[0], leg_results["long"]),
        "short": _hedge_leg_public(by_side.get("short") or legs[-1], leg_results["short"]),
        "legs": [
            _hedge_leg_public(leg, leg_results.get(leg["side"]))
            for leg in legs
        ],
        "combo_replay": (
            _load_hedge_combo_report(report_path)
            or _replay_hedge_combo_triggers(
                leg_results["long"], leg_results["short"], hedge.get("target_profit")
            )
            if combo_close_enabled
            else None
        ),
        "note": note,
    }
    result = dict(combined)
    result["hedge"] = merge_meta
    result.setdefault("config", {})["hedge"] = mode_label

    # Compute MTM Sharpe/Sortino from equity curve (wallet snapshots)
    equity_curve = result.get("equity_curve", [])
    starting_balance = _safe_float(combined.get("summary", {}).get("starting_balance"), 0.0)
    if equity_curve and starting_balance > 0:
        sharpe_mtm, sortino_mtm = _equity_curve_ratios(equity_curve, starting_balance)
        if sharpe_mtm is not None:
            result.setdefault("summary", {})["sharpe_mtm"] = round(sharpe_mtm, 2)
        if sortino_mtm is not None:
            result.setdefault("summary", {})["sortino_mtm"] = round(sortino_mtm, 2)

    return {"success": True, **result}


def _start_hedge_backtest(bot_id: int, req: BacktestRequest, plan: dict, timerange: str):
    hedge = plan.get("hedge") or {}
    legs = hedge.get("legs") or []
    if len(legs) != 2:
        raise HTTPException(400, "对冲回测需要同时存在多、空两条腿机器人。")
    switch_enabled = bool(hedge.get("switch_enabled"))
    combo_close_enabled = bool(hedge.get("combo_close_enabled"))
    mode_label = hedge.get("mode_label") or (
        "joint_switch" if switch_enabled else "fixed_shared"
    )
    mode = "joint" if switch_enabled else "fixed"
    timeframe = req.timeframe or "30m"
    manifest = None
    if switch_enabled:
        for leg in legs:
            manifest = _load_scanner_manifest(
                leg["bot"], leg["bot_id"], leg["side"], timerange, timeframe
            )
            if manifest is not None:
                break
        if manifest is None:
            raise HTTPException(
                400,
                "联合止盈换币回测需要先完成两阶段历史筛选数据下载，请重新点击「下载数据」。",
            )

    prepared = []
    cleanup_paths = []
    excluded_pairs = []
    for leg in legs:
        leg_excluded = leg.get("excluded_pairs") or []
        existing_config = leg.get("config_path")
        if existing_config:
            cleanup_paths.extend(
                Path(item) for item in (leg.get("cleanup_paths") or [])
            )
            if leg.get("cleanup_config"):
                cleanup_paths.append(Path(existing_config))
            prepared.append(
                {**leg, "config_path": Path(existing_config), "excluded_pairs": leg_excluded}
            )
            excluded_pairs.extend(leg_excluded)
            continue
        if switch_enabled:
            kwargs = {
                "scanner_manifest": manifest,
                "require_scanner_manifest": True,
            }
        else:
            pair = hedge.get("pair")
            kwargs = {
                "force_fixed_pairs": [pair] if pair else [],
                "disable_scanner": True,
            }
        config_path = _prepare_backtest_config(
            leg["bot"],
            leg["bot_id"],
            leg["side"],
            timerange=timerange,
            timeframe=timeframe,
            **kwargs,
        )
        config_path, leg_excluded, leg_cleanup = _preflight_backtest_config(
            config_path, timerange=timerange, timeframe=timeframe
        )
        excluded_pairs.extend(leg_excluded)
        cleanup_paths.extend(leg_cleanup)
        prepared.append({**leg, "config_path": config_path, "excluded_pairs": leg_excluded})

    by_side = {leg["side"]: leg for leg in prepared}
    long_leg = by_side.get("long")
    short_leg = by_side.get("short")
    if long_leg is None or short_leg is None:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, "联合回测需要同时存在多、空两条腿配置。")

    combo_report_path = (
        FREQTRADE_DIR / "user_data" / "backtest_results"
        / f"hedge_combo_{bot_id}_{int(time.time() * 1000)}.json"
    )
    hedge_meta = {
        **hedge,
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "target_profit": (
            _safe_float(hedge.get("target_profit"), 0.0) if combo_close_enabled else 0.0
        ),
        "mode_label": mode_label,
    }
    joint_config_path = _prepare_hedge_joint_config(
        long_leg["config_path"], short_leg["config_path"], hedge_meta, combo_report_path
    )
    cleanup_paths.append(joint_config_path)

    job = create_job(bot_id)
    job.cleanup_paths.extend(cleanup_paths)
    started_at = time.time()

    def _pipeline(run_command):
        job.set_progress(
            f"对冲回测 HedgeGridBacktest（共享钱包双腿，{mode_label}）",
            0, 1, (0.0, 100.0),
        )
        cmd = [
            FREQTRADE_EXE,
            "backtesting",
            "--config", str(joint_config_path),
            "--strategy", "HedgeGridBacktest",
            "-i", timeframe,
            "--timerange", timerange,
            "--cache", "day",
            "--export", "trades",
        ]
        response = run_command(
            cmd,
            str(FREQTRADE_DIR),
            "对冲回测 HedgeGridBacktest（共享钱包双腿）",
        )
        if not response.get("success"):
            return {
                "success": False,
                "error": response.get("error") or response.get("stdout", "")[-3000:],
            }
        parse_fn = _make_parse_fn(
            started_at,
            config={
                "side": "hedge",
                "timeframe": timeframe,
                "timerange": timerange,
                "strategy": "HedgeGridBacktest",
                "hedge_mode": mode_label,
                "shared_wallet": True,
            },
        )
        combined = parse_fn(response.get("stdout") or "")
        return _finish_hedge_joint_result(
            combined, prepared, hedge_meta, timeframe, timerange, combo_report_path
        )

    run_pipeline_async(job, _pipeline)
    return {
        "job_id": job.job_id,
        "status": job.status,
        "bot_id": bot_id,
        "hedge": {
            "mode": mode_label,
            "execution_mode": "hedge_shared_wallet",
            "pair": hedge.get("pair"),
            "joint_switch": switch_enabled,
            "switch_enabled": switch_enabled,
            "combo_close_enabled": combo_close_enabled,
            "target_profit": hedge_meta["target_profit"],
            "shared_wallet": True,
            "temporary": bool(hedge.get("temporary")),
            "legs": [_hedge_leg_public(leg) for leg in prepared],
        },
        "excluded_pairs": excluded_pairs,
    }


def _normalize_temp_hedge_legs(raw_legs) -> list[dict]:
    if not isinstance(raw_legs, list) or len(raw_legs) != 2:
        raise HTTPException(400, "对冲临时回测需要同时提供多、空两条腿配置。")
    legs = []
    seen = set()
    for item in raw_legs:
        if not isinstance(item, dict):
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else item
        base = data.get("base") if isinstance(data, dict) else None
        if not isinstance(base, dict):
            raise HTTPException(400, "对冲临时回测腿配置缺少 base。")
        side = str(item.get("side") or base.get("hedge_side") or "").lower()
        if side not in ("long", "short"):
            side = (
                "short"
                if bool(base.get("enableShort")) and not bool(base.get("enableLong"))
                else "long"
            )
        if side in seen:
            raise HTTPException(400, "对冲临时回测必须包含 long 和 short 两条腿。")
        seen.add(side)
        legs.append({"side": side, "data": data})
    if seen != {"long", "short"}:
        raise HTTPException(400, "对冲临时回测必须包含 long 和 short 两条腿。")
    legs.sort(key=lambda item: 0 if item["side"] == "long" else 1)
    return legs


def _harden_temp_hedge_config(cfg: dict, pair: str) -> dict:
    exchange = cfg.setdefault("exchange", {})
    exchange["pair_whitelist"] = [pair]
    exchange["key"] = ""
    exchange["secret"] = ""
    exchange.pop("password", None)
    custom = cfg.setdefault("custom_params", {})
    custom.pop("historical_scanner_universe", None)
    custom.pop("historical_scanner_snapshots", None)
    custom.pop("historical_mcap_supplies", None)
    inner = custom.get("config") if isinstance(custom.get("config"), dict) else {}
    candidates = [inner.get("grid"), custom.get("grid")]
    for grid_cfg in candidates:
        if isinstance(grid_cfg, dict):
            grid_cfg["scanner_enabled"] = False
            grid_cfg["dynamic_whitelist"] = False
            grid_cfg["hedge_mode"] = False
            grid_cfg["pair_tp_enabled"] = False
    for pairlist in cfg.get("pairlists", []):
        if isinstance(pairlist, dict) and pairlist.get("method") == "StaticPairList":
            pairlist["allow_inactive"] = True
    return cfg


def _build_temp_hedge_leg(leg: dict, bot_id: int, timeframe: str, out_dir: Path) -> dict:
    data = leg["data"]
    side = leg["side"]
    base = copy.deepcopy(data.get("base") or {})
    pairs = [
        item.get("name") if isinstance(item, dict) else item
        for item in (base.get("pair") or [])
    ]
    pairs = [pair for pair in pairs if isinstance(pair, str) and pair]
    if not pairs:
        raise HTTPException(400, "对冲临时回测缺少交易对，请先选择对冲币种。")
    pair = pairs[0]
    base["pair"] = [pair]
    base["strategyType"] = "grid"
    base["pairSelectionMode"] = "hedge"
    base["enableLong"] = side == "long"
    base["enableShort"] = side == "short"
    base["maxOpenTrades"] = 1
    base["hedgeMode"] = True
    base["tradingMode"] = "futures"

    grid_payload = copy.deepcopy(data.get("gridConfig") or {})
    grid = grid_payload.get("grid") if isinstance(grid_payload.get("grid"), dict) else grid_payload
    if not isinstance(grid, dict):
        raise HTTPException(400, "对冲临时回测缺少网格配置。")
    grid["hedge_mode"] = True
    grid["hedge_side"] = side
    grid["dynamic_whitelist"] = True
    grid["pair_tp_enabled"] = False
    grid_payload["grid"] = grid

    out_path = out_dir / f"config_temp_{side}.json"
    cfg = ConfigService._build_config(
        bot_id=bot_id,
        side=side,
        base=base,
        strategy_params=grid_payload,
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
        db_file=out_dir / f"temp_{side}.sqlite",
    )
    cfg["timeframe"] = timeframe
    _harden_temp_hedge_config(cfg, pair)
    ConfigService.write_json(out_path, cfg)
    return {
        "bot_id": bot_id,
        "side": side,
        "pair": pair,
        "label": f"{base.get('name') or 'hedge-temp'}-{side}",
        "bot": {
            "name": base.get("name") or f"hedge-temp-{side}",
            "strategyType": "grid",
        },
        "config_path": out_path,
        "cleanup_config": True,
        "cleanup_paths": [out_path, out_dir / f"temp_{side}.sqlite"],
        "excluded_pairs": [],
        "temporary": True,
    }


def _start_temp_hedge_backtest(bot_id: int, req: BacktestRequest, raw_legs, timerange: str):
    legs = _normalize_temp_hedge_legs(raw_legs)
    timeframe = req.timeframe or "30m"
    out_dir = Path(
        tempfile.mkdtemp(
            prefix=f"hedge_bt_{bot_id}_",
            dir=str(FREQTRADE_DIR / "user_data" / "backtest_results"),
        )
    )
    prepared = []
    for leg in legs:
        prepared_leg = _build_temp_hedge_leg(leg, bot_id, timeframe, out_dir)
        config_path, leg_excluded, leg_cleanup = _preflight_backtest_config(
            prepared_leg["config_path"], timerange=timerange, timeframe=timeframe
        )
        prepared_leg["config_path"] = config_path
        prepared_leg["excluded_pairs"] = leg_excluded
        prepared_leg["cleanup_paths"] = list(
            dict.fromkeys(
                [*(prepared_leg.get("cleanup_paths") or []), *leg_cleanup, config_path]
            )
        )
        prepared.append(prepared_leg)
    if prepared[0].get("pair") != prepared[1].get("pair"):
        shutil.rmtree(out_dir, ignore_errors=True)
        raise HTTPException(400, "对冲临时回测的两条腿必须使用同一交易对")
    hedge_meta = {
        "pair": prepared[0].get("pair"),
        "mode_label": "fixed_shared",
        "switch_enabled": False,
        "combo_close_enabled": False,
        "target_profit": 0.0,
        "shared_wallet": True,
        "temporary": True,
        "legs": prepared,
    }
    return _start_hedge_backtest(
        bot_id, req, {"mode": "fixed", "hedge": hedge_meta}, timerange
    )



@router.post("/{bot_id}/backtest/start")
async def start_backtest(bot_id: int, req: BacktestRequest):
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    # 防止同一 bot 并发多个回测任务
    existing_backtests = [
        j for j in list_jobs(bot_id=bot_id)
        if j["kind"] == "backtest" and j["status"] in ("pending", "running")
    ]
    if existing_backtests:
        raise HTTPException(
            409,
            f"该机器人已有回测任务正在运行（job_id: {existing_backtests[0]['job_id']}），请等待完成或先取消。"
        )

    timerange = req.timerange or _default_timerange()
    if req.hedge_legs:
        return _start_temp_hedge_backtest(bot_id, req, req.hedge_legs, timerange)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    if hedge_plan.get("mode") in ("fixed", "joint"):
        return _start_hedge_backtest(bot_id, req, hedge_plan, timerange)
    if (hedge_plan.get("hedge") or {}).get("missing_peer"):
        raise HTTPException(
            400,
            "未找到对冲对侧机器人。请先保存对冲组生成多空两个机器人，或重新打开页面后重试。",
        )
    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    # 仅记录 exchange 相关字段名（不含值），排查配置来源时用，不回吐任何密钥
    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related fields = {sorted(k for k in bot if 'xchange' in k or 'api' in k.lower())}")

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
    config_path, excluded_pairs, cleanup_paths = _preflight_backtest_config(
        config_path, timerange=timerange, timeframe=req.timeframe
    )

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
        parse_result_fn=_make_parse_fn(  # ← 传入启动时间和报告元数据
            started_at,
            config={
                "side": side,
                "timeframe": req.timeframe,
                "timerange": timerange,
                "strategy": strategy,
            },
        ),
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


@router.get("/{bot_id}/backtest/report/{job_id}")
async def download_backtest_report(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "backtest":
        raise HTTPException(400, "job 不是回测任务")
    if job.status != "success" or not isinstance(job.result, dict):
        raise HTTPException(400, "回测尚未成功完成，无法生成报告")

    try:
        report_text = _build_backtest_report_text(job)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"生成回测报告失败：{exc}") from exc

    filename = (
        f"backtest_report_bot{bot_id}_{job_id}_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.txt"
    )
    return Response(
        content=report_text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{bot_id}/backtest/logs/{job_id}")
async def download_backtest_logs(bot_id: int, job_id: str):
    """下载回测运行日志"""
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "backtest":
        raise HTTPException(400, "job 不是回测任务")

    # 获取完整日志
    log_text = "".join(job.log_lines) if job.log_lines else job.log_tail or ""

    if not log_text:
        raise HTTPException(400, "回测日志为空")

    filename = (
        f"backtest_logs_bot{bot_id}_{job_id}_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.txt"
    )
    return Response(
        content=log_text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{bot_id}/backtest/cancel/{job_id}")
async def backtest_cancel(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    job.cancel()
    return {"success": True, "job_id": job_id, "status": job.status}

# 任务结束后调度数据保留清理（等待在跑任务全部结束后执行）
backtest_job.register_job_finished_hook(
    lambda job: schedule_retention_cleanup()
)
