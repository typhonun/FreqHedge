# backend/scripts/migrate_encrypt_secrets.py
# 一次性迁移：把 bots.exchangeAccountJson 中明文的 apiSecret/passphrase 就地加密。
# 幂等：已带 enc:v1: 前缀的字段跳过，可重复运行。
# 用法（在仓库根目录）：
#   venv\Scripts\python backend\scripts\migrate_encrypt_secrets.py
#   venv\Scripts\python backend\scripts\migrate_encrypt_secrets.py --dry-run
# 前置条件：backend/.env 或环境变量中已设置 FREQHEDGE_ENCRYPTION_KEY。
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import DCATP_DB  # noqa: E402
from app.core.crypto import encrypt_account, is_encrypted  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="加密 bots.exchangeAccountJson 中的明文密钥")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要变更的行，不实际写入")
    args = parser.parse_args()

    db_path = Path(DCATP_DB)
    if not db_path.exists():
        print(f"数据库不存在：{db_path}，无事可做。")
        return 0

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, exchangeAccountJson FROM bots").fetchall()

    changed = skipped = 0
    for row in rows:
        raw = row["exchangeAccountJson"]
        if not raw:
            continue
        try:
            acct = json.loads(raw)
        except Exception:
            skipped += 1
            print(f"bot={row['id']} exchangeAccountJson 不是合法 JSON，跳过")
            continue
        if not isinstance(acct, dict):
            skipped += 1
            continue
        needs = any(
            acct.get(f) and not is_encrypted(acct.get(f))
            for f in ("apiSecret", "passphrase")
        )
        if not needs:
            continue
        encrypted = encrypt_account(acct)
        changed += 1
        print(f"bot={row['id']} 将加密 apiSecret/passphrase（dry_run={args.dry_run}）")
        if not args.dry_run:
            conn.execute(
                "UPDATE bots SET exchangeAccountJson=? WHERE id=?",
                (json.dumps(encrypted), row["id"]),
            )

    if not args.dry_run:
        conn.commit()
    conn.close()
    print(f"完成：变更 {changed} 行，跳过 {skipped} 行（dry_run={args.dry_run}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
