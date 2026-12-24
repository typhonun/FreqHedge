"""为 backend/.env 补齐缺失/留空的固定运行期机密。

用法:
    python backend/scripts/ensure_env_secrets.py backend/.env

仅补齐空值或缺失项，不覆盖已有非空值；生成后这些固定值在重启后保持不变，
满足生产模式（默认）对固定密钥的要求。
"""
import base64
import secrets
import sys
from pathlib import Path

GENERATORS = {
    "FREQHEDGE_SECRET_KEY": lambda: secrets.token_hex(32),
    "FREQHEDGE_ENCRYPTION_KEY": lambda: base64.urlsafe_b64encode(
        secrets.token_bytes(32)
    ).decode("ascii"),
    "FREQHEDGE_SERVICE_TOKEN": lambda: secrets.token_hex(32),
    "FREQHEDGE_RPC_PASSWORD": lambda: secrets.token_urlsafe(32),
    "FREQHEDGE_RPC_JWT_SECRET": lambda: secrets.token_hex(32),
    "FREQHEDGE_RPC_WS_TOKEN": lambda: secrets.token_hex(32),
}


def _strip_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return value.strip()


def ensure_env_secrets(path: Path) -> list[str]:
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    existing_index: dict[str, int] = {}
    existing_values: dict[str, str] = {}
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            existing_index[key] = index
            existing_values[key] = _strip_value(value)

    generated: list[str] = []
    for key, generator in GENERATORS.items():
        if existing_values.get(key):
            continue
        value = generator()
        if key in existing_index:
            lines[existing_index[key]] = f"{key}={value}"
        else:
            lines.append(f"{key}={value}")
        existing_values[key] = value
        generated.append(key)

    if generated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    return generated


def main() -> int:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "backend/.env")
    generated = ensure_env_secrets(target)
    if generated:
        print(f"[env] 已为 {target} 生成固定机密: {', '.join(generated)}")
    else:
        print(f"[env] {target} 中的运行期机密已齐全，无需补齐")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
