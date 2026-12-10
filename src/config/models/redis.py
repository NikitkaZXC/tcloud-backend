from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from src.config.base import BaseSettings


class RedisSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REDIS_")

    HOST: str = "redis"
    PORT: int = 6379
    USER: str = ""
    PASSWORD: SecretStr = SecretStr("")
    DB: int = 0
    PREFIX: str = "tcloud"
    CACHE_TTL: int = 180
    THUMB_CACHE_MB: int = 64
