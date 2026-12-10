import base64
import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit

from src.infrastructure.integrations.torrent.exception import InvalidTorrentError

MAX_DEPTH = 64
MAX_TRACKERS = 50
INTEGER = re.compile(rb"0|-?[1-9][0-9]*")
LENGTH = re.compile(rb"0|[1-9][0-9]*")
HEX_HASH = re.compile(r"[0-9a-fA-F]{40}")
BASE32_HASH = re.compile(r"[A-Za-z2-7]{32}")
TRACKER_SCHEMES = ("http", "https", "udp")


@dataclass
class TorrentFile:
    index: int
    path: list[str]
    size: int
    pad: bool = False


@dataclass
class Metainfo:
    name: str
    info_hash: str
    files: list[TorrentFile] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files if not item.pad)


@dataclass
class Magnet:
    uri: str
    info_hash: str
    name: str | None


def _decode(data: bytes, pos: int, depth: int, spans: dict) -> tuple[object, int]:
    if depth > MAX_DEPTH:
        raise InvalidTorrentError("torrent is nested too deeply")
    head = data[pos : pos + 1]
    if head == b"i":
        end = data.index(b"e", pos)
        if not INTEGER.fullmatch(data[pos + 1 : end]):
            raise InvalidTorrentError("bad integer in torrent")
        return int(data[pos + 1 : end]), end + 1
    if head in (b"l", b"d"):
        pos += 1
        items: list = []
        while data[pos : pos + 1] != b"e":
            if pos >= len(data):
                raise InvalidTorrentError("torrent is truncated")
            start = pos
            item, pos = _decode(data, pos, depth + 1, spans)
            items.append(item)
            if head == b"d" and len(items) % 2 == 0:
                if depth == 0 and items[-2] == b"info":
                    spans["info"] = (start, pos)
        if head == b"l":
            return items, pos + 1
        keys = items[::2]
        if len(items) % 2 or not all(isinstance(key, bytes) for key in keys):
            raise InvalidTorrentError("bad dictionary in torrent")
        return dict(zip(keys, items[1::2])), pos + 1
    colon = data.index(b":", pos)
    if not LENGTH.fullmatch(data[pos:colon]):
        raise InvalidTorrentError("bad string in torrent")
    end = colon + 1 + int(data[pos:colon])
    if end > len(data):
        raise InvalidTorrentError("torrent is truncated")
    return data[colon + 1 : end], end


def _text(source: dict, key: bytes) -> object:
    value = source.get(key + b".utf-8", source.get(key))
    if isinstance(value, list):
        return [_text({b"": item}, b"") for item in value]
    if not isinstance(value, bytes):
        raise InvalidTorrentError(f"{key.decode()} is missing in the torrent")
    return value.decode("utf-8", errors="replace")


def _size(value: object) -> int:
    if not isinstance(value, int) or value < 0:
        raise InvalidTorrentError("bad file length in torrent")
    return value


def parse_torrent(data: bytes) -> Metainfo:
    spans: dict = {}
    try:
        root, end = _decode(data, 0, 0, spans)
    except ValueError, IndexError, RecursionError:
        raise InvalidTorrentError("not a valid .torrent file") from None
    info = root.get(b"info") if isinstance(root, dict) else None
    if end != len(data) or not isinstance(info, dict) or "info" not in spans:
        raise InvalidTorrentError("not a valid .torrent file")
    if not isinstance(info.get(b"piece length"), int):
        raise InvalidTorrentError("piece length is missing in the torrent")
    name = _text(info, b"name")
    start, stop = spans["info"]
    meta = Metainfo(name=name, info_hash=hashlib.sha1(data[start:stop]).hexdigest())
    if b"files" in info:
        if not isinstance(info[b"files"], list):
            raise InvalidTorrentError("bad file list in torrent")
        for index, item in enumerate(info[b"files"], start=1):
            if not isinstance(item, dict):
                raise InvalidTorrentError("bad file list in torrent")
            path = _text(item, b"path")
            if not isinstance(path, list):
                raise InvalidTorrentError("bad file path in torrent")
            attr = item.get(b"attr")
            meta.files.append(
                TorrentFile(
                    index=index,
                    path=[name, *path],
                    size=_size(item.get(b"length")),
                    pad=isinstance(attr, bytes) and b"p" in attr,
                )
            )
    elif b"length" in info:
        meta.files.append(
            TorrentFile(index=1, path=[name], size=_size(info[b"length"]))
        )
    else:
        raise InvalidTorrentError("BitTorrent v2-only torrents are not supported")
    return meta


def parse_magnet(raw: str) -> Magnet:
    parts = urlsplit(raw.strip())
    if parts.scheme.lower() != "magnet":
        raise InvalidTorrentError("not a magnet link")
    params = parse_qsl(parts.query)
    hashes = {
        value[9:]
        for key, value in params
        if key == "xt" and value.startswith("urn:btih:")
    }
    if len(hashes) != 1:
        raise InvalidTorrentError("magnet link needs exactly one urn:btih info hash")
    info_hash = hashes.pop()
    if BASE32_HASH.fullmatch(info_hash):
        info_hash = base64.b32decode(info_hash.upper()).hex()
    elif not HEX_HASH.fullmatch(info_hash):
        raise InvalidTorrentError("bad info hash in the magnet link")
    info_hash = info_hash.lower()
    name = next((value for key, value in params if key == "dn"), None)
    trackers = [
        value
        for key, value in params
        if key == "tr" and urlsplit(value).scheme.lower() in TRACKER_SCHEMES
    ][:MAX_TRACKERS]
    query = [("dn", name)] if name else []
    query += [("tr", tracker) for tracker in trackers]
    uri = f"magnet:?xt=urn:btih:{info_hash}"
    return Magnet(
        uri=f"{uri}&{urlencode(query)}" if query else uri,
        info_hash=info_hash,
        name=name,
    )
