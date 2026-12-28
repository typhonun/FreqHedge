# app/db.py
import sqlite3
from pathlib import Path
from sqlalchemy.orm import sessionmaker
from app.database import engine
# app/db.py
from pathlib import Path

# app/db.py -> app/ -> backend/
BASE_DIR = Path(__file__).resolve().parents[1]     # backend/
DATA_DIR = BASE_DIR / "data"                       # backend/data/
DATA_DIR.mkdir(exist_ok=True)

DB_FILE = DATA_DIR / "strategy.db"
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

def get_conn():
    conn = sqlite3.connect(
        str(DB_FILE),
        check_same_thread=False,
        timeout=10,
    )
    conn.row_factory = sqlite3.Row
    # WAL：回测/实盘策略/后端三方并发读写 bot_kv 时减少锁竞争
    # （journal_mode 为数据库级持久设置，重复执行是无害 no-op）
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return conn


def init_db():
    conn = get_conn()
    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS strategy_config(
            side TEXT PRIMARY KEY,
            config_json TEXT NOT NULL,
            update_time DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """)
        conn.commit()
    finally:
        conn.close()
    print(f"[db] initialized: {DB_FILE}")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()