from src.utilities.errors import TCloudError


class InvalidTorrentError(TCloudError):
    """Raised when a .torrent file or a magnet link cannot be parsed or is not supported."""

    code = "torrent_invalid"


class TorrentUnavailableError(TCloudError):
    """Raised when the torrent daemon does not answer over RPC."""

    code = "torrent_unavailable"


class TorrentFailedError(TCloudError):
    """Raised when the torrent daemon reports a failed or removed download."""

    code = "torrent_failed"
