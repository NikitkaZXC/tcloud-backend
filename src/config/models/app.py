import base64
import binascii
import tomllib
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import SettingsConfigDict

from src.config.base import BaseSettings

PYPROJECT = Path(__file__).parents[3] / "pyproject.toml"


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_")

    TITLE: str = "tcloud"
    VERSION: str = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
    SECRET_KEY: SecretStr = Field(min_length=32)
    ENCRYPTION_KEY: SecretStr | None = None
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    MAX_BODY_SIZE: int = 1024 * 1024
    MAX_PENDING_USERS: int = 100
    INVITATION_DAYS: int = 30
    USER_MAX_STORAGES: int = 3
    USERS_MAX_STORAGES: int = 300
    WEBDAV_REQUIRE_HTTPS: bool = True
    REGISTER_POW_BITS: int = Field(default=17, ge=0, le=32)
    REGISTER_POW_TTL: int = 300
    DOCS_URL: str = "/docs"
    OPENAPI_URL: str = "/openapi.json"
    REDOC_URL: str = "/redoc"
    IS_ALLOWED_CREDENTIALS: bool = True
    ALLOWED_ORIGINS: list[str] = []
    ALLOWED_METHODS: list[str] = ["*"]
    ALLOWED_HEADERS: list[str] = ["*"]
    EXPOSED_HEADERS: list[str] = [
        "Accept-Ranges",
        "Content-Disposition",
        "Content-Range",
        "Retry-After",
        "Upload-Offset",
    ]

    @property
    def docs_paths(self) -> tuple[str, ...]:
        docs = (
            (self.DOCS_URL, f"{self.DOCS_URL}/oauth2-redirect") if self.DOCS_URL else ()
        )
        return tuple(path for path in (*docs, self.REDOC_URL, self.OPENAPI_URL) if path)

    @property
    def set_app_attributes(self) -> dict:
        return {
            "title": self.TITLE,
            "version": self.VERSION,
            "docs_url": self.DOCS_URL,
            "openapi_url": self.OPENAPI_URL,
            "redoc_url": self.REDOC_URL,
            "swagger_ui_oauth2_redirect_url": f"{self.DOCS_URL}/oauth2-redirect",
        }

    @field_validator("ENCRYPTION_KEY")
    @classmethod
    def check_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        try:
            key = base64.b64decode(value.get_secret_value(), validate=True)
        except binascii.Error as error:
            raise ValueError("ENCRYPTION_KEY must be base64") from error
        if len(key) != 32:
            raise ValueError("ENCRYPTION_KEY must be 32 bytes in base64")
        return value

    @property
    def encryption_key(self) -> bytes | None:
        if self.ENCRYPTION_KEY is None:
            return None
        return base64.b64decode(self.ENCRYPTION_KEY.get_secret_value())
