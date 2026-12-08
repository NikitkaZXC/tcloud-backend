from src.utilities.errors import TCloudError


class ShareNotFoundError(TCloudError):
    """Raised for unknown, expired, revoked, exhausted or orphaned share links."""

    code = "share_not_found"


class SharePasswordRequiredError(TCloudError):
    """Raised when a password-protected share link was not unlocked."""

    code = "share_password_required"


class SharePasswordInvalidError(TCloudError):
    """Raised when the password of a share link is wrong."""

    code = "share_password_invalid"


class ShareLinkNotFoundError(TCloudError):
    """Raised when a share link the owner manages does not exist."""

    code = "share_link_not_found"


class ShareModeError(TCloudError):
    """Raised when a share link mode does not fit its target."""

    code = "share_invalid_mode"


class ShareForbiddenError(TCloudError):
    """Raised when the share link mode does not allow the action."""

    code = "share_forbidden"


class ShareQuotaError(TCloudError):
    """Raised when an upload does not fit the byte limit of the share link."""

    code = "share_quota_exceeded"


class ShareNotAllowedError(TCloudError):
    """Raised when a user without can_share creates or edits a public link."""

    code = "share_not_allowed"
