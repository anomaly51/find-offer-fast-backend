from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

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
    version: str = "1.0.0"
    app_env: Literal["development", "test", "production"] = "development"
    demo_mode: bool = False
    upload_dir: Path = Path("data/photos")
    session_days: int = 30
    # The whole group lives by one calendar: a report belongs to the day it was sent on.
    group_timezone: str = "Europe/Kyiv"
    daily_max: int = 500  # hryvnias a friend can earn per day
    amount_step: int = 50
    max_upload_mb: int = 20
    max_attachments: int = 10
    # The public half of the key that signs app updates; empty: nobody can publish one.
    release_public_key: str = "nglSBSTNX/ENGDLuR3k2qNIuGoGTrVl4v3EkOtir8xE="

    @field_validator("admin_email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if "@" not in value or " " in value:
            raise ValueError("Invalid admin email")
        return value

    @field_validator("group_timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        ZoneInfo(value)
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
