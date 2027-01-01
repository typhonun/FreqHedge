# backend/app/models/license.py
from sqlalchemy import Column, Integer, String, Text, DateTime
from datetime import datetime
from app.database import Base


class LicenseState(Base):
    """本地授权状态（单例行 id=1）。

    - instance_id：首次启动生成并持久化，作为激活标识；
    - token：授权服务签发的 Ed25519 令牌（离线可验签）；
    - last_success_at：最近一次成功激活/心跳时间，用于断网宽限计算。
    """
    __tablename__ = "license_state"

    id = Column(Integer, primary_key=True)
    instance_id = Column(String(64), nullable=False, default="")
    license_key = Column(String(64), nullable=True)
    token = Column(Text, nullable=True)
    plan = Column(String(32), nullable=True)
    status = Column(String(32), nullable=False, default="unlicensed")
    last_success_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_error = Column(String(255), nullable=True)
