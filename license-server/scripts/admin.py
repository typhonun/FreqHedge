# license-server/scripts/admin.py
"""授权服务管理命令。

用法（在 license-server 目录下）：
  python scripts/admin.py generate-key
  python scripts/admin.py init-db
  python scripts/admin.py issue --email user@example.com --plan pro --days 30
  python scripts/admin.py revoke --key FH-XXXX-XXXX-XXXX-XXXX
  python scripts/admin.py restore --key FH-XXXX-XXXX-XXXX-XXXX
  python scripts/admin.py reset-activations --key FH-XXXX-XXXX-XXXX-XXXX
  python scripts/admin.py list
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from licenseserver import config, db, service, signing  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="FreqHedge license-server admin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("generate-key")
    sub.add_parser("init-db")

    p_issue = sub.add_parser("issue")
    p_issue.add_argument("--email", required=True)
    p_issue.add_argument("--plan", default=config.DEFAULT_PLAN)
    p_issue.add_argument("--days", type=int, default=30)

    for name in ("revoke", "restore", "reset-activations"):
        p = sub.add_parser(name)
        p.add_argument("--key", required=True)

    sub.add_parser("list")

    args = parser.parse_args()

    if args.cmd == "generate-key":
        priv, pub = signing.generate_keypair()
        print(f"LS_SIGNING_PRIVATE_KEY={priv}")
        print(f"LS_SIGNING_PUBLIC_KEY={pub}")
        print()
        print("# 自托管客户端 backend/.env：")
        print(f"FREQHEDGE_LICENSE_PUBLIC_KEY={pub}")
        return 0

    if args.cmd == "init-db":
        db.init_db()
        print(f"initialized: {config.DB_PATH}")
        return 0

    if args.cmd == "issue":
        result = service.issue_license(args.email, args.plan, args.days)
        print(f"license_key: {result['license_key']}")
        print(f"email: {result['email']}")
        print(f"plan: {result['plan']}")
        print(f"period_end: {result['period_end']}")
        return 0

    if args.cmd == "revoke":
        print("revoked" if service.revoke_license(args.key) else "not found")
        return 0

    if args.cmd == "restore":
        print("restored" if service.restore_license(args.key) else "not found")
        return 0

    if args.cmd == "reset-activations":
        print(f"removed {service.reset_activations(args.key)} activation(s)")
        return 0

    if args.cmd == "list":
        for row in service.list_licenses():
            print(row)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
