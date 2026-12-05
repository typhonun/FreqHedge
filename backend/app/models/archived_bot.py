from sqlalchemy import Boolean, Column, Integer, String

from app.database import Base


class ArchivedBot(Base):
    __tablename__ = "archived_bots"

    bot_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    dry_run = Column(Boolean, nullable=False, index=True)
