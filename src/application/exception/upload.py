from src.utilities.errors import TCloudError


class FileTooLargeError(TCloudError):
    """Raised when a file is larger than the account limit or the declared size."""

    code = "too_large"


class SizeMismatchError(TCloudError):
    """Raised when the uploaded body is smaller than the declared size."""

    code = "size_mismatch"


class TaskNotFoundError(TCloudError):
    """Raised when an upload task does not exist."""

    code = "task_not_found"


class LengthRequiredError(TCloudError):
    """Raised when a file upload has no Content-Length header."""

    code = "length_required"


class UploadInProgressError(TCloudError):
    """Raised when another upload to the same path is still running."""

    code = "upload_in_progress"


class TooManyTasksError(TCloudError):
    """Raised when too many uploads are already in progress."""

    code = "too_many_tasks"


class TaskCancelledError(TCloudError):
    """Raised inside a worker when the task was cancelled."""

    code = "cancelled"


class TaskFinishedError(TCloudError):
    """Raised when a finished task is cancelled."""

    code = "task_finished"


class TaskNotQueuedError(TCloudError):
    """Raised when the priority of a task that is not waiting in a queue is changed."""

    code = "task_not_queued"


class TaskNotRetryableError(TCloudError):
    """Raised when a task cannot be retried."""

    code = "task_not_retryable"


class ArchiveNotReadyError(TCloudError):
    """Raised when the archive of a task is downloaded before the task is done."""

    code = "archive_not_ready"


class ArchiveExpiredError(TCloudError):
    """Raised when a finished archive was already removed from the server."""

    code = "archive_expired"


class EncryptRequiresFileError(TCloudError):
    """Raised when encryption is requested for a file sent as Telegram media."""

    code = "encrypt_requires_file"


class UploadSessionNotFoundError(TCloudError):
    """Raised when an upload session does not exist, expired or belongs to another user."""

    code = "upload_session_not_found"


class UploadSessionBusyError(TCloudError):
    """Raised when another chunk of the same upload session is still being received."""

    code = "upload_session_busy"


class OffsetMismatchError(TCloudError):
    """Raised when a chunk does not start at the received offset of its session."""

    code = "offset_mismatch"


class ChunkTooLargeError(TCloudError):
    """Raised when a chunk is larger than the chunk size or the rest of the file."""

    code = "chunk_too_large"


class SendQuotaExceededError(TCloudError):
    """Raised when a user queued too many Telegram sends per minute or per day."""

    code = "send_quota_exceeded"


class DailyUploadLimitError(TCloudError):
    """Raised when a user would upload more bytes in 24 hours than allowed."""

    code = "daily_upload_limit"


class TempQuotaExceededError(TCloudError):
    """Raised when a user's temporary files would take more than the per-user quota."""

    code = "temp_quota_exceeded"


class TooManyUploadSessionsError(TCloudError):
    """Raised when a user already has the maximum number of open upload sessions."""

    code = "too_many_upload_sessions"


class ScanBypassForbiddenError(TCloudError):
    """Raised when a non-admin asks to skip or relax the antivirus scan."""

    code = "scan_bypass_forbidden"


class InvalidGuardConfigError(TCloudError):
    """Raised when a Telegram guard setting is out of its allowed range."""

    code = "invalid_guard_config"
