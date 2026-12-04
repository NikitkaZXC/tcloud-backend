from pydantic import BaseModel
from pydantic_settings import SettingsConfigDict

from src.config.base import BaseSettings


class RateLimitRule(BaseModel):
    limit: int
    window: int


class RateLimitSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RATE_LIMIT_", env_nested_delimiter="__"
    )

    ENABLED: bool = True
    PREFIX: str = "rate_limit"

    SIGNIN_IP: RateLimitRule = RateLimitRule(limit=20, window=60)
    SIGNIN_LOGIN: RateLimitRule = RateLimitRule(limit=10, window=900)
    REGISTER_IP: RateLimitRule = RateLimitRule(limit=5, window=3600)
    REGISTER_CHALLENGE_IP: RateLimitRule = RateLimitRule(limit=30, window=60)
    REFRESH_IP: RateLimitRule = RateLimitRule(limit=60, window=60)
    HEALTH_IP: RateLimitRule = RateLimitRule(limit=120, window=60)
    TELEGRAM_LOGIN_USER: RateLimitRule = RateLimitRule(limit=10, window=600)
    UPLOAD_USER: RateLimitRule = RateLimitRule(limit=300, window=60)
    UPLOAD_BATCH_USER: RateLimitRule = RateLimitRule(limit=30, window=60)
    TELEGRAM_SEND_MINUTE_USER: RateLimitRule = RateLimitRule(limit=15, window=60)
    TELEGRAM_SEND_DAY_USER: RateLimitRule = RateLimitRule(limit=1000, window=86400)
    TELEGRAM_WRITE_USER: RateLimitRule = RateLimitRule(limit=60, window=600)
    INVITE_USER: RateLimitRule = RateLimitRule(limit=20, window=3600)
    STORAGE_CREATE_USER: RateLimitRule = RateLimitRule(limit=5, window=3600)
    ARCHIVE_USER: RateLimitRule = RateLimitRule(limit=30, window=3600)
    PREVIEWS_BACKFILL_USER: RateLimitRule = RateLimitRule(limit=3, window=3600)
    TASK_CLEAR_USER: RateLimitRule = RateLimitRule(limit=30, window=60)
    PREVIEWS_CLEAR_USER: RateLimitRule = RateLimitRule(limit=3, window=3600)
    FILE_READ_USER: RateLimitRule = RateLimitRule(limit=3000, window=60)
    API_USER: RateLimitRule = RateLimitRule(limit=1200, window=60)
    SHARE_IP: RateLimitRule = RateLimitRule(limit=600, window=60)
    SHARE_UPLOAD_IP: RateLimitRule = RateLimitRule(limit=60, window=60)
    SHARE_ARCHIVE_IP: RateLimitRule = RateLimitRule(limit=10, window=3600)
    SHARE_UNLOCK_IP: RateLimitRule = RateLimitRule(limit=10, window=60)
    SHARE_UNLOCK_FREE: int = 5
    SHARE_UNLOCK_LINK_MAX_DELAY: int = 60
    SHARE_UNLOCK_IP_MAX_DELAY: int = 3600
    SHARE_LINK_STREAMS: int = 4
    DAV_USER: RateLimitRule = RateLimitRule(limit=3000, window=60)
    DAV_PASSWORD_USER: RateLimitRule = RateLimitRule(limit=60, window=600)
    DAV_AUTH_FREE: int = 5
    DAV_AUTH_IP_MAX_DELAY: int = 3600
    DAV_AUTH_LOGIN_MAX_DELAY: int = 900
