# ============================================================
# 回测配置生成与解读工具（自 backend/app/api/backtest.py 拆分，1B）
# 含：freqtrade exe 解析、bot 配置解读（HTF/扫描/网格开关）、市值供给与预检、
# universe 候选、组合/对冲回测计划、网格预热窗口计算、回测配置落盘。
# 依赖注入约定：bot 字典经参数传入，不持有全局单例状态。
# ============================================================
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException

from app.core.defaults import trend_filter_master_enabled
from app.core.crypto import decrypt_secret
from app.services.backtest_data import (
    FUNDING_RATE_TIMEFRAME,
    LEGACY_FUNDING_RATE_TIMEFRAME,
    MARK_PRICE_TIMEFRAME,
    _get_data_dir,
    _pair_to_filename,
    _parse_timerange,
    _tf_to_seconds,
    _timerange_to_ts,
)
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService
from config.settings import BASE_DIR, FREQTRADE_DIR
from app.services.backtest_report import _note_data_usage, _safe_float, _usage_stems_for

__all__ = [
    "FREQTRADE_EXE",
    "_resolve_freqtrade_exe",
    "_get_htf_timeframes",
    "_resolve_backtest_side",
    "_scanner_config",
    "_scanner_filter_settings",
    "_require_futures_backtest",
    "_coingecko_symbol_candidates",
    "_fetch_circulating_supplies",
    "_pair_mcap_supplies",
    "_require_historic_market_cap_support",
    "_backtest_row_budget",
    "_estimate_backtest_candles",
    "_snapshot_pair_counts",
    "_backtest_market_preflight",
    "_preflight_backtest_config",
    "_backtest_universe_candidates",
    "_filter_download_pairs",
    "_backtest_universe_pairs",
    "_grid_grid_config",
    "_bot_pairs",
    "_combo_profit_groups",
    "_combo_group_for_bot_ids",
    "_hedge_peer_bot",
    "_hedge_backtest_plan",
    "_grid_trend_filter_enabled",
    "_grid_ema_filter_enabled",
    "_grid_daily_filter_enabled",
    "_grid_range_warmup_days",
    "_extend_timerange_start",
    "_download_timeframes",
    "_require_config_path",
    "_prepare_backtest_config",
    "_default_timerange",
]

