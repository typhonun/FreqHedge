# backend/app/services/bot_manager.py
import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path
import threading
import socket
from config.settings import DCATP_DB
from app.core.crypto import encrypt_account, decrypt_account, mask_account
from app.services.freqtrade_client import FreqtradeClient
from app.services.config_service import ConfigService
from app.core.defaults import BOT_DEFAULTS, RISK_DEFAULTS, GRID_DEFAULTS
from app.core.strategy_registry import get_strategy

DB_PATH = Path(DCATP_DB)


@contextmanager
def _conn():
    """dcatp.db 连接：WAL 模式允许读写并发，busy_timeout 锁竞争时等待而非立即报错。

    注意：sqlite3 连接的 with 只 commit 不 close，这里用 contextmanager 保证 finally 关闭，
    避免写路径上连接泄漏持有事务锁导致 'database is locked'。
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_c = BOT_DEFAULTS["capital"]
_s = BOT_DEFAULTS["stakeAmount"]
_l = BOT_DEFAULTS["leverage"]
_m = BOT_DEFAULTS["maxOpenTrades"]


def _ensure_table():
    with _conn() as c:
        c.execute(f"""
        CREATE TABLE IF NOT EXISTS bots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            pair TEXT NOT NULL,
            capital REAL NOT NULL,
            stakeAmount REAL DEFAULT {_s},
            leverage INTEGER DEFAULT {_l},
            dryRun INTEGER DEFAULT 1,
            maxOpenTrades INTEGER DEFAULT {_m},
            enableLong INTEGER DEFAULT 1,
            enableShort INTEGER DEFAULT 0,
            status TEXT DEFAULT 'stopped',
            port INTEGER,
            longConfig TEXT,
            shortConfig TEXT,
            gridConfig TEXT,
            extraConfig TEXT,                  -- ★ 新增：承载新类型（trailing 等）的配置
            strategyType TEXT DEFAULT 'dca',
            tradingMode TEXT DEFAULT 'futures',
            marginMode  TEXT DEFAULT 'cross',
            hedgeMode INTEGER DEFAULT 0,
            createdAt TEXT,
            updatedAt TEXT,

            tp_enabled INTEGER DEFAULT 0,
            tp_mode TEXT DEFAULT 'amount',
            tp_amount REAL DEFAULT 0,
            tp_ratio REAL DEFAULT 0,

            sl_enabled INTEGER DEFAULT 0,
            sl_mode TEXT DEFAULT 'amount',
            sl_amount REAL DEFAULT 0,
            sl_ratio REAL DEFAULT 0,

            trail_enabled INTEGER DEFAULT 0,
            trail_mode TEXT DEFAULT 'ratio',
            trail_activate_amount REAL DEFAULT 0,
            trail_activate_ratio REAL DEFAULT 0,
            trail_drawdown_amount REAL DEFAULT 0,
            trail_drawdown_ratio REAL DEFAULT 0,

            auto_stop_on_tp INTEGER DEFAULT 1,
            auto_stop_on_sl INTEGER DEFAULT 1,
            auto_stop_on_trail INTEGER DEFAULT 1
        );
        """)
        c.commit()


def _migrate():
    """为已存在的旧表补充新列（幂等）"""
    with _conn() as c:
        cols = {row["name"] for row in c.execute("PRAGMA table_info(bots)").fetchall()}

        migrations = [
            ("stakeAmount", f"ALTER TABLE bots ADD COLUMN stakeAmount REAL DEFAULT {_s}"),
            ("leverage", f"ALTER TABLE bots ADD COLUMN leverage INTEGER DEFAULT {_l}"),
            ("maxOpenTrades", f"ALTER TABLE bots ADD COLUMN maxOpenTrades INTEGER DEFAULT {_m}"),
            ("dryRun", "ALTER TABLE bots ADD COLUMN dryRun INTEGER DEFAULT 1"),
            ("exchangeAccountId", "ALTER TABLE bots ADD COLUMN exchangeAccountId TEXT DEFAULT NULL"),
            ("exchangeAccountJson", "ALTER TABLE bots ADD COLUMN exchangeAccountJson TEXT DEFAULT NULL"),
            ("tradingMode", "ALTER TABLE bots ADD COLUMN tradingMode TEXT DEFAULT 'futures'"),
            ("marginMode", "ALTER TABLE bots ADD COLUMN marginMode  TEXT DEFAULT 'cross'"),
            ("hedgeMode", "ALTER TABLE bots ADD COLUMN hedgeMode INTEGER DEFAULT 0"),

            ("gridConfig", "ALTER TABLE bots ADD COLUMN gridConfig TEXT"),
            ("extraConfig", "ALTER TABLE bots ADD COLUMN extraConfig TEXT"),          # ★ 新增
            ("strategyType", "ALTER TABLE bots ADD COLUMN strategyType TEXT DEFAULT 'dca'"),

            ("tp_enabled", "ALTER TABLE bots ADD COLUMN tp_enabled INTEGER DEFAULT 0"),
            ("tp_mode", "ALTER TABLE bots ADD COLUMN tp_mode TEXT DEFAULT 'amount'"),
            ("tp_amount", "ALTER TABLE bots ADD COLUMN tp_amount REAL DEFAULT 0"),
            ("tp_ratio", "ALTER TABLE bots ADD COLUMN tp_ratio REAL DEFAULT 0"),

            ("sl_enabled", "ALTER TABLE bots ADD COLUMN sl_enabled INTEGER DEFAULT 0"),
            ("sl_mode", "ALTER TABLE bots ADD COLUMN sl_mode TEXT DEFAULT 'amount'"),
            ("sl_amount", "ALTER TABLE bots ADD COLUMN sl_amount REAL DEFAULT 0"),
            ("sl_ratio", "ALTER TABLE bots ADD COLUMN sl_ratio REAL DEFAULT 0"),

            ("trail_enabled", "ALTER TABLE bots ADD COLUMN trail_enabled INTEGER DEFAULT 0"),
            ("trail_mode", "ALTER TABLE bots ADD COLUMN trail_mode TEXT DEFAULT 'ratio'"),
            ("trail_activate_amount", "ALTER TABLE bots ADD COLUMN trail_activate_amount REAL DEFAULT 0"),
            ("trail_activate_ratio", "ALTER TABLE bots ADD COLUMN trail_activate_ratio REAL DEFAULT 0"),
            ("trail_drawdown_amount", "ALTER TABLE bots ADD COLUMN trail_drawdown_amount REAL DEFAULT 0"),
            ("trail_drawdown_ratio", "ALTER TABLE bots ADD COLUMN trail_drawdown_ratio REAL DEFAULT 0"),

            ("auto_stop_on_tp", "ALTER TABLE bots ADD COLUMN auto_stop_on_tp INTEGER DEFAULT 1"),
            ("auto_stop_on_sl", "ALTER TABLE bots ADD COLUMN auto_stop_on_sl INTEGER DEFAULT 1"),
            ("auto_stop_on_trail", "ALTER TABLE bots ADD COLUMN auto_stop_on_trail INTEGER DEFAULT 1"),
        ]

        for col, ddl in migrations:
            if col not in cols:
                print(f"[migrate] adding column: {col}")
                c.execute(ddl)

        c.commit()


# 启动时初始化
_ensure_table()
_migrate()


_MASKED_SECRET = "***"


def _is_masked_secret_value(value) -> bool:
    return isinstance(value, str) and value.strip() == _MASKED_SECRET


def _is_masked_api_key_value(value) -> bool:
    if not isinstance(value, str):
        return False
    value = value.strip()
    return value == _MASKED_SECRET or value.startswith("****")


def _account_has_masked_values(account) -> bool:
    """检测账户快照是否含脱敏占位值（"***" / "****xxxx"）。"""
    if not isinstance(account, dict):
        return False
    if _is_masked_secret_value(account.get("apiSecret")):
        return True
    if _is_masked_secret_value(account.get("passphrase")):
        return True
    if _is_masked_api_key_value(account.get("apiKey")):
        return True
    return False


def _load_bot_exchange_account_raw(bot_id: int):
    """读取 bots.exchangeAccountJson 原始 JSON（不解密，便于原样保留/幂等重加密）。"""
    with _conn() as c:
        row = c.execute(
            "SELECT exchangeAccountJson FROM bots WHERE id=?", (bot_id,)
        ).fetchone()
    if not row:
        return None
    data = _parse_json_field(row["exchangeAccountJson"])
    return data if isinstance(data, dict) else None


def _resolve_exchange_account(base: dict, existing: dict | None = None) -> dict:
    """确定写入 bots.exchangeAccountJson 的账户快照。

    优先级：
    1) payload 显式携带的完整明文 exchangeAccount（如 sync-to-bots 推送）；
    2) 按 exchangeAccountId 从 exchange_accounts 地址簿解析（前端已不回传密钥）；
    3) 以上都不可用时保留原有快照 existing（更新场景），绝不写空覆盖；
    4) 新建且无可用账户时仅在 payload 为非脱敏的局部快照（如模拟盘 exchange 名）时保留。

    任何含脱敏占位值（"***" / "****xxxx"）的候选一律拒绝入库。
    """
    acct = base.get("exchangeAccount")
    if isinstance(acct, dict):
        if _account_has_masked_values(acct):
            print("[bot] 忽略含脱敏占位值的 exchangeAccount，禁止写入 bots.exchangeAccountJson")
        elif acct.get("apiKey") and acct.get("apiSecret") not in (None, "", _MASKED_SECRET):
            return dict(acct)

    account_id = base.get("exchangeAccountId")
    if account_id:
        try:
            from app.services.exchange_account_service import ExchangeAccountService
            from app.database import SessionLocal
            db = SessionLocal()
            try:
                creds = ExchangeAccountService.get_credentials(db, str(account_id))
            finally:
                db.close()
            # 账户存在即采用（模拟账户 apiKey 为空也要带上 exchange 名，
            # 否则 config 生成会回退 binance，导致非币安模拟盘行情源错误）
            if creds:
                if _account_has_masked_values(creds):
                    print(f"[bot] 账户 {account_id} 解析结果含脱敏值，拒绝入库")
                else:
                    return creds
        except Exception as e:
            print(f"[bot] resolve exchange account {account_id} failed: {e}")

    # 查不到/解析失败/脱敏：保留原有账户快照，避免把已有密钥覆盖为空
    if isinstance(existing, dict) and existing and not _account_has_masked_values(existing):
        return dict(existing)

    # 新建场景：允许非脱敏的局部账户快照（例如仅带 exchange 名的模拟盘）
    if isinstance(acct, dict) and not _account_has_masked_values(acct):
        return dict(acct)
    return {}

_alloc_lock = threading.Lock()

# 每 bot 启停互斥锁：同一 bot 的 start/stop/restart/delete/reconcile 串行执行，
# 避免异步启动线程与用户停止/健康巡检交错导致“已停止却仍在跑”的状态错乱。
_bot_locks_guard = threading.Lock()
_bot_locks: dict[int, threading.RLock] = {}


def _get_bot_lock(bot_id: int) -> threading.RLock:
    with _bot_locks_guard:
        lock = _bot_locks.get(bot_id)
        if lock is None:
            lock = threading.RLock()
            _bot_locks[bot_id] = lock
        return lock


def _is_port_available(port: int) -> bool:
    """检查本机端口是否可绑定，避免复用仍被旧进程监听的端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _alloc_port(start=None, end=None):
    """
    为每个 bot 分配 2 个连续端口（long=base, short=base+1）。
    从 start 开始找第一个「base 和 base+1 都未被占用」的位置。
    """
    from config.settings import PORT_START, PORT_END
    start = start if start is not None else PORT_START
    end = end if end is not None else PORT_END

    with _alloc_lock:
        # 查询和选择必须在同一把锁内，避免扫描端口时读到不一致的状态。
        with _conn() as c:
            rows = c.execute(
                "SELECT port FROM bots WHERE port IS NOT NULL"
            ).fetchall()

        used = set()
        for r in rows:
            p = r["port"]
            if p:
                used.add(p)
                used.add(p + 1)   # short 占用的也标记

        port = start
        while port + 1 < end:
            if (
                port not in used
                and (port + 1) not in used
                and _is_port_available(port)
                and _is_port_available(port + 1)
            ):
                return port
            port += 2
    raise RuntimeError(f"no free port in [{start}, {end})")


