from pydantic import BaseModel, Field, field_validator
from typing import List, Optional
from datetime import datetime

from app.core.validators import validate_http_url


class ReviewCreate(BaseModel):
    organization_id: int
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = None
    photo_urls: Optional[List[str]] = None

    @field_validator("photo_urls")
    @classmethod
    def validate_photo_urls(cls, v):
        if v is None:
            return v
        return [validate_http_url(url) for url in v]


class ReviewUpdate(BaseModel):
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    comment: Optional[str] = None


class ReviewResponse(BaseModel):
    id: int
    user_id: int
    organization_id: int
    rating: int
    comment: Optional[str]
    created_at: datetime
    status: str
    user_name: Optional[str] = None
    photo_urls: List[str] = []

    class Config:
        from_attributes = True