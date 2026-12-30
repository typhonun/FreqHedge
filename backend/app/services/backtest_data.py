# ============================================================
# 回测本地数据工具（自 backend/app/api/backtest.py 拆分，1A）
# 仅纯函数/文件读取：时间范围解析、feather 本地覆盖检查、funding/mark 周期常量。
# 常量单点定义于此，其余回测模块（config/scanner/report）统一从本模块 import。
# ============================================================
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from config.settings import FREQTRADE_DIR

FUNDING_RATE_TIMEFRAME = "1h"
LEGACY_FUNDING_RATE_TIMEFRAME = "8h"
MARK_PRICE_TIMEFRAME = "1h"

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
        start_dt = datetime.strptime(start_s, "%Y%m%d").replace(tzinfo=timezone.utc)
        end_dt = datetime.strptime(end_s, "%Y%m%d").replace(
            hour=23, minute=59, second=59, tzinfo=timezone.utc
        )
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


# ── 本地数据区间索引缓存（阶段1速赢）──────────────────────────
# _get_local_range 每次读 feather 首尾行；下载准备阶段对同一文件重复
# 读取 N 次（任务构建/分组/进度探测）。以 (size, mtime_ns) 为版本键缓存，
# 文件不变时零 IO；变化即重读。仅缓存“区间”，不缓存内容——正确性仍以
# 文件内容签名为准（scanner manifest 用 sha256，不依赖本缓存）。
_LOCAL_RANGE_CACHE: dict = {}
_LOCAL_RANGE_CACHE_MAX = 8192


def _invalidate_local_range_cache(fpath: Path | None = None) -> None:
    if fpath is None:
        _LOCAL_RANGE_CACHE.clear()
    else:
        _LOCAL_RANGE_CACHE.pop(str(fpath), None)


def _get_local_range(pair: str, timeframe: str,
                     data_dir: Path,
                     candle_type: Optional[str] = None) -> Optional[tuple]:
    stem = _pair_to_filename(pair)
    suffix = candle_type or data_dir.name
    fname = f"{stem}-{timeframe}-{suffix}.feather"
    fpath = data_dir / fname

    try:
        stat = fpath.stat()
    except OSError:
        return None
    key = str(fpath)
    cached = _LOCAL_RANGE_CACHE.get(key)
    if cached is not None and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
        return cached[2]

    result = None
    try:
        df = pd.read_feather(fpath, columns=["date"])
        if not df.empty:
            result = (int(df["date"].iloc[0].timestamp()), int(df["date"].iloc[-1].timestamp()))
    except Exception as e:
        print(f"[check] read feather failed {fpath}: {e}")
        return None
    if result is not None:
        if len(_LOCAL_RANGE_CACHE) >= _LOCAL_RANGE_CACHE_MAX:
            _LOCAL_RANGE_CACHE.clear()
        _LOCAL_RANGE_CACHE[key] = (stat.st_size, stat.st_mtime_ns, result)
    return result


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
        _invalidate_local_range_cache(fpath)
        print(f"[merge] 已合并数据: {fname}, 总行数: {len(df)}")

        # 5. 清理备份文件
        if bak_path.exists():
            bak_path.unlink()

    except Exception as e:
        print(f"[merge] 合并数据失败 {fpath}: {e}")
        # 如果合并彻底挂了，把备份文件还原回去，防止数据丢失
        if bak_path.exists() and not fpath.exists():
            bak_path.rename(fpath)
            _invalidate_local_range_cache(fpath)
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
