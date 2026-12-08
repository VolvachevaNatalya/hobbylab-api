from sqlalchemy import Column, DateTime, Integer, String

from app.db.database import Base


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"

    key = Column(String(255), primary_key=True)
    window_start = Column(DateTime, nullable=False)
    hits = Column(Integer, nullable=False, default=0)
