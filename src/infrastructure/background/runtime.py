import asyncio
from collections.abc import Coroutine

from src.config import settings
from src.infrastructure.background.disk import DiskBudget, MiB
from src.infrastructure.cache import (
    MediaCache,
    RateLimitStore,
    TaskStore,
    TokenBlacklist,
)
from src.infrastructure.integrations.telegram import TelegramGuard


class AppRuntime:
    def __init__(
        self,
        telegram,
        download,
        scanner,
        store: TaskStore,
        blacklist: TokenBlacklist,
        rate_limits: RateLimitStore,
        make_telegram,
        make_login,
    ) -> None:
        self.telegram = telegram
        self.download = download
        self.make_telegram = make_telegram
        self.make_login = make_login
        self.logins: dict = {}
        self.auth_lock = asyncio.Lock()
        self.scanner = scanner
        self.store = store
        self.blacklist = blacklist
        self.rate_limits = rate_limits
        self.disk = DiskBudget(
            settings.upload.TMP_DIR, settings.upload.MIN_FREE_DISK_MB * MiB, store
        )
        self.media = MediaCache()
        self.guard = TelegramGuard()
        self._tasks: set[asyncio.Task] = set()
        self.handoff_lock = asyncio.Lock()

    def spawn(self, coroutine: Coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self.guard.close()
