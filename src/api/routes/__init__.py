from .auth import router as auth_router
from .file import router as file_router
from .file import stream_router as file_stream_router
from .folder import router as folder_router
from .guard import router as guard_router
from .invitation import router as invitation_router
from .settings import router as settings_router
from .share import public_router as public_share_router
from .share import router as share_router
from .storage import router as storage_router
from .system import router as system_router
from .telegram import router as telegram_router
from .trash import router as trash_router
from .upload import router as upload_router
from .upload import stream_router as upload_stream_router
from .user import router as user_router
from .webdav import dav_router
from .webdav import router as webdav_router

__all__ = [
    "auth_router",
    "file_router",
    "file_stream_router",
    "folder_router",
    "guard_router",
    "invitation_router",
    "public_share_router",
    "settings_router",
    "share_router",
    "storage_router",
    "system_router",
    "telegram_router",
    "trash_router",
    "upload_router",
    "upload_stream_router",
    "user_router",
    "dav_router",
    "webdav_router",
]
