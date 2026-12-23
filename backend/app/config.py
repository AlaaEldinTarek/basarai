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
    # Where users approve a Charge Confirmation; MCP links point here.
    WEB_APP_URL: str = "http://localhost:3001"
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

    # Generation queue worker (ADR 0002). Capacity is per container.
    GENERATION_WORKER_ENABLED: bool = True
    WEB_RESERVED_SLOTS: int = Field(default=2, ge=0)
    GENERATION_WORKER_CONCURRENCY: int = Field(default=6, ge=1, le=100)
    GENERATION_LEASE_SECONDS: int = Field(default=60, ge=5)
    GENERATION_HEARTBEAT_SECONDS: int = Field(default=15, ge=1)
    GENERATION_SWEEP_SECONDS: int = Field(default=60, ge=5)
    GENERATION_POLL_SECONDS: float = Field(default=2.0, gt=0)
    AGENT_MAX_WAIT_SECONDS: int = Field(default=60, ge=0)
    WEB_GENERATION_WAIT_SECONDS: float = Field(default=120.0, gt=0)
    GENERATION_SHUTDOWN_GRACE_SECONDS: float = Field(default=25.0, ge=0)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _check_worker_capacity(self):
        if self.WEB_RESERVED_SLOTS >= self.GENERATION_WORKER_CONCURRENCY:
            raise ValueError(
                "WEB_RESERVED_SLOTS must be less than GENERATION_WORKER_CONCURRENCY "
                "so agent jobs can run at all"
            )
        if self.GENERATION_HEARTBEAT_SECONDS * 2 > self.GENERATION_LEASE_SECONDS:
            raise ValueError(
                "GENERATION_HEARTBEAT_SECONDS must be at most half of GENERATION_LEASE_SECONDS"
            )
        return self


settings = Settings()
