from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import ForbiddenError, InvalidGuardConfigError
from src.application.schemas import Actor, GuardConfigServiceUpdate, GuardServiceRead
from src.infrastructure.background import AppRuntime
from src.infrastructure.enums import UserRole


class TelegramGuardService:
    def __init__(self, session: AsyncSession, runtime: AppRuntime) -> None:
        self._guard = runtime.guard

    async def _read(self) -> GuardServiceRead:
        return GuardServiceRead.model_validate(await self._guard.status())

    async def status(self, actor: Actor) -> GuardServiceRead:
        if not actor.is_admin:
            raise ForbiddenError("only admins see the Telegram guard")
        return await self._read()

    @staticmethod
    def _root(actor: Actor) -> None:
        if actor.role != UserRole.ROOT:
            raise ForbiddenError("only root manages the Telegram guard")

    async def resume(self, actor: Actor) -> GuardServiceRead:
        self._root(actor)
        await self._guard.resume()
        return await self._read()

    async def update_config(
        self, actor: Actor, data: GuardConfigServiceUpdate
    ) -> GuardServiceRead:
        self._root(actor)
        try:
            await self._guard.update_config(data.model_dump(exclude_none=True))
        except ValidationError as error:
            raise InvalidGuardConfigError(
                "; ".join(
                    f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                    for item in error.errors()
                )
            ) from error
        return await self._read()
