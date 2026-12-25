from datetime import datetime
from enum import Enum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator


class ProviderEnum(str, Enum):
    openai = "openai"
    gemini = "gemini"


class LogoModeEnum(str, Enum):
    none = "none"
    prompt = "prompt"
    watermark = "watermark"
    both = "both"


class GenerationStatusEnum(str, Enum):
    pending = "pending"
    processing = "processing"
    succeeded = "succeeded"
    failed = "failed"


class GenerationSourceEnum(str, Enum):
    """Where a Generation was requested from; set by the server, never the caller."""

    web = "web"
    mcp = "mcp"
    api = "api"
    unknown = "unknown"


class PlatformPresetEnum(str, Enum):
    instagram_post = "instagram_post"
    instagram_story = "instagram_story"
    instagram_reel_cover = "instagram_reel_cover"
    facebook_post = "facebook_post"
    facebook_cover = "facebook_cover"
    facebook_story = "facebook_story"
    twitter_post = "twitter_post"
    twitter_header = "twitter_header"
    linkedin_post = "linkedin_post"
    linkedin_banner = "linkedin_banner"
    tiktok_video_cover = "tiktok_video_cover"
    youtube_thumbnail = "youtube_thumbnail"
    youtube_banner = "youtube_banner"


class BasedOnKindEnum(str, Enum):
    """How a Generation relates to its Based-On Generation (ADR 0006)."""

    reuse = "reuse"
    variation = "variation"
    edit = "edit"


class GenerateRequest(BaseModel):
    # The prompt; for an Edit, the instruction for changing the image; for a
    # Variation, an optional note added to its fixed instruction.
    prompt: str | None = Field(None, max_length=4000)
    provider: ProviderEnum
    platform_preset: PlatformPresetEnum
    logo_mode: LogoModeEnum = LogoModeEnum.none
    # An earlier Generation of the same Brand this one is based on (ADR 0006).
    # Reuse is the default kind when a Based-On Generation is given.
    based_on_generation_id: UUID | None = None
    kind: Literal["reuse", "variation", "edit"] | None = None

    @model_validator(mode="after")
    def default_kind(self):
        if self.kind is not None and self.based_on_generation_id is None:
            raise ValueError("kind needs based_on_generation_id")
        if self.based_on_generation_id is not None and self.kind is None:
            self.kind = "reuse"
        if self.prompt is None and self.kind != "variation":
            raise ValueError("prompt is required" if self.kind != "edit" else "An Edit needs an instruction in prompt")
        return self

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if len(v) < 3:
            raise ValueError("Prompt must be at least 3 characters after trimming")
        if len(v) > 4000:
            raise ValueError("Prompt must be at most 4000 characters after trimming")
        return v


class GenerationResponse(BaseModel):
    id: str
    prompt: str
    provider: ProviderEnum
    model: str
    platform_preset: PlatformPresetEnum
    width: int
    height: int
    logo_mode: LogoModeEnum
    status: GenerationStatusEnum
    image_url: str | None
    download_filename: str | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None
    based_on_generation_id: str | None = None
    based_on_kind: BasedOnKindEnum | None = None
    # Whether a Variation or Edit can be based on it; false means Reuse only.
    variation_and_edit_available: bool = False


class GenerationHistoryStatusEnum(str, Enum):
    succeeded = "succeeded"
    failed = "failed"


class GenerationHistoryItem(BaseModel):
    id: str
    prompt_excerpt: str
    provider: ProviderEnum
    model: str
    platform_preset: PlatformPresetEnum
    width: int
    height: int
    logo_mode: LogoModeEnum
    status: GenerationHistoryStatusEnum
    image_url: str | None
    preview_url: str | None = None
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


class GenerationHistoryPage(BaseModel):
    items: list[GenerationHistoryItem]
    next_cursor: str | None
    page_size: Literal[24]


class GenerationDetailResponse(BaseModel):
    id: str
    prompt: str
    provider: ProviderEnum
    model: str
    platform_preset: PlatformPresetEnum
    width: int
    height: int
    logo_mode: LogoModeEnum
    status: GenerationHistoryStatusEnum
    provider_request_id: str | None
    image_url: str | None
    preview_url: str | None = None
    download_filename: str | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None
    based_on_generation_id: str | None = None
    based_on_kind: BasedOnKindEnum | None = None
    # Whether a Variation or Edit can be based on it; false means Reuse only.
    variation_and_edit_available: bool = False