def _backfill_null_ports():
    """启动时给历史 NULL port 记录补端口"""
    with _conn() as c:
        rows = c.execute("SELECT id FROM bots WHERE port IS NULL").fetchall()
    if not rows:
        return
    for r in rows:
        try:
            p = _alloc_port()
            with _conn() as c:
                c.execute("UPDATE bots SET port=? WHERE id=?", (p, r["id"]))
                c.commit()
            print(f"[port] backfilled bot_id={r['id']} port={p}")
        except Exception as e:
            print(f"[port] backfill failed bot_id={r['id']}: {e}")


_backfill_null_ports()


# ══════════════════════════════════════════════════════════════
# ★ JSON 解析 + fallback helper
# ══════════════════════════════════════════════════════════════
def _parse_json_field(v):
    if v is None:
        return None
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            return json.loads(s)
        except Exception:
            return None
    return None


def _pick_first_not_none(*vals):
    """返回第一个不是 None 的值（注意：{} 是有效值，不算空）"""
    for v in vals:
        if v is not None:
            return v
    return None


# ══════════════════════════════════════════════════════════════
# ★ 根据策略类型把 payload 拆成「老列」+「extraConfig」
# ══════════════════════════════════════════════════════════════
def _split_payload_config(payload: dict, strategy_type: str):
    """
    返回值：
      long_json, short_json, grid_json, extra_json
    规则：
      - dca        → longConfig, shortConfig 老列；extra 为空
      - grid       → gridConfig 老列；extra 为空
      - 其他类型   → 全部塞进 extraConfig（key = meta.config_key）
                     例如 trailing → extra = {"trailingConfig": {...}}
    """
    long_json  = json.dumps({})
    short_json = json.dumps({})
    grid_json  = json.dumps({})
    extra_dict = {}

    if strategy_type == "grid":
        grid_json = json.dumps(payload.get("gridConfig") or {})
    elif strategy_type == "dca":
        long_json  = json.dumps(payload.get("longConfig") or {})
        short_json = json.dumps(payload.get("shortConfig") or {})
    else:
        # ★ 未来新类型：全部进 extraConfig
        meta = get_strategy(strategy_type)
        cfg_key = meta.get("config_key")
        if cfg_key:
            extra_dict[cfg_key] = payload.get(cfg_key) or {}

    extra_json = json.dumps(extra_dict)

    return long_json, short_json, grid_json, extra_json


