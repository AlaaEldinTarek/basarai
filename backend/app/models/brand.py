from datetime import datetime

from pydantic import BaseModel, StrictBool, field_validator


def _validate_brand_name(v: str) -> str:
    v = v.strip()
    if len(v) < 2 or len(v) > 120:
        raise ValueError("Brand name must be between 2 and 120 characters")
    return v


class CreateBrandRequest(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _validate_brand_name(v)


class UpdateBrandRequest(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _validate_brand_name(v)


class BrandResponse(BaseModel):
    id: str
    name: str
    logo_url: str | None = None
    kit_status: str = "not_started"
    created_at: datetime
    updated_at: datetime


class BrandListItem(BaseModel):
    id: str
    name: str
    logo_url: str | None = None
    kit_status: str = "not_started"
    created_at: datetime


class DeleteBrandRequest(BaseModel):
    confirm_name: str


class AgentAccess(BaseModel):
    """A Brand's Agent Access switch: whether Agent Connections may see and use it."""

    agent_access_enabled: StrictBool


class LogoUploadResponse(BaseModel):
    logo_url: str
