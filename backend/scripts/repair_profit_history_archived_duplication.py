"""一次性修复：清除历史 `profit_history` 中被重复叠加的归档盈亏。

背景：`record_metrics()` 曾以 `bot_id=None` 调用 `get_total_profit_summary(snap)`，
导致每个运行中 bot 的实时收益点都被叠加了“当时全部 archived_profit 之和”。
多个 bot 同时运行或新 bot 加入时，收益曲线就会出现与真实盈亏无关的跳升。

修复策略：
- 归档时写入的那一个点（`archived_profit` 中同一 bot_id + timestamp）保留不动，
  它记录的是该 bot 的最终真实收益；
- 其余实时点减去“该时间戳之前的归档盈亏累计”。

用法：
    python backend/scripts/repair_profit_history_archived_duplication.py --db backend/data/dcatp.db --apply
不带 --apply 时只演练并输出将要修改的行数。
"""
import argparse
import bisect
import os
import shutil
import sqlite3
import sys
import time


def _load_archived(conn):
    rows = conn.execute(
        "SELECT bot_id, timestamp, total_profit, long_profit, short_profit "
        "FROM archived_profit ORDER BY timestamp"
    ).fetchall()
    stamps, pre_total, pre_long, pre_short = [], [], [], []
    total = long_ = short = 0.0
    for bot_id, ts, t, l, s in rows:
        total += float(t or 0.0)
        long_ += float(l or 0.0)
        short += float(s or 0.0)
        stamps.append(ts)
        pre_total.append(total)
        pre_long.append(long_)
        pre_short.append(short)
    archived_points = {(bot_id, ts) for bot_id, ts, *_ in rows}
    return stamps, pre_total, pre_long, pre_short, archived_points


def _archived_at(stamps, pre_total, pre_long, pre_short, ts):
    idx = bisect.bisect_right(stamps, ts) - 1
    if idx < 0:
        return 0.0, 0.0, 0.0
    return pre_total[idx], pre_long[idx], pre_short[idx]


def repair(db_path: str, apply: bool = False) -> dict:
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)

    if apply:
        backup = f"{db_path}.bak-{int(time.time())}"
        shutil.copy2(db_path, backup)
        print(f"[repair] 备份原数据库 -> {backup}")

    conn = sqlite3.connect(db_path)
    try:
        stamps, pre_total, pre_long, pre_short, archived_points = _load_archived(conn)
        rows = conn.execute(
            "SELECT id, bot_id, timestamp, total_profit, long_profit, short_profit "
            "FROM profit_history WHERE bot_id IS NOT NULL"
        ).fetchall()

        updates = []
        for row_id, bot_id, ts, total, long_, short in rows:
            if (bot_id, ts) in archived_points:
                continue
            a_total, a_long, a_short = _archived_at(
                stamps, pre_total, pre_long, pre_short, ts
            )
            if not (a_total or a_long or a_short):
                continue
            updates.append((
                round(float(total or 0.0) - a_total, 2),
                round(float(long_ or 0.0) - a_long, 2),
                round(float(short or 0.0) - a_short, 2),
                row_id,
            ))

        print(f"[repair] profit_history 总行数={len(rows)}，待修正={len(updates)}")
        if apply and updates:
            conn.executemany(
                "UPDATE profit_history SET total_profit=?, long_profit=?, short_profit=? "
                "WHERE id=?",
                updates,
            )
            conn.commit()
            print(f"[repair] 已更新 {len(updates)} 行")
        return {"rows": len(rows), "updates": len(updates), "applied": bool(apply and updates)}
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.path.join(os.path.dirname(__file__), "..", "data", "dcatp.db"),
        help="主数据库路径（默认 backend/data/dcatp.db）",
    )
    parser.add_argument("--apply", action="store_true", help="真正写入（默认只演练）")
    args = parser.parse_args()
    result = repair(os.path.abspath(args.db), apply=args.apply)
    print(result)


if __name__ == "__main__":
    sys.exit(main())
