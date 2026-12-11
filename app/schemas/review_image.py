from pydantic import BaseModel, field_validator

from app.core.validators import validate_http_url


class ReviewImageCreate(BaseModel):
    review_id: int
    image_url: str

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, v):
        return validate_http_url(v)


class ReviewImageResponse(BaseModel):
    id: int
    review_id: int
    image_url: str

    class Config:
        from_attributes = True