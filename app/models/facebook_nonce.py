from datetime import datetime

from sqlalchemy import Column, DateTime, String

from app.db.database import Base


class FacebookNonce(Base):
    __tablename__ = "facebook_nonces"

    nonce = Column(String(64), primary_key=True)
    expires_at = Column(DateTime, nullable=False, index=True)
