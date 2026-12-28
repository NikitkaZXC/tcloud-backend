from datetime import UTC, datetime, timedelta
from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    ForbiddenError,
    GrantNotFoundError,
    InvitationNotFoundError,
    StorageMismatchError,
)
from src.application.schemas import (
    Actor,
    GrantRightsServiceUpdate,
    GrantServiceCreate,
    GrantServiceRead,
    InvitationServiceRead,
    StorageGrantServiceRead,
)
from src.application.services.drive import issue_password
from src.application.services.storage import StorageService
from src.application.services.user import UserService
from src.config import settings
from src.infrastructure.database.models import GrantInvitationDB
from src.infrastructure.database.repositories import (
    GrantRepository,
    InvitationRepository,
    UserRepository,
)
from src.infrastructure.enums import UserRole
from src.utilities.parsers import join_path, split_folder


class GrantService:
    def __init__(
        self,
        session: AsyncSession,
        user_service: UserService,
        storage_service: StorageService,
    ) -> None:
        self._session = session
        self._users = user_service
        self._storages = storage_service
        self._repo = GrantRepository(session)
        self._user_repo = UserRepository(session)
        self._invitations = InvitationRepository(session)

    async def get_all(self, actor: Actor, user_id: UUID) -> list[GrantServiceRead]:
        await self._users.get_manageable(actor, user_id)
        return [
            GrantServiceRead.from_db(grant)
            for grant in await self._repo.get_by_user(user_id)
        ]

    async def put(
        self, actor: Actor, user_id: UUID, data: GrantServiceCreate
    ) -> GrantServiceRead:
        await self._users.get_manageable(actor, user_id)
        storage_id, folder = split_folder(data.path)
        await self._storages.get_db(storage_id)
        return await self._put(actor, user_id, storage_id, folder, data)

    async def _put(
        self,
        actor: Actor,
        user_id: UUID,
        storage_id: UUID,
        folder: str,
        data: GrantServiceCreate,
    ) -> GrantServiceRead:
        values = data.model_dump(exclude={"path"})
        grant = await self._repo.get_by_path(user_id, storage_id, folder)
        if grant:
            for name, value in values.items():
                setattr(grant, name, value)
        else:
            grant = await self._repo.create(
                user_id=user_id, storage_id=storage_id, path=folder, **values
            )
        await issue_password(self._session, user_id, storage_id)
        await self._session.commit()
        logger.info(
            "Grant {} on {} set for user {} by {}",
            grant.id,
            data.path,
            user_id,
            actor.user_id,
        )
        return GrantServiceRead.from_db(await self._repo.get_by_id(grant.id))

    async def delete(self, actor: Actor, user_id: UUID, grant_id: UUID) -> None:
        await self._users.get_manageable(actor, user_id)
        grant = await self._repo.get_by_id(grant_id)
        if not grant or grant.user_id != user_id:
            raise GrantNotFoundError("grant not found")
        await self._repo.delete(grant)
        await self._session.commit()
        logger.info("Grant {} deleted by {}", grant_id, actor.user_id)

    async def _owned_storage(self, actor: Actor, storage_id: UUID) -> None:
        self._storages.check_owner(actor, storage_id)
        await self._storages.get_db(storage_id)

    async def storage_grants(
        self, actor: Actor, storage_id: UUID
    ) -> list[StorageGrantServiceRead]:
        await self._owned_storage(actor, storage_id)
        return [
            StorageGrantServiceRead.from_row(grant, login)
            for grant, login in await self._repo.get_by_storage(storage_id)
        ]

    async def invite(
        self, actor: Actor, storage_id: UUID, login: str, data: GrantServiceCreate
    ) -> InvitationServiceRead:
        await self._owned_storage(actor, storage_id)
        target_storage, folder = split_folder(data.path)
        if target_storage != storage_id:
            raise StorageMismatchError("the grant path must be inside this storage")
        login = login.lower()
        if login == actor.login.lower():
            raise ForbiddenError("you cannot grant access to yourself")
        user = await self._user_repo.get_by_login(login)
        invitee = (
            user.id
            if user
            and user.role == UserRole.USER
            and not (user.blocked or user.pending)
            else None
        )
        invitation = await self._invitations.upsert(
            storage_id=storage_id,
            path=folder,
            login=login,
            user_id=invitee,
            invited_by=actor.user_id,
            expires_at=datetime.now(UTC) + timedelta(days=settings.app.INVITATION_DAYS),
            **data.model_dump(exclude={"path"}),
        )
        await self._session.commit()
        logger.info(
            "Invitation {} on {} by {}", invitation.id, data.path, actor.user_id
        )
        return InvitationServiceRead.from_db(invitation)

    async def storage_invitations(
        self, actor: Actor, storage_id: UUID
    ) -> list[InvitationServiceRead]:
        await self._owned_storage(actor, storage_id)
        return [
            InvitationServiceRead.from_db(invitation)
            for invitation in await self._invitations.get_by_storage(storage_id)
        ]

    async def revoke_invitation(
        self, actor: Actor, storage_id: UUID, invitation_id: UUID
    ) -> None:
        await self._owned_storage(actor, storage_id)
        invitation = await self._invitations.get_for_update(invitation_id)
        if not invitation or invitation.storage_id != storage_id:
            raise InvitationNotFoundError("invitation not found")
        await self._invitations.delete(invitation)
        await self._session.commit()
        logger.info("Invitation {} revoked by {}", invitation_id, actor.user_id)

    async def my_invitations(self, actor: Actor) -> list[InvitationServiceRead]:
        return [
            InvitationServiceRead.from_db(invitation, login)
            for invitation, login in await self._invitations.get_for_user(actor.user_id)
        ]

    async def _mine(self, actor: Actor, invitation_id: UUID) -> GrantInvitationDB:
        invitation = await self._invitations.get_for_update(invitation_id)
        if not invitation or invitation.user_id != actor.user_id:
            raise InvitationNotFoundError("invitation not found")
        return invitation

    async def accept(self, actor: Actor, invitation_id: UUID) -> GrantServiceRead:
        invitation = await self._mine(actor, invitation_id)
        inviter = await self._user_repo.get_by_id(invitation.invited_by)
        storage = await self._storages.get_db(invitation.storage_id)
        if not (
            inviter
            and not (inviter.blocked or inviter.pending)
            and (
                inviter.role in (UserRole.ROOT, UserRole.ADMIN)
                or storage.owner_id == inviter.id
            )
        ):
            await self._invitations.delete(invitation)
            await self._session.commit()
            raise InvitationNotFoundError("the invitation is no longer valid")
        data = GrantServiceCreate(
            path=join_path(invitation.storage_id, invitation.path),
            recursive=invitation.recursive,
            can_read=invitation.can_read,
            can_upload=invitation.can_upload,
            can_delete=invitation.can_delete,
        )
        await self._invitations.delete(invitation)
        return await self._put(
            actor, actor.user_id, invitation.storage_id, invitation.path, data
        )

    async def decline(self, actor: Actor, invitation_id: UUID) -> None:
        invitation = await self._mine(actor, invitation_id)
        await self._invitations.delete(invitation)
        await self._session.commit()
        logger.info("Invitation {} declined", invitation_id)

    async def update_storage_grant(
        self,
        actor: Actor,
        storage_id: UUID,
        grant_id: UUID,
        data: GrantRightsServiceUpdate,
    ) -> StorageGrantServiceRead:
        await self._owned_storage(actor, storage_id)
        grant = await self._repo.get_by_id(grant_id)
        if not grant or grant.storage_id != storage_id:
            raise GrantNotFoundError("grant not found")
        for name, value in data.model_dump(exclude_none=True).items():
            setattr(grant, name, value)
        await self._session.commit()
        logger.info("Grant {} changed by {}", grant_id, actor.user_id)
        grant = await self._repo.get_by_id(grant_id)
        user = await self._user_repo.get_by_id(grant.user_id)
        return StorageGrantServiceRead.from_row(grant, user.login)

    async def delete_storage_grant(
        self, actor: Actor, storage_id: UUID, grant_id: UUID
    ) -> None:
        await self._owned_storage(actor, storage_id)
        grant = await self._repo.get_by_id(grant_id)
        if not grant or grant.storage_id != storage_id:
            raise GrantNotFoundError("grant not found")
        await self._repo.delete(grant)
        await self._session.commit()
        logger.info("Grant {} deleted by {}", grant_id, actor.user_id)
