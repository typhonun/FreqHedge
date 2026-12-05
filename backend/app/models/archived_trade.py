from sqlalchemy import Boolean, Column, Integer, String, Text, UniqueConstraint

from app.database import Base


class ArchivedTrade(Base):
    __tablename__ = "archived_trades"
    __table_args__ = (
        UniqueConstraint("bot_id", "side", "trade_id", name="uq_archived_trade"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    bot_id = Column(Integer, nullable=False, index=True)
    side = Column(String, nullable=False)
    trade_id = Column(Integer, nullable=False)
    dry_run = Column(Boolean, nullable=False, index=True)
    trade_data = Column(Text, nullable=False)
