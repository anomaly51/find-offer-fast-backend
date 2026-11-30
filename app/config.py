from pathlib import Path
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FOF_", env_file=".env", extra="ignore")
    database_url: str = "postgresql+psycopg://studycircle:local-development-only@localhost:54329/studycircle"
    admin_email: str = "catprogrammer.vlad@gmail.com"
    google_client_id: str = ""
    redis_url: str = ""
    redis_prefix: str = "fof:v1"
    cache_seconds: int = 15
    trusted_proxy_cidrs: list[str] = ["10.42.0.0/16"]
    version: str = "0.6.0"
    app_env: Literal["development", "test", "production"] = "development"
    demo_mode: bool = False
    upload_dir: Path = Path("data/photos")
    fcm_enabled: bool = False
    session_days: int = 14

    @field_validator("admin_email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if "@" not in value or " " in value:
            raise ValueError("Invalid admin email")
        return value

    @model_validator(mode="after")
    def protect_production(self):
        if not self.database_url.startswith("postgresql"):
            raise ValueError("PostgreSQL is required")
        if self.app_env == "production" and (self.demo_mode or not self.google_client_id):
            raise ValueError("Production requires Google OAuth and forbids demo access")
        if self.app_env == "production" and not self.redis_url:
            raise ValueError("Production requires Redis")
        if self.demo_mode and self.app_env != "test" and not self.database_url.split("?")[0].endswith("_demo"):
            raise ValueError("Demo mode requires a separate database ending in _demo")
        return self
