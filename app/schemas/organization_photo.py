from pydantic import BaseModel, field_validator
from datetime import datetime

from app.core.validators import validate_http_url


class OrganizationPhotoCreate(BaseModel):
    photo_url: str

    @field_validator("photo_url")
    @classmethod
    def validate_photo_url(cls, v):
        return validate_http_url(v)


class OrganizationPhotoResponse(BaseModel):
    id: int
    organization_id: int
    photo_url: str
    created_at: datetime

    class Config:
        from_attributes = True