def _resolve_freqtrade_exe() -> str:
    # 跨平台候选：Windows 的 venv\Scripts\freqtrade.exe 与 Linux 容器的
    # venv/bin/freqtrade（venv 置于 FREQTRADE_DIR 或同级目录，二选一均可）。
    candidates = [
        FREQTRADE_DIR / "venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR / ".venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR.parent / "venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR.parent / ".venv" / "Scripts" / "freqtrade.exe",
        FREQTRADE_DIR / "venv" / "bin" / "freqtrade",
        FREQTRADE_DIR / ".venv" / "bin" / "freqtrade",
        FREQTRADE_DIR.parent / "venv" / "bin" / "freqtrade",
        FREQTRADE_DIR.parent / ".venv" / "bin" / "freqtrade",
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


def _hedge_switch_flag(grid: dict) -> bool:
    """对冲组合止盈换币开关：新键优先，兼容旧 hedge_joint_switch。"""
    if not isinstance(grid, dict):
        return False
    if grid.get("hedge_portfolio_tp_switch") is not None:
        return bool(grid.get("hedge_portfolio_tp_switch"))
    return bool(grid.get("hedge_joint_switch", False))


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
                "joint_switch": _hedge_switch_flag(grid),
                "pair": pairs[0] if pairs else None,
                "pairs": pairs,
                "max_pairs": 1,
                "scanner_enabled": bool(grid.get("dynamic_whitelist")),
                "missing_peer": True,
            },
        }

    my_side = str(grid.get("hedge_side") or "long").lower()
    peer_side = "short" if my_side == "long" else "long"
    legs = [
        {"bot_id": bot_id, "bot": bot, "side": my_side, "label": f"{bot.get('name') or bot_id}-{my_side}"},
        {"bot_id": peer_id, "bot": peer, "side": peer_side, "label": f"{peer.get('name') or peer_id}-{peer_side}"},
    ]
    long_grid = _grid_grid_config(legs[0]["bot"])
    short_grid = _grid_grid_config(legs[1]["bot"])

    def _both_flag(key: str, legacy: str | None = None) -> bool:
        values = []
        for g in (long_grid, short_grid):
            if g.get(key) is not None:
                values.append(bool(g.get(key)))
            elif legacy and g.get(legacy) is not None:
                values.append(bool(g.get(legacy)))
            else:
                values.append(False)
        return len(values) == 2 and all(values)

    def _first_value(key: str, default=None):
        for g in (long_grid, short_grid):
            if g.get(key) is not None:
                return g.get(key)
        return default

    both_switch = _both_flag("hedge_portfolio_tp_switch", legacy="hedge_joint_switch")
    pair_tp_enabled = _both_flag("hedge_pair_tp_enabled")
    pair_tp_mode = str(_first_value("hedge_pair_tp_mode", "ratio") or "ratio").lower()
    pair_tp_ratio = _safe_float(_first_value("hedge_pair_tp_ratio", 0.0), 0.0)
    pair_tp_amount = _safe_float(_first_value("hedge_pair_tp_amount", 0.0), 0.0)
    pair_tp_switch = _both_flag("hedge_pair_tp_switch")
    portfolio_tp_enabled = _both_flag("hedge_portfolio_tp_enabled")
    portfolio_tp_mode = str(
        _first_value("hedge_portfolio_tp_mode", "amount") or "amount"
    ).lower()
    portfolio_tp_ratio = _safe_float(_first_value("hedge_portfolio_tp_ratio", 0.0), 0.0)
    portfolio_tp_amount = _safe_float(
        _first_value("hedge_portfolio_tp_amount", 0.0), 0.0
    )
    portfolio_tp_switch = _both_flag(
        "hedge_portfolio_tp_switch", legacy="hedge_joint_switch"
    )
    portfolio_sl_enabled = _both_flag("hedge_portfolio_sl_enabled")
    portfolio_sl_mode = str(
        _first_value("hedge_portfolio_sl_mode", "ratio") or "ratio"
    ).lower()
    portfolio_sl_ratio = _safe_float(_first_value("hedge_portfolio_sl_ratio", 0.0), 0.0)
    portfolio_sl_amount = _safe_float(
        _first_value("hedge_portfolio_sl_amount", 0.0), 0.0
    )
    naked_leg_max_minutes = _safe_float(
        _first_value("hedge_naked_leg_max_minutes", 0.0), 0.0
    )
    naked_reentry_cooldown_min = _safe_float(
        _first_value("hedge_naked_reentry_cooldown_min", 0.0), 0.0
    )
    net_exposure_band = _safe_float(_first_value("hedge_net_exposure_band", 0.0), 0.0)

    def _both_flag_default(key: str, default: bool = True) -> bool:
        values = []
        for g in (long_grid, short_grid):
            values.append(bool(g.get(key)) if g.get(key) is not None else bool(default))
        return len(values) == 2 and all(values)

    require_paired_entry = _both_flag_default("hedge_require_paired_entry", True)
    naked_remove_on_timeout = _both_flag_default("hedge_naked_remove_on_timeout", True)

    combo_group = _combo_group_for_bot_ids({leg["bot_id"] for leg in legs})
    target_profit = _safe_float((combo_group or {}).get("target_profit"), 0.0)
    legacy_combo_close = combo_group is not None and target_profit > 0
    if not portfolio_tp_enabled and legacy_combo_close:
        portfolio_tp_enabled = True
        portfolio_tp_mode = "amount"
        portfolio_tp_amount = target_profit
    portfolio_close_enabled = bool(
        portfolio_tp_enabled
        and (
            (portfolio_tp_mode == "ratio" and portfolio_tp_ratio > 0)
            or (portfolio_tp_mode != "ratio" and portfolio_tp_amount > 0)
        )
    )
    pair_close_enabled = bool(
        pair_tp_enabled
        and (
            (pair_tp_mode == "ratio" and pair_tp_ratio > 0)
            or (pair_tp_mode != "ratio" and pair_tp_amount > 0)
        )
    )
    combo_close_enabled = bool(portfolio_close_enabled or pair_close_enabled)
    switch_enabled = bool(
        (portfolio_close_enabled and portfolio_tp_switch)
        or (pair_close_enabled and pair_tp_switch)
    )
    scanner_enabled = all(
        bool(g.get("dynamic_whitelist")) for g in (long_grid, short_grid)
    )
    max_pairs = 1
    for leg in legs:
        try:
            max_pairs = max(max_pairs, int(leg["bot"].get("maxOpenTrades") or 1))
        except (TypeError, ValueError):
            pass
    if switch_enabled:
        mode_label = "joint_switch"
    elif combo_close_enabled:
        mode_label = "combo_close_only"
    else:
        mode_label = "fixed_shared"
    mode = "joint" if (scanner_enabled or switch_enabled) else "fixed"
    pair = _bot_pairs(bot) or _bot_pairs(peer) or []
    pairs = list(
        dict.fromkeys((_bot_pairs(bot) or []) + (_bot_pairs(peer) or []))
    )
    return {
        "mode": mode,
        "hedge": {
            "group_id": (combo_group or {}).get("id"),
            "group_name": (combo_group or {}).get("name"),
            "target_profit": (
                target_profit
                if portfolio_close_enabled and portfolio_tp_mode != "ratio"
                else 0.0
            ),
            "pair": pair[0] if pair else None,
            "pairs": pairs,
            "max_pairs": max_pairs,
            "scanner_enabled": scanner_enabled,
            "joint_switch": switch_enabled,
            "both_switch": both_switch,
            "combo_close_enabled": combo_close_enabled,
            "switch_enabled": switch_enabled,
            "pair_tp_enabled": pair_close_enabled,
            "pair_tp_mode": pair_tp_mode,
            "pair_tp_ratio": pair_tp_ratio,
            "pair_tp_amount": pair_tp_amount,
            "pair_tp_switch": pair_tp_switch,
            "portfolio_tp_enabled": portfolio_close_enabled,
            "portfolio_tp_mode": portfolio_tp_mode,
            "portfolio_tp_ratio": portfolio_tp_ratio,
            "portfolio_tp_amount": portfolio_tp_amount,
            "portfolio_tp_switch": portfolio_tp_switch,
            "portfolio_sl_enabled": portfolio_sl_enabled,
            "portfolio_sl_mode": portfolio_sl_mode,
            "portfolio_sl_ratio": portfolio_sl_ratio,
            "portfolio_sl_amount": portfolio_sl_amount,
            "naked_leg_max_minutes": naked_leg_max_minutes,
            "naked_reentry_cooldown_min": naked_reentry_cooldown_min,
            "require_paired_entry": require_paired_entry,
            "naked_remove_on_timeout": naked_remove_on_timeout,
            "net_exposure_band": net_exposure_band,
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
        from app.services.backtest_scanner import _load_scanner_manifest
        manifest = _load_scanner_manifest(
            bot, bot_id, side, timerange, timeframe
        )
    if require_scanner_manifest and manifest is None:
        from app.services.backtest_scanner import _latest_scanner_manifest_hint
        hint = _latest_scanner_manifest_hint(bot, bot_id, side)
        raise HTTPException(
            400,
            "动态白名单筛选数据尚未准备好或配置已变化，请按当前区间和周期重新下载数据。"
            + (f" {hint}" if hint else ""),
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



# ══════════════════════════════════════════════════════════════
# ★ 回测配置构造（自 api/backtest.py 补迁：_prepare_backtest_config 的调用目标）
# ══════════════════════════════════════════════════════════════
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


def _default_timerange() -> str:
    from datetime import datetime as _dt, timedelta as _td
    end = _dt.utcnow()
    start = end - _td(days=60)
    return f"{start.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"

    if _scanner_config(bot, side) is None:
        return live_config_path

    config = ConfigService.read_json(live_config_path)
    manifest = scanner_manifest
    if manifest is None and timerange and timeframe:
        from app.services.backtest_scanner import _load_scanner_manifest
        manifest = _load_scanner_manifest(
            bot, bot_id, side, timerange, timeframe
        )
    if require_scanner_manifest and manifest is None:
        from app.services.backtest_scanner import _latest_scanner_manifest_hint
        hint = _latest_scanner_manifest_hint(bot, bot_id, side)
        raise HTTPException(
            400,
            "动态白名单筛选数据尚未准备好或配置已变化，请按当前区间和周期重新下载数据。"
            + (f" {hint}" if hint else ""),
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


