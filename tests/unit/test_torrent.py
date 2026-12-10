import hashlib

import pytest

from src.application.exception import TooManyItemsError
from src.application.schemas import TorrentSettingsServiceRead
from src.application.services.torrent_job import listing, torrent_gid
from src.infrastructure.integrations.torrent import (
    InvalidTorrentError,
    parse_magnet,
    parse_torrent,
)
from src.utilities.parsers import check_segment, clean_segment
from tests.fakes import bencode, make_torrent

HASH = "c9e15763f722f23e98a29decdfae341b98d53056"


def test_single_file_torrent():
    data = make_torrent("movie.mkv")
    meta = parse_torrent(data)
    assert meta.name == "movie.mkv" and meta.size == 5
    assert [(item.index, item.path) for item in meta.files] == [(1, ["movie.mkv"])]
    info = bencode(
        {"length": 5, "name": "movie.mkv", "piece length": 16384, "pieces": b"\0" * 20}
    )
    assert meta.info_hash == hashlib.sha1(info).hexdigest()


def test_multi_file_torrent_keeps_order_and_pads():
    info = {
        "name": "album",
        "piece length": 16384,
        "pieces": b"",
        "files": [
            {"path": ["b", "2.flac"], "length": 10},
            {"path": [".pad", "1"], "length": 6, "attr": "p"},
            {"path": ["a.flac"], "length": 20, "path.utf-8": ["а.flac"]},
        ],
    }
    meta = parse_torrent(bencode({"info": info}))
    assert [item.path for item in meta.files] == [
        ["album", "b", "2.flac"],
        ["album", ".pad", "1"],
        ["album", "а.flac"],
    ]
    assert [item.pad for item in meta.files] == [False, True, False]
    assert meta.size == 30


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"garbage",
        b"d4:infod4:name1:xee"[:-3],
        bencode({"info": {"name": "x", "piece length": 1, "pieces": b""}}),
        bencode({"info": {"name": "x", "length": -1, "piece length": 1}}),
        bencode({"announce": "x"}),
        b"l" * 200 + b"e" * 200,
        make_torrent("x") + b"junk",
    ],
)
def test_bad_torrents_rejected(data):
    with pytest.raises(InvalidTorrentError):
        parse_torrent(data)


def test_magnet_normalized():
    magnet = parse_magnet(
        f"magnet:?xt=urn:btih:{HASH.upper()}&dn=Big+Buck&tr=udp://t.example:1337"
        "&tr=file:///etc/passwd&as=http://10.0.0.1/x&ws=http://127.0.0.1/"
    )
    assert magnet.info_hash == HASH and magnet.name == "Big Buck"
    assert magnet.uri == (
        f"magnet:?xt=urn:btih:{HASH}&dn=Big+Buck&tr=udp%3A%2F%2Ft.example%3A1337"
    )


def test_magnet_base32_hash():
    import base64

    encoded = base64.b32encode(bytes.fromhex(HASH)).decode()
    assert parse_magnet(f"magnet:?xt=urn:btih:{encoded}").info_hash == HASH


@pytest.mark.parametrize(
    "raw",
    [
        "http://example.com/x.torrent",
        "magnet:?dn=x",
        "magnet:?xt=urn:btih:zz",
        f"magnet:?xt=urn:btih:{HASH}&xt=urn:btih:{'0' * 40}",
    ],
)
def test_bad_magnets_rejected(raw):
    with pytest.raises(InvalidTorrentError):
        parse_magnet(raw)


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("..", None),
        (".", None),
        ("  ", None),
        ("a/b", "a_b"),
        ("a\\b", "a_b"),
        ("evil\x00\x1f.txt", "evil__.txt"),
        ("‮gnp.exe", "_gnp.exe"),
        ("normal name.mkv", "normal name.mkv"),
    ],
)
def test_clean_segment(raw, clean):
    assert clean_segment(raw) == clean
    if clean:
        check_segment(clean, new=True)


def test_clean_segment_truncates_keeping_extension():
    cleaned = clean_segment("я" * 300 + ".mkv")
    assert cleaned.endswith(".mkv") and len(cleaned.encode()) <= 255
    check_segment(cleaned, new=True)


def test_listing_skips_traversal_and_limits_files():
    meta = parse_torrent(make_torrent("t", [(["ok.txt"], 3), (["..", "x"], 4)]))
    files = listing(meta, TorrentSettingsServiceRead())
    assert [(item["path"], item["skipped"]) for item in files] == [
        ("t/ok.txt", None),
        (None, "invalid_path"),
    ]
    with pytest.raises(TooManyItemsError):
        listing(meta, TorrentSettingsServiceRead(max_files=1))


def test_gids_are_distinct_hex():
    task_id = "0195d1d2-7c4b-7000-8000-123456789abc"
    gids = {torrent_gid(task_id, "metadata"), torrent_gid(task_id, "download")}
    assert len(gids) == 2 and all(len(gid) == 16 and int(gid, 16) for gid in gids)
