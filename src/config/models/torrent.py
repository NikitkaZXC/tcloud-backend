from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict

from src.config.base import BaseSettings


class TorrentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TORRENT_")

    RPC_URL: str = "http://torrent:6800/jsonrpc"
    RPC_SECRET: SecretStr = SecretStr("")
    RPC_TIMEOUT: float = 10.0
    DIR: Path = Path("data/torrents")
    POLL_INTERVAL: float = 2.0
