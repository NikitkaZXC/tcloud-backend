from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import GrantInvitationDB, UserDB
from src.infrastructure.database.repositories.like import folder_and_below


def active():
    return GrantInvitationDB.expires_at > func.now()


class InvitationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(self, **values) -> GrantInvitationDB:
        keys = ("storage_id", "path", "login")
        statement = insert(GrantInvitationDB).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=list(keys),
            set_={
                **{name: value for name, value in values.items() if name not in keys},
                "updated_at": func.now(),
            },
        ).returning(GrantInvitationDB.id)
        invitation_id = await self._session.scalar(statement)
        return await self._session.get(
            GrantInvitationDB, invitation_id, populate_existing=True
        )

    async def get_for_update(self, invitation_id: UUID) -> GrantInvitationDB | None:
        return await self._session.scalar(
            select(GrantInvitationDB)
            .where(GrantInvitationDB.id == invitation_id, active())
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def get_by_storage(self, storage_id: UUID) -> list[GrantInvitationDB]:
        result = await self._session.scalars(
            select(GrantInvitationDB)
            .where(GrantInvitationDB.storage_id == storage_id, active())
            .order_by(GrantInvitationDB.path, GrantInvitationDB.login)
        )
        return list(result.all())

    async def get_for_user(self, user_id: UUID) -> list[tuple[GrantInvitationDB, str]]:
        result = await self._session.execute(
            select(GrantInvitationDB, UserDB.login)
            .join(UserDB, UserDB.id == GrantInvitationDB.invited_by)
            .where(GrantInvitationDB.user_id == user_id, active())
            .order_by(GrantInvitationDB.created_at)
        )
        return [(invitation, login) for invitation, login in result.all()]

    async def delete(self, invitation: GrantInvitationDB) -> None:
        await self._session.delete(invitation)
        await self._session.flush()

    async def delete_below(self, storage_id: UUID, folder: str) -> int:
        statement = delete(GrantInvitationDB).where(
            GrantInvitationDB.storage_id == storage_id,
            folder_and_below(GrantInvitationDB.path, folder),
        )
        return (await self._session.execute(statement)).rowcount
