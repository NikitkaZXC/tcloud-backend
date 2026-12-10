from src.utilities.errors import TCloudError


class WebdavAuthError(TCloudError):
    """Raised when Basic credentials of a drive are missing, wrong or no longer valid."""

    code = "dav_unauthorized"


class WebdavBadRequestError(TCloudError):
    """Raised when a WebDAV request body or header cannot be used."""

    code = "dav_bad_request"


class WebdavConflictError(TCloudError):
    """Raised when the parent is missing or the target is busy."""

    code = "dav_conflict"


class WebdavExistsError(TCloudError):
    """Raised when MKCOL targets an existing resource or PUT targets a folder."""

    code = "dav_not_allowed"


class WebdavPreconditionError(TCloudError):
    """Raised when MOVE must not overwrite an existing destination."""

    code = "dav_precondition_failed"


class WebdavLockedError(TCloudError):
    """Raised when a resource is locked with a token the request does not submit."""

    code = "dav_locked"


class WebdavBusyError(TCloudError):
    """Raised when the user already runs the maximum number of WebDAV uploads."""

    code = "dav_busy"


class WebdavPendingError(TCloudError):
    """Raised when a file is still in the upload pipeline and cannot be read yet."""

    code = "dav_pending"


class WebdavOtherDriveError(TCloudError):
    """Raised when a MOVE destination is outside the drive of the request."""

    code = "dav_other_drive"


class WebdavDisabledError(TCloudError):
    """Raised when root has switched WebDAV drives off for the whole system."""

    code = "webdav_disabled"
