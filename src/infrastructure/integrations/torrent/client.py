import base64
from pathlib import Path
from uuid import uuid4

import httpx

from src.config import settings
from src.infrastructure.integrations.torrent.exception import (
    TorrentFailedError,
    TorrentUnavailableError,
)

STATUS_KEYS = [
    "gid",
    "status",
    "totalLength",
    "completedLength",
    "downloadSpeed",
    "uploadSpeed",
    "connections",
    "numSeeders",
    "infoHash",
    "errorCode",
    "errorMessage",
]
DOWNLOAD_OPTIONS = {
    "seed-time": "0",
    "follow-torrent": "false",
    "bt-remove-unselected-file": "true",
    "allow-overwrite": "true",
    "auto-file-renaming": "false",
}


class TorrentClient:
    def __init__(self, url: str, secret: str, timeout: float) -> None:
        self._url = url
        self._token = f"token:{secret}"
        self._http = httpx.AsyncClient(timeout=timeout, trust_env=False)

    async def _call(self, method: str, *params: object) -> object:
        body = {
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": f"aria2.{method}",
            "params": [self._token, *params],
        }
        try:
            response = await self._http.post(self._url, json=body)
            answer = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise TorrentUnavailableError(
                f"torrent daemon is not reachable: {type(error).__name__}"
            ) from None
        if "error" in answer:
            raise TorrentFailedError(
                f"torrent daemon: {answer['error'].get('message', 'error')}"
            )
        return answer["result"]

    async def fetch_metadata(self, gid: str, magnet: str, directory: Path) -> None:
        await self._call(
            "addUri",
            [magnet],
            {
                **DOWNLOAD_OPTIONS,
                "gid": gid,
                "dir": str(directory),
                "bt-metadata-only": "true",
                "bt-save-metadata": "true",
            },
        )

    async def add(
        self, gid: str, torrent: bytes, directory: Path, indices: list[int]
    ) -> None:
        await self._call(
            "addTorrent",
            base64.b64encode(torrent).decode(),
            [],
            {
                **DOWNLOAD_OPTIONS,
                "gid": gid,
                "dir": str(directory),
                "select-file": ",".join(map(str, indices)),
            },
        )

    async def status(self, gid: str) -> dict | None:
        try:
            return await self._call("tellStatus", gid, STATUS_KEYS)
        except TorrentFailedError as error:
            if "not found" in error.message:
                return None
            raise

    async def files(self, gid: str) -> list[dict]:
        return await self._call("getFiles", gid)

    async def remove(self, gid: str) -> None:
        for method in ("forceRemove", "removeDownloadResult"):
            try:
                await self._call(method, gid)
            except TorrentFailedError:
                continue

    async def version(self) -> str:
        return (await self._call("getVersion"))["version"]

    async def close(self) -> None:
        await self._http.aclose()


def create_torrent() -> TorrentClient:
    return TorrentClient(
        settings.torrent.RPC_URL,
        settings.torrent.RPC_SECRET.get_secret_value(),
        settings.torrent.RPC_TIMEOUT,
    )
