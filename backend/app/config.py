from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    MCP_ENABLED: bool = False
    MCP_GENERATION_ENABLED: bool = False
    MCP_GENERATION_WAIT_SECONDS: int = Field(default=40, ge=0, le=120)
    AGENT_MAX_CONCURRENT_GENERATIONS: int = Field(default=2, gt=0)
    AGENT_MAX_GENERATIONS_PER_HOUR: int = Field(default=20, gt=0)
    AGENT_MAX_GENERATIONS_PER_DAY: int = Field(default=100, gt=0)
    MCP_RESOURCE_URL: str = ""
    CLERK_SECRET_KEY: SecretStr | None = None

    @model_validator(mode="after")
    def validate_mcp(self):
        if self.MCP_ENABLED:
            url = urlsplit(self.MCP_RESOURCE_URL)
            local = url.hostname in {"localhost", "127.0.0.1", "::1"}
            if (
                not url.hostname
                or url.path != "/mcp"
                or url.username is not None
                or url.query
                or url.fragment
                or not self.CLERK_SECRET_KEY
                or (url.scheme != "https" and not (local and url.scheme == "http"))
            ):
                raise ValueError(
                    "MCP requires CLERK_SECRET_KEY and an HTTPS MCP_RESOURCE_URL ending in /mcp"
                )
        return self

    SUPABASE_URL: str
    SUPABASE_SECRET_KEY: str
    CLERK_ISSUER: str
    CLERK_AUTHORIZED_PARTIES: str
    STORAGE_BUCKET: str = "brand-assets"
    GENERATIONS_BUCKET: str = "brand-generations"
    SIGNED_URL_TTL_SECONDS: int = Field(default=86400, gt=0)
    ADMIN_EMAILS: str = ""
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    CORS_ORIGINS: str = "http://localhost:3001,http://127.0.0.1:3001,http://localhost,http://localhost:3000"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
