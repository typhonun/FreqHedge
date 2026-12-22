# backend/app/models/exchange_account.py
from sqlalchemy import Column, String, Text, DateTime
from datetime import datetime
from app.database import Base


class ExchangeAccount(Base):
    """交易所 API 账户（地址簿）。

    与 bots.exchangeAccountJson 的关系：bot 保存时把账户快照（含加密密钥）
    复制进自己的列，本表只是账户的"地址簿"，删除账户不影响已保存的 bot。

    data 列存完整账户 JSON，其中 apiSecret/passphrase 经
    app.core.crypto.encrypt_account 加密为 enc:v1:<密文>；
    apiKey 与 bots 表口径一致明文存储（对外接口统一脱敏）。
    """
    __tablename__ = "exchange_accounts"

    # 与前端 uid / bots.exchangeAccountId 保持同一字符串体系
    id = Column(String(64), primary_key=True)
    data = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