class BotManager:

    @staticmethod
    def mask_bot_account(bot: dict) -> dict:
        """返回脱敏副本（bot 记录 shallow copy）：exchangeAccountJson 中
        apiSecret/passphrase 置 "***"、apiKey 仅保留后 4 位。
        所有对外接口返回 bot 前必须过此函数，禁止回吐明文密钥。"""
        out = dict(bot)
        acct = out.get("exchangeAccountJson")
        if isinstance(acct, dict):
            out["exchangeAccountJson"] = mask_account(acct)
        return out

    @staticmethod
    def _normalize(row: dict) -> dict:
        bot = dict(row)
        bot["port"] = int(bot.get("port") or 0) or None
        bot["enableLong"] = bool(bot.get("enableLong"))
        bot["enableShort"] = bool(bot.get("enableShort"))
        bot["dryRun"] = bool(bot.get("dryRun", 1))
        
        bot["maxOpenTrades"] = int(bot.get("maxOpenTrades") or BOT_DEFAULTS["maxOpenTrades"])
        # exchangeAccountJson 落库时 apiSecret/passphrase 已加密；
        # 内部读取（生成配置、查余额）需要明文，在此统一解密。
        # 对外接口请用 mask_bot_account() 脱敏后再返回。
        _acct = _parse_json_field(bot.get("exchangeAccountJson"))
        bot["exchangeAccountJson"] = decrypt_account(_acct) if isinstance(_acct, dict) else _acct
        trading_mode = str(bot.get("tradingMode") or BOT_DEFAULTS["tradingMode"]).lower()
        if trading_mode in ("future", "contract", "swap"):
            trading_mode = "futures"
        elif trading_mode not in ("futures", "spot"):
            trading_mode = BOT_DEFAULTS["tradingMode"]
        bot["tradingMode"] = trading_mode
        try:
            bot["leverage"] = min(100, max(1, int(round(float(
                bot.get("leverage") or BOT_DEFAULTS["leverage"]
            )))))
        except (TypeError, ValueError):
            bot["leverage"] = BOT_DEFAULTS["leverage"]
        bot["marginMode"] = bot.get("marginMode") or BOT_DEFAULTS["marginMode"]
        bot["hedgeMode"] = bool(
            bot.get("hedgeMode")
            or (bot["tradingMode"] == "futures" and bot["enableLong"] and bot["enableShort"])
        )

        # ★ 风控字段
        bot["tp_enabled"] = bool(bot.get("tp_enabled"))
        bot["sl_enabled"] = bool(bot.get("sl_enabled"))
        bot["trail_enabled"] = bool(bot.get("trail_enabled"))
        bot["auto_stop_on_tp"] = bool(bot.get("auto_stop_on_tp", 1))
        bot["auto_stop_on_sl"] = bool(bot.get("auto_stop_on_sl", 1))
        bot["auto_stop_on_trail"] = bool(bot.get("auto_stop_on_trail", 1))

        bot["pair"] = _parse_json_field(bot.get("pair")) or []

        # ══════════════════════════════════════════════════════
        # ★ 老列 + extraConfig 双读，老列优先（用 _pick 而非 or，避免 {} 被跳过）
        # ══════════════════════════════════════════════════════
        extra = _parse_json_field(bot.get("extraConfig")) or {}

        bot["longConfig"] = _pick_first_not_none(
            _parse_json_field(bot.get("longConfig")),
            extra.get("longConfig"),
        )
        bot["shortConfig"] = _pick_first_not_none(
            _parse_json_field(bot.get("shortConfig")),
            extra.get("shortConfig"),
        )
        bot["gridConfig"] = _pick_first_not_none(
            _parse_json_field(bot.get("gridConfig")),
            extra.get("gridConfig"),
        )

        # ★ 未来加类型时：在这里按 config_key 解 extra
        # bot["trailingConfig"] = _pick_first_not_none(
        #     _parse_json_field(bot.get("trailingConfig")),
        #     extra.get("trailingConfig"),
        # )

        # ★ 把 extra 里所有 key 也平铺出来（前端可以直接按 configKey 取）
        for k, v in extra.items():
            if k not in bot:
                bot[k] = v

        bot["strategyType"] = bot.get("strategyType") or "dca"
        return bot

    @staticmethod
    def lock(bot_id: int) -> threading.RLock:
        """返回该 bot 的启停互斥锁（可重入）。"""
        return _get_bot_lock(int(bot_id))

    @staticmethod
    def _set_status(bot_id: int, status: str):
        with _conn() as c:
            c.execute("UPDATE bots SET status=? WHERE id=?", (status, bot_id))
            c.commit()

    @staticmethod
    def snapshot_bot_row(bot_id: int):
        """读取 bots 行原始快照（含加密字段），用于配置生成失败时回滚 DB 变更。"""
        with _conn() as c:
            row = c.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def restore_bot_row(bot_id: int, snapshot: dict) -> bool:
        """把 bots 行恢复为 snapshot（不改变 id）。"""
        if not isinstance(snapshot, dict):
            return False
        columns = [key for key in snapshot.keys() if key != "id"]
        if not columns:
            return False
        assignments = ", ".join(f"{col}=?" for col in columns)
        values = [snapshot[col] for col in columns]
        with _conn() as c:
            c.execute(f"UPDATE bots SET {assignments} WHERE id=?", (*values, bot_id))
            c.commit()
        return True

    @staticmethod
    def discard_created_bot(bot_id: int):
        """新建 bot 后配置生成失败时清理 DB 记录与目录。"""
        try:
            ConfigService.remove_bot_dir(bot_id)
        except Exception as e:
            print(f"[BotManager] discard_created_bot remove dir failed bot={bot_id}: {e}")
        with _conn() as c:
            c.execute("UPDATE bots SET port=NULL WHERE id=?", (bot_id,))
            c.execute("DELETE FROM bots WHERE id=?", (bot_id,))
            c.commit()

    @staticmethod
    def get(bot_id: int):
        with _conn() as c:
            row = c.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
        if not row:
            return None
        return BotManager._normalize(row)

    @staticmethod
    def create(payload: dict):
        base = payload["base"]
        risk = payload.get("risk", {})

        # 清理页面异常退出留下的旧草稿，使其端口回到可用池。
        BotManager.cleanup_stale_drafts()
        port = _alloc_port()

        # ★ 按策略类型拆分 config
        strategy_type = (base.get("strategyType") or "dca")
        long_config_json, short_config_json, grid_config_json, extra_config_json = \
            _split_payload_config(payload, strategy_type)

        with _conn() as c:
            cur = c.execute(
                """
                INSERT INTO bots (name, pair, capital,
                                  stakeAmount, leverage, maxOpenTrades, dryRun,
                                  enableLong, enableShort,
                                  status, port,
                                  longConfig, shortConfig, gridConfig, extraConfig, strategyType,
                                  createdAt,
                                  exchangeAccountId, exchangeAccountJson,
                                  tradingMode, marginMode, hedgeMode,
                                  tp_enabled, tp_mode, tp_amount, tp_ratio,
                                  sl_enabled, sl_mode, sl_amount, sl_ratio,
                                  trail_enabled, trail_mode,
                                  trail_activate_amount, trail_activate_ratio,
                                  trail_drawdown_amount, trail_drawdown_ratio,
                                  auto_stop_on_tp, auto_stop_on_sl, auto_stop_on_trail)
                VALUES (?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        'stopped', ?,
                        ?, ?, ?, ?, ?,
                        datetime('now'),
                        ?, ?, ?,
                        ?, ?,
                        ?, ?, ?, ?,  ?, ?, ?, ?,  ?, ?,  ?, ?,  ?, ?,
                        ?, ?, ?)
                """,
                (
                    base["name"], json.dumps(base["pair"]), base["capital"],

                    base.get("stakeAmount", BOT_DEFAULTS["stakeAmount"]),
                    base.get("leverage", BOT_DEFAULTS["leverage"]),
                    base.get("maxOpenTrades", BOT_DEFAULTS["maxOpenTrades"]),
                    int(base.get("dryRun", BOT_DEFAULTS["dryRun"])),

                    int(base["enableLong"]), int(base["enableShort"]),

                    port,
                    long_config_json,
                    short_config_json,
                    grid_config_json,
                    extra_config_json,          # ★ 新增
                    strategy_type,
                    base.get("exchangeAccountId"),
                    json.dumps(encrypt_account(_resolve_exchange_account(base))),

                    base.get("tradingMode", BOT_DEFAULTS["tradingMode"]),
                    base.get("marginMode", BOT_DEFAULTS["marginMode"]),
                    int(base.get("hedgeMode", False)),

                    int(risk.get("tp_enabled", False)),
                    risk.get("tp_mode", RISK_DEFAULTS["tp_mode"]),
                    float(risk.get("tp_amount", 0) or 0),
                    float(risk.get("tp_ratio", 0) or 0),

                    int(risk.get("sl_enabled", False)),
                    risk.get("sl_mode", RISK_DEFAULTS["sl_mode"]),
                    float(risk.get("sl_amount", 0) or 0),
                    float(risk.get("sl_ratio", 0) or 0),

                    int(risk.get("trail_enabled", False)),
                    risk.get("trail_mode", RISK_DEFAULTS["trail_mode"]),
                    float(risk.get("trail_activate_amount", RISK_DEFAULTS["trail_activate_amount"]) or 0),
                    float(risk.get("trail_activate_ratio", RISK_DEFAULTS["trail_activate_ratio"]) or 0),
                    float(risk.get("trail_drawdown_amount", RISK_DEFAULTS["trail_drawdown_amount"]) or 0),
                    float(risk.get("trail_drawdown_ratio", RISK_DEFAULTS["trail_drawdown_ratio"]) or 0),

                    int(risk.get("auto_stop_on_tp", RISK_DEFAULTS["auto_stop_on_tp"])),
                    int(risk.get("auto_stop_on_sl", RISK_DEFAULTS["auto_stop_on_sl"])),
                    int(risk.get("auto_stop_on_trail", RISK_DEFAULTS["auto_stop_on_trail"])),
                ),
            )
            bot_id = cur.lastrowid
            c.commit()

        print(f"[BotManager] created bot_id={bot_id} port={port} type={strategy_type} risk={risk}")
        return BotManager.get(bot_id)

    @staticmethod
    def update(bot_id: int, payload: dict):
        base = payload["base"]
        risk = payload.get("risk", {}) or {}

        strategy_type = (base.get("strategyType") or "dca")
        long_config_json, short_config_json, grid_config_json, extra_config_json = \
            _split_payload_config(payload, strategy_type)
        # 更新时先读取原有账户快照（原始加密 JSON），账户查不到时原样保留
        existing_account = _load_bot_exchange_account_raw(bot_id)
        account_snapshot = _resolve_exchange_account(base, existing=existing_account)

        with _conn() as c:
            c.execute(
                """
                UPDATE bots SET
                    name=?, pair=?, capital=?,
                    stakeAmount=?, leverage=?, dryRun=?, maxOpenTrades=?,
                    enableLong=?, enableShort=?,
                    longConfig=?, shortConfig=?, gridConfig=?, extraConfig=?, strategyType=?,
                    exchangeAccountId=?, exchangeAccountJson=?,
                    tradingMode=?, marginMode=?, hedgeMode=?,

                    tp_enabled=?, tp_mode=?, tp_amount=?, tp_ratio=?,
                    sl_enabled=?, sl_mode=?, sl_amount=?, sl_ratio=?,
                    trail_enabled=?, trail_mode=?,
                    trail_activate_amount=?, trail_activate_ratio=?,
                    trail_drawdown_amount=?, trail_drawdown_ratio=?,
                    auto_stop_on_tp=?, auto_stop_on_sl=?, auto_stop_on_trail=?,

                    updatedAt=datetime('now')
                WHERE id=?
                """,
                (
                    base["name"],
                    json.dumps(base["pair"]),
                    base["capital"],
                    base.get("stakeAmount", BOT_DEFAULTS["stakeAmount"]),
                    base.get("leverage", BOT_DEFAULTS["leverage"]),
                    int(base.get("dryRun", BOT_DEFAULTS["dryRun"])),
                    base.get("maxOpenTrades", BOT_DEFAULTS["maxOpenTrades"]),
                    int(base.get("enableLong", False)),
                    int(base.get("enableShort", False)),
                    long_config_json,
                    short_config_json,
                    grid_config_json,
                    extra_config_json,          # ★ 新增
                    strategy_type,
                    base.get("exchangeAccountId"),
                    json.dumps(encrypt_account(account_snapshot)),
                    base.get("tradingMode", BOT_DEFAULTS["tradingMode"]),
                    base.get("marginMode", BOT_DEFAULTS["marginMode"]),
                    int(base.get("hedgeMode", False)),

                    int(risk.get("tp_enabled", False)),
                    risk.get("tp_mode", RISK_DEFAULTS["tp_mode"]),
                    float(risk.get("tp_amount", 0) or 0),
                    float(risk.get("tp_ratio", 0) or 0),

                    int(risk.get("sl_enabled", False)),
                    risk.get("sl_mode", RISK_DEFAULTS["sl_mode"]),
                    float(risk.get("sl_amount", 0) or 0),
                    float(risk.get("sl_ratio", 0) or 0),

                    int(risk.get("trail_enabled", False)),
                    risk.get("trail_mode", RISK_DEFAULTS["trail_mode"]),
                    float(risk.get("trail_activate_amount", RISK_DEFAULTS["trail_activate_amount"]) or 0),
                    float(risk.get("trail_activate_ratio", RISK_DEFAULTS["trail_activate_ratio"]) or 0),
                    float(risk.get("trail_drawdown_amount", RISK_DEFAULTS["trail_drawdown_amount"]) or 0),
                    float(risk.get("trail_drawdown_ratio", RISK_DEFAULTS["trail_drawdown_ratio"]) or 0),

                    int(risk.get("auto_stop_on_tp", RISK_DEFAULTS["auto_stop_on_tp"])),
                    int(risk.get("auto_stop_on_sl", RISK_DEFAULTS["auto_stop_on_sl"])),
                    int(risk.get("auto_stop_on_trail", RISK_DEFAULTS["auto_stop_on_trail"])),
                    bot_id,
                ),
            )
            c.commit()
        print(f"[BotManager] updated bot_id={bot_id} type={strategy_type} risk={risk}")
        return BotManager.get(bot_id)

    @staticmethod
    def restart(bot_id: int, wait: bool = True):
        """停止后等待端口释放并重新启动机器人，确保新配置/白名单生效"""
        import time as _time

        with _get_bot_lock(bot_id):
            bot = BotManager.get(bot_id)
            if not bot:
                return {"success": False, "error": "bot not found"}

            was_running = bot.get("status") == "running" or (
                    bot.get("port") and not _is_port_available(int(bot["port"]))
            )
            if was_running:
                BotManager.stop(bot_id)
                port = bot.get("port")
                if port:
                    for _ in range(30):
                        if _is_port_available(int(port)) and _is_port_available(int(port) + 1):
                            break
                        _time.sleep(0.2)
                _time.sleep(0.5)

            fresh_bot = BotManager.get(bot_id)
            if not fresh_bot:
                return {"success": False, "error": "bot not found after stop"}

            return BotManager.start(bot_id, wait=wait)

    @staticmethod
    def delete(bot_id: int):
        from app.services.process_service import ProcessService
        with _get_bot_lock(bot_id):
            bot = BotManager.get(bot_id)
            if bot:
                from app.services.position_service import PositionService
                PositionService.archive_bot_trades(bot)
                # Archive the result before stopping/removing the bot's trade database.
                PositionService.archive_bot_profit(bot)
                try:
                    ProcessService.stop_bot(bot)
                except Exception as e:
                    print(f"[BotManager] stop before delete failed bot={bot_id}: {e}")

            # ★ 清 position_service 缓存
            from app.services import position_service
            position_service._snapshot_cache = {
                key: value for key, value in position_service._snapshot_cache.items()
                if key[0] != bot_id
            }
            position_service._snapshot_all_cache.clear()
            for key in list(position_service._last_good_data.keys()):
                if key[0] == bot_id:
                    position_service._last_good_data.pop(key, None)
            for key in list(position_service._custom_data_cache.keys()):
                if key[0] == bot_id:
                    position_service._custom_data_cache.pop(key, None)

            from app.core import runtime
            runtime.ROUND_INFO_BY_BOT.pop(bot_id, None)
            runtime.clear_exit_reasons(bot_id)
            try:
                from app.core.config_manager import ConfigManager
                ConfigManager.delete_bot_kv_like(f"risk_round_{bot_id}")
            except Exception as e:
                print(f"[BotManager] delete risk round kv failed bot={bot_id}: {e}")

            with _conn() as c:
                # 显式释放端口后再删除记录，确保删除流程中断时不会留下端口占用标记。
                c.execute("UPDATE bots SET port=NULL WHERE id=?", (bot_id,))
                c.execute("DELETE FROM bots WHERE id=?", (bot_id,))
                c.commit()

    @staticmethod
    def delete_draft(bot_id: int):
        """
        仅删除 status='draft' 的 bot。
        - 会清理 user_data/bots/{id} 目录
        - 会清理 position_service 缓存（和 delete 一致）
        - 如果 bot 不存在或状态不是 draft，直接返回 False，不抛错
        """
        with _get_bot_lock(bot_id):
            bot = BotManager.get(bot_id)
            if not bot:
                return False
            if bot.get("status") != "draft":
                return False

            # 1. 停进程（正常情况下 draft 不会在跑，但保险）
            try:
                from app.services.process_service import ProcessService
                ProcessService.stop_bot(bot)
            except Exception as e:
                print(f"[BotManager] delete_draft stop failed bot={bot_id}: {e}")

            # 2. 清缓存（和 delete 一致）
            try:
                from app.services import position_service
                position_service._snapshot_cache = {
                    key: value for key, value in position_service._snapshot_cache.items()
                    if key[0] != bot_id
                }
                position_service._snapshot_all_cache.clear()
                for key in list(position_service._last_good_data.keys()):
                    if key[0] == bot_id:
                        position_service._last_good_data.pop(key, None)
                for key in list(position_service._custom_data_cache.keys()):
                    if key[0] == bot_id:
                        position_service._custom_data_cache.pop(key, None)

                from app.core import runtime
                runtime.ROUND_INFO_BY_BOT.pop(bot_id, None)
                runtime.clear_exit_reasons(bot_id)
                from app.core.config_manager import ConfigManager
                ConfigManager.delete_bot_kv_like(f"risk_round_{bot_id}")
            except Exception as e:
                print(f"[BotManager] delete_draft clear cache failed bot={bot_id}: {e}")

            # 3. 删 user_data/bots/{id} 目录
            try:
                ConfigService.remove_bot_dir(bot_id)
            except Exception as e:
                print(f"[BotManager] delete_draft remove dir failed bot={bot_id}: {e}")

            # 4. 删 DB 记录
            with _conn() as c:
                # 显式释放端口后再删除记录，避免后续扩展软删除时端口继续被占用。
                c.execute(
                    "UPDATE bots SET port=NULL WHERE id=? AND status='draft'",
                    (bot_id,),
                )
                c.execute("DELETE FROM bots WHERE id=? AND status='draft'", (bot_id,))
                c.commit()

            print(f"[BotManager] deleted DRAFT bot_id={bot_id}")
            return True

    @staticmethod
    def cleanup_stale_drafts(max_age_minutes: int = 60):
        from datetime import datetime, timedelta
        from app.services.config_service import ConfigService, BOTS_DIR  # ★ 一起 import

        cutoff = datetime.utcnow() - timedelta(minutes=max_age_minutes)
        deleted = []

        with _conn() as c:
            rows = c.execute(
                "SELECT id, createdAt FROM bots WHERE status='draft'"
            ).fetchall()

        for r in rows:
            bot_id = r["id"]
            created = r["createdAt"]
            try:
                created_dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            if created_dt > cutoff:
                continue

            try:
                BotManager.delete_draft(bot_id)
                deleted.append(bot_id)
            except Exception as e:
                print(f"[cleanup] delete draft {bot_id} failed: {e}")

        if deleted:
            print(f"[cleanup] removed stale drafts: {deleted}")
        return deleted

    @staticmethod
    def start(bot_id: int, wait: bool = False):
        """
        启动机器人。
        - 默认 wait=False：后台异步启动，立即返回 {"success": True, "async": True}
        - wait=True：同步等待启动完成（旧行为，保留兼容）
        """
        with _get_bot_lock(bot_id):
            bot = BotManager.get(bot_id)
            if not bot:
                return {"success": False, "error": "bot not found"}
            if bot.get("status") == "draft":
                return {"success": False, "error": "草稿机器人不能启动，请先保存"}

            if wait:
                return BotManager._do_start_sync(bot_id, bot)

            # ★ 乐观置 running，立即返回；后台线程会在锁内再次确认未被 stop 取消
            BotManager._set_status(bot_id, "running")

            t = threading.Thread(
                target=BotManager._do_start_sync,
                args=(bot_id, bot),
                kwargs={"check_cancelled": True},
                daemon=True,
            )
            t.start()

            print(f"[BotManager] start bot={bot_id} 已提交后台启动")
            return {"success": True, "async": True, "bot_id": bot_id}

    @staticmethod
    def _do_start_sync(bot_id: int, bot: dict, check_cancelled: bool = False):
        """实际执行启动（同步阻塞），供后台线程调用。

        全程持有每 bot 启停锁；异步启动在拿到锁后若发现状态已被用户改为
        stopped（例如启动过程中点了停止），则直接放弃启动，避免“停止后仍被拉起”。
        """
        from app.services.process_service import ProcessService
        with _get_bot_lock(bot_id):
            try:
                current = BotManager.get(bot_id)
                if not current:
                    return {"success": False, "error": "bot not found"}
                if current.get("status") == "draft":
                    return {"success": False, "error": "草稿机器人不能启动，请先保存"}
                if check_cancelled and current.get("status") != "running":
                    print(f"[BotManager] start cancelled bot={bot_id}: status={current.get('status')}")
                    return {"success": False, "error": "start cancelled"}

                result = ProcessService.start_bot(current)
                if result.get("success"):
                    BotManager._set_status(bot_id, "running")
                    try:
                        from app.services.risk_service import RiskService
                        RiskService.restore_round(bot_id)
                    except Exception as e:
                        print(f"[BotManager] restore_round 失败 bot={bot_id}: {e}")
                else:
                    # ★ 启动失败 → 改回 stopped
                    BotManager._set_status(bot_id, "stopped")
                    print(f"[BotManager] start failed bot={bot_id}: {result.get('error')}")
                return result
            except Exception as e:
                print(f"[BotManager] _do_start_sync 异常 bot={bot_id}: {e}")
                BotManager._set_status(bot_id, "stopped")
                return {"success": False, "error": str(e)}

    @staticmethod
    def stop(bot_id: int):
        from app.services.process_service import ProcessService
        with _get_bot_lock(bot_id):
            bot = BotManager.get(bot_id)
            if not bot:
                return {"success": False, "error": "bot not found"}

            result = ProcessService.stop_bot(bot)
            BotManager._set_status(bot_id, "stopped")
            return result

    @staticmethod
    def status(bot_id: int):
        from app.services.process_service import ProcessService
        bot = BotManager.get(bot_id)
        if not bot:
            return {"success": False, "error": "bot not found"}
        return ProcessService.status_bot(bot)

    @staticmethod
    def create_draft(strategy_type: str = "dca", dry_run: bool | None = None):
        """创建一个草稿 bot：status='draft'，参数用默认值，允许 pair 为空"""
        default_payload = {
            "base": {
                "name": "未命名机器人",
                "pair": [],
                **BOT_DEFAULTS,
            },
            "risk": {},
            "longConfig": None,
            "shortConfig": None,
        }

        base = default_payload["base"]
        if dry_run is not None:
            base["dryRun"] = dry_run

        # 清理页面异常退出留下的旧草稿，使其端口回到可用池。
        BotManager.cleanup_stale_drafts()
        port = _alloc_port()

        with _conn() as c:
            cur = c.execute(
                """
                INSERT INTO bots (name, pair, capital,
                                  stakeAmount, leverage, maxOpenTrades, dryRun,
                                  enableLong, enableShort,
                                  status, port,
                                  longConfig, shortConfig, gridConfig, extraConfig, strategyType,
                                  createdAt,
                                  tradingMode, marginMode)
                VALUES (?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?,
                        'draft', ?,
                        ?, ?, ?, ?, ?,
                        datetime('now'),
                        ?, ?)
                """,
                (
                    base["name"], json.dumps(base["pair"]), base["capital"],
                    base["stakeAmount"], base["leverage"],
                    base["maxOpenTrades"], int(base["dryRun"]),
                    int(base["enableLong"]), int(base["enableShort"]),
                    port,
                    json.dumps({}),  # longConfig
                    json.dumps({}),  # shortConfig
                    json.dumps({}),  # gridConfig
                    json.dumps({}),  # extraConfig
                    strategy_type,  # ★ 不再写死 "dca"
                    base["tradingMode"],
                    base["marginMode"],
                ),
            )
            bot_id = cur.lastrowid
            c.commit()

        print(f"[BotManager] created DRAFT bot_id={bot_id} port={port} type={strategy_type}")
        return BotManager.get(bot_id)

    @staticmethod
    def list_all(include_draft: bool = False):
        with _conn() as c:
            if include_draft:
                rows = c.execute("SELECT * FROM bots ORDER BY id").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM bots WHERE status != 'draft' ORDER BY id"
                ).fetchall()
        return [BotManager._normalize(r) for r in rows]

    @staticmethod
    def promote(bot_id: int):
        """把 draft 升级为 stopped（正式保存时调用）"""
        with _conn() as c:
            c.execute(
                "UPDATE bots SET status='stopped' WHERE id=? AND status='draft'",
                (bot_id,),
            )
            c.commit()
        return BotManager.get(bot_id)