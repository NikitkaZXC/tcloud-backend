from src.utilities.errors import TCloudError


class TorrentNotReadyError(TCloudError):
    """Raised when files are chosen for a torrent that does not wait for a choice."""

    code = "torrent_not_ready"


class TorrentSelectionError(TCloudError):
    """Raised when the chosen file indices are not in the torrent or cannot be stored."""

    code = "invalid_selection"


class TooManyTorrentsError(TCloudError):
    """Raised when the user or the server already runs the maximum number of torrents."""

    code = "too_many_torrents"


class TorrentStalledError(TCloudError):
    """Raised inside a worker when a torrent made no progress for the stall timeout."""

    code = "torrent_stalled"


class TorrentMetadataTimeoutError(TCloudError):
    """Raised inside a worker when a magnet link gave no metadata in time."""

    code = "torrent_metadata_timeout"
