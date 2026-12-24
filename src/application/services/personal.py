import asyncio
from uuid import UUID

from loguru import logger

from src.application.services.storage import StorageService
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.repositories import (
    StorageRepository,
    UserRepository,
)
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import (
    TelegramChannelsLimitError,
    TelegramDailyLimitError,
    TelegramFloodWaitError,
    TelegramPausedError,
    TelegramRestrictedError,
    TelegramUnauthorizedError,
    background,
)

JOB = "personal_storages"
INTERVAL = 3600
SIGNED_OUT_INTERVAL = 60
ACCOUNT_WIDE = (
    TelegramChannelsLimitError,
    TelegramDailyLimitError,
    TelegramFloodWaitError,
    TelegramPausedError,
    TelegramRestrictedError,
    TelegramUnauthorizedError,
)


class PersonalStorages:
    def __init__(self, runtime: AppRuntime) -> None:
        self._runtime = runtime

    async def fill(self) -> None:
        async with self._runtime.store.holding(JOB) as held:
            if held:
                with background():
                    await self._create_missing()
                    await self._fix_names()

    async def _create_missing(self) -> None:
        async with session_factory() as session:
            missing = await UserRepository(session).without_personal_storage()
        for user_id in missing:
            try:
                await self._create(user_id)
            except ACCOUNT_WIDE as error:
                logger.warning("Personal storages wait: {}", error.message)
                return
            except Exception:
                logger.exception("Personal storage of user {} not created", user_id)

    async def _create(self, user_id: UUID) -> None:
        async with session_factory() as session:
            user = await UserRepository(session).get_by_id(user_id)
            if user and not await StorageRepository(session).get_personal(user_id):
                await StorageService(session, self._runtime).create_personal(user)

    async def _fix_names(self) -> None:
        async with session_factory() as session:
            chats = await StorageRepository(session).personal_chats()
        infos = await StorageService(session, self._runtime).channel_infos(list(chats))
        for chat_id, info in infos.items():
            name = chats[chat_id].upper()
            if info.title == name:
                continue
            try:
                await self._runtime.telegram.edit_title(chat_id, name)
                await self._runtime.store.forget_channel(chat_id)
                logger.info("Personal storage {} renamed to {}", chat_id, name)
            except ACCOUNT_WIDE as error:
                logger.warning("Personal storages wait: {}", error.message)
                return
            except Exception:
                logger.exception("Personal storage {} not renamed", chat_id)

    async def run(self) -> None:
        while True:
            signed_in = self._runtime.telegram.authorized
            if signed_in:
                try:
                    await self.fill()
                except Exception:
                    logger.exception("Personal storages are not checked")
            await asyncio.sleep(INTERVAL if signed_in else SIGNED_OUT_INTERVAL)
