import asyncio
import threading
from collections.abc import Callable, Coroutine

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.config import settings
from src.infrastructure.background.disk import DiskBudget, MiB
from src.infrastructure.cache import RateLimitStore, TaskStore, create_redis
from src.infrastructure.integrations.telegram import (
    TelegramGuard,
    TelegramUnauthorizedError,
)

PROBE_TIMEOUT = 10


class WorkerRuntime:
    def __init__(
        self,
        telegram: Callable[[], object],
        scanner: Callable[[], object],
        torrent: Callable[[], object] = lambda: None,
    ) -> None:
        self._make_telegram = telegram
        self._make_scanner = scanner
        self._make_torrent = torrent
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._telegram = None
        self._telegram_lock: asyncio.Lock | None = None
        self._tasks: set[asyncio.Task] = set()
        self._redis = None
        self.engine = None
        self.session_factory: async_sessionmaker | None = None
        self.store: TaskStore | None = None
        self.scanner = None
        self.torrent = None
        self.disk = DiskBudget(
            settings.upload.TMP_DIR, settings.upload.MIN_FREE_DISK_MB * MiB
        )
        self.guard: TelegramGuard | None = None
        self.rate_limits: RateLimitStore | None = None
        self.handoff_lock: asyncio.Lock | None = None

    def run(self, coroutine: Coroutine):
        return asyncio.run_coroutine_threadsafe(
            self._with_resources(coroutine), self._start()
        ).result()

    def _start(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(
                    target=self._loop.run_forever, name="tcloud-worker", daemon=True
                ).start()
            return self._loop

    async def _with_resources(self, coroutine: Coroutine):
        if self.store is None:
            self.engine = create_async_engine(
                settings.db.ASYNC_URL.get_secret_value(), poolclass=NullPool
            )
            self.session_factory = async_sessionmaker(
                self.engine, expire_on_commit=False
            )
            self._redis = create_redis()
            self.store = TaskStore(self._redis)
            self.guard = TelegramGuard(self._redis)
            self.rate_limits = RateLimitStore(self._redis)
            self.disk.store = self.store
            self.scanner = self._make_scanner()
            self.torrent = self._make_torrent()
            self.handoff_lock = asyncio.Lock()
        return await coroutine

    async def telegram(self):
        if self._telegram is None:
            self._telegram_lock = self._telegram_lock or asyncio.Lock()
            async with self._telegram_lock:
                if self._telegram is None:
                    client = self._make_telegram()
                    if not await client.start():
                        await client.forget()
                        raise TelegramUnauthorizedError(
                            "upload Telegram session is not authorized: "
                            "log in with /api/telegram/upload"
                        )
                    self._telegram = client
        return self._telegram

    def telegram_state(self) -> bool | None:
        loop, client = self._loop, self._telegram
        if loop is None or client is None:
            return None
        try:
            return asyncio.run_coroutine_threadsafe(client.ping(), loop).result(
                PROBE_TIMEOUT
            )
        except Exception:
            return False

    async def forget_telegram(self) -> None:
        client, self._telegram = self._telegram, None
        if client:
            await client.stop()

    def spawn(self, coroutine: Coroutine) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        while pending := [task for task in self._tasks if not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _close(self) -> None:
        await self.drain()
        if self._telegram:
            await self._telegram.stop()
        if self.torrent:
            await self.torrent.close()
        if self._redis:
            await self._redis.aclose()
        if self.engine:
            await self.engine.dispose()

    def shutdown(self) -> None:
        with self._guard:
            loop, self._loop = self._loop, None
        if loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._close(), loop).result()
        loop.call_soon_threadsafe(loop.stop)
        self._telegram = self._telegram_lock = self._redis = None
        self.engine = self.session_factory = self.store = self.scanner = None
        self.guard = self.rate_limits = self.torrent = None
