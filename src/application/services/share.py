import hashlib
import hmac
import secrets
import time
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    FileTooLargeError,
    FolderNotFoundError,
    LengthRequiredError,
    ShareForbiddenError,
    ShareLinkNotFoundError,
    ShareModeError,
    ShareNotAllowedError,
    ShareNotFoundError,
    SharePasswordInvalidError,
    SharePasswordRequiredError,
    ShareQuotaError,
    StorageMismatchError,
    StoredFileNotFoundError,
    TooManyItemsError,
    UploadInProgressError,
)
from src.application.schemas import (
    AccessEntryServiceRead,
    AccessInvitationServiceRead,
    AccessUserServiceRead,
    Actor,
    FolderEntryServiceRead,
    FolderListingServiceCreate,
    PublicArchiveServiceRead,
    PublicFileServiceRead,
    PublicFolderServiceRead,
    PublicListingServiceRead,
    PublicShareServiceRead,
    ShareCloseServiceRead,
    ShareCreatedServiceRead,
    ShareServiceCreate,
    ShareServiceRead,
    ShareServiceUpdate,
    ShareUploadServiceRead,
    UploadServiceCreate,
)
from src.application.services.access import manages, visible
from src.application.services.exposure import relation
from src.application.services.file import FileService, Piece
from src.application.services.folder import FolderService
from src.application.services.storage import StorageService, root_settings
from src.application.services.task import TaskService
from src.application.services.temp import drop_link_archives
from src.application.services.upload import UploadService
from src.application.services.user_auth import UserAuthService
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import FileDB, ShareLinkDB
from src.infrastructure.database.repositories import (
    FileRepository,
    FolderRepository,
    GrantRepository,
    InvitationRepository,
    ShareRepository,
    UserRepository,
)
from src.infrastructure.enums import ArchiveFormat
from src.infrastructure.security import hash_password, hash_secret, verify_password
from src.utilities.parsers import (
    InvalidPathError,
    check_segment,
    join_path,
    split_folder,
)

UNLOCK_TTL = 3600
NOT_FOUND = "share link not found"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def unlock_signature(link: ShareLinkDB, expires: int) -> str:
    return hash_secret(f"share-unlock:{link.id}:{expires}:{link.password_hash}")


def relative(raw: str | None) -> str:
    if not raw:
        return ""
    segments = unicodedata.normalize("NFC", raw).split("/")
    for segment in segments:
        check_segment(segment)
    return "/".join(segments)


def below(root: str, rest: str) -> str:
    return "/".join(part for part in (root, rest) if part)


@dataclass
class Share:
    link: ShareLinkDB
    folder: str
    actor: Actor

    @property
    def readable(self) -> bool:
        link = self.link
        return link.can_read

    @property
    def uploadable(self) -> bool:
        link = self.link
        return link.can_upload and (
            link.max_upload_bytes is None or link.uploaded_bytes < link.max_upload_bytes
        )

    def holds(self, file: FileDB) -> bool:
        if self.link.file_id:
            return file.id == self.link.file_id
        return file.storage_id == self.link.storage_id and (
            not self.folder
            or file.folder_path == self.folder
            or file.folder_path.startswith(self.folder + "/")
        )


class ShareService:
    def __init__(
        self,
        session: AsyncSession,
        storage_service: StorageService,
        file_service: FileService,
        folder_service: FolderService,
        upload_service: UploadService,
        auth_service: UserAuthService,
        task_service: TaskService,
        runtime: AppRuntime,
    ) -> None:
        self._session = session
        self._storages = storage_service
        self._file_service = file_service
        self._folder_service = folder_service
        self._uploads = upload_service
        self._auth = auth_service
        self._tasks = task_service
        self._runtime = runtime
        self._repo = ShareRepository(session)
        self._files = FileRepository(session)
        self._folders = FolderRepository(session)
        self._grants = GrantRepository(session)
        self._invitations = InvitationRepository(session)
        self._users = UserRepository(session)

    async def _target(
        self, actor: Actor, path: str | None, file_id: UUID | None
    ) -> tuple[UUID, str, UUID | None, UUID | None]:
        if file_id:
            found = await self._files.get_with_chat(file_id)
            if not found or not visible(actor, found[0]):
                raise StoredFileNotFoundError("file not found")
            file = found[0]
            self._storages.check_owner(actor, file.storage_id)
            return file.storage_id, file.folder_path, None, file.id
        storage_id, folder = split_folder(path)
        self._storages.check_owner(actor, storage_id)
        await self._storages.get_db(storage_id)
        if not folder:
            return storage_id, "", None, None
        found = await self._folders.get_by_path(storage_id, folder)
        if not found:
            raise FolderNotFoundError("folder not found")
        return storage_id, folder, found.id, None

    async def create(
        self, actor: Actor, data: ShareServiceCreate
    ) -> ShareCreatedServiceRead:
        if not (data.can_read or data.can_upload):
            raise ShareModeError("a link must allow viewing, uploading or both")
        storage_id, _, folder_id, file_id = await self._target(
            actor, data.path, data.file_id
        )
        self._require_sharing(actor)
        if file_id and data.can_upload:
            raise ShareModeError("a link to a file can only be a view link")
        token = secrets.token_urlsafe(32)
        link = await self._repo.create(
            storage_id=storage_id,
            folder_id=folder_id,
            file_id=file_id,
            created_by=actor.user_id,
            token_hash=token_hash(token),
            label=data.label,
            can_read=data.can_read,
            can_upload=data.can_upload,
            password_hash=(
                await hash_password(data.password) if data.password else None
            ),
            expires_at=data.expires_at,
            max_file_size=data.max_file_size,
            max_upload_bytes=data.max_upload_bytes,
        )
        await self._session.commit()
        logger.info(
            "Share link {} created on storage {} by {}",
            link.id,
            storage_id,
            actor.user_id,
        )
        read = ShareServiceRead.from_row(*await self._repo.get_row(link.id))
        return ShareCreatedServiceRead(
            **read.model_dump(), token=token, url=f"/s/{token}"
        )

    @staticmethod
    def _require_sharing(actor: Actor) -> None:
        if not actor.may_share:
            raise ShareNotAllowedError(
                "your account may not create public links, ask an admin"
            )

    async def storage_links(
        self,
        actor: Actor,
        storage_id: UUID,
        path: str | None,
        file_id: UUID | None,
    ) -> list[ShareServiceRead]:
        self._storages.check_owner(actor, storage_id)
        await self._storages.get_db(storage_id)
        if path is not None:
            target, folder = split_folder(path)
            if target != storage_id:
                raise StorageMismatchError("the path must be inside this storage")
            path = join_path(storage_id, folder)
        links = [
            ShareServiceRead.from_row(*row)
            for row in await self._repo.get_by_storage(storage_id)
        ]
        return [
            link
            for link in links
            if (path is None or (link.kind != "file" and link.path == path))
            and (file_id is None or link.file_id == file_id)
        ]

    async def access(
        self, actor: Actor, storage_id: UUID, path: str | None
    ) -> list[AccessEntryServiceRead]:
        self._storages.check_owner(actor, storage_id)
        await self._storages.get_db(storage_id)
        folder = ""
        if path is not None:
            target, folder = split_folder(path)
            if target != storage_id:
                raise StorageMismatchError("the path must be inside this storage")
        entries = []
        for grant, login in await self._grants.get_by_storage(storage_id, live=True):
            found = relation(grant.path, None, grant.recursive, folder)
            if found:
                entries.append(
                    AccessEntryServiceRead(
                        kind="user",
                        id=grant.id,
                        type="folder" if grant.path else "storage",
                        path=join_path(storage_id, grant.path),
                        relative=grant.path,
                        folder_id=None,
                        file_id=None,
                        relation=found,
                        recursive=grant.recursive,
                        can_read=grant.can_read,
                        can_upload=grant.can_upload,
                        can_delete=grant.can_delete,
                        user=AccessUserServiceRead(id=grant.user_id, login=login),
                        link=None,
                    )
                )
        for invitation in await self._invitations.get_by_storage(storage_id):
            found = relation(invitation.path, None, invitation.recursive, folder)
            if found:
                entries.append(
                    AccessEntryServiceRead(
                        kind="invitation",
                        id=invitation.id,
                        type="folder" if invitation.path else "storage",
                        path=join_path(storage_id, invitation.path),
                        relative=invitation.path,
                        folder_id=None,
                        file_id=None,
                        relation=found,
                        recursive=invitation.recursive,
                        can_read=invitation.can_read,
                        can_upload=invitation.can_upload,
                        can_delete=invitation.can_delete,
                        user=None,
                        link=None,
                        invitation=AccessInvitationServiceRead(
                            id=invitation.id,
                            login=invitation.login,
                            expires_at=invitation.expires_at,
                        ),
                    )
                )
        for row in await self._repo.get_by_storage(storage_id, only_active=True):
            link, link_folder, file_folder, file_name, _ = row
            found = relation(
                file_folder if link.file_id else link_folder or "",
                link.file_id,
                True,
                folder,
            )
            if found:
                read = ShareServiceRead.from_row(*row)
                entries.append(
                    AccessEntryServiceRead(
                        kind="link",
                        id=link.id,
                        type=read.kind,
                        path=read.path,
                        relative=(
                            below(file_folder, file_name)
                            if link.file_id
                            else link_folder or ""
                        ),
                        folder_id=link.folder_id,
                        file_id=link.file_id,
                        relation=found,
                        recursive=link.file_id is None,
                        can_read=link.can_read,
                        can_upload=link.can_upload,
                        can_delete=False,
                        user=None,
                        link=read,
                    )
                )
        return sorted(entries, key=lambda entry: (entry.relative, entry.kind))

    async def my_links(self, actor: Actor) -> list[ShareServiceRead]:
        return [
            ShareServiceRead.from_row(*row)
            for row in await self._repo.get_by_creator(actor.user_id)
            if manages(actor, row[0].storage_id)
        ]

    async def _managed(self, actor: Actor, link_id: UUID) -> ShareLinkDB:
        link = await self._repo.get_by_id(link_id)
        if not link or not (actor.is_admin or link.storage_id in actor.owned):
            raise ShareLinkNotFoundError("share link not found")
        return link

    async def update(
        self, actor: Actor, link_id: UUID, data: ShareServiceUpdate
    ) -> ShareServiceRead:
        link = await self._managed(actor, link_id)
        self._require_sharing(actor)
        values = data.model_dump(exclude_unset=True)
        if "password" in values:
            password = values.pop("password")
            link.password_hash = await hash_password(password) if password else None
        for name, value in values.items():
            setattr(link, name, value)
        await self._session.commit()
        logger.info("Share link {} changed by {}", link_id, actor.user_id)
        return ShareServiceRead.from_row(*await self._repo.get_row(link_id))

    async def delete(self, actor: Actor, link_id: UUID) -> None:
        link = await self._managed(actor, link_id)
        creator = link.created_by
        await self._repo.delete(link)
        await self._session.commit()
        logger.info("Share link {} deleted by {}", link_id, actor.user_id)
        await self._drop_archives([(link_id, creator)])

    async def _drop_archives(self, links: list[tuple[UUID, UUID]]) -> None:
        await drop_link_archives(self._runtime.store, links, self._runtime.spawn)

    async def close(
        self, actor: Actor, path: str | None, file_id: UUID | None
    ) -> ShareCloseServiceRead:
        storage_id, folder, _, file = await self._target(actor, path, file_id)
        deleted: list[tuple[UUID, UUID]] = []
        invitations = 0
        if file:
            links, grants = await self._repo.delete_for_file(file), 0
        else:
            deleted = await self._repo.delete_below(storage_id, folder)
            links = len(deleted)
            invitations = await self._invitations.delete_below(storage_id, folder)
            grants = await self._grants.delete_below(storage_id, folder)
        await self._session.commit()
        await self._drop_archives(deleted)
        logger.info(
            "Closed {} by {}: {} share links, {} grants and {} invitations deleted",
            join_path(storage_id, folder) if not file else file,
            actor.user_id,
            links,
            grants,
            invitations,
        )
        return ShareCloseServiceRead(links=links, grants=grants)

    async def _find(self, token: str) -> Share:
        found = await self._repo.get_valid(token_hash(token))
        if not found:
            raise ShareNotFoundError(NOT_FOUND)
        link, folder = found
        creator = await self._users.get_by_id(link.created_by)
        share = Share(link, folder or "", await self._auth.actor(creator))
        if not (share.readable or share.uploadable):
            raise ShareNotFoundError(NOT_FOUND)
        return share

    async def resolve(self, token: str, unlock: str | None) -> Share:
        share = await self._find(token)
        if share.link.password_hash and not self._unlocked(share.link, unlock):
            raise SharePasswordRequiredError("this link is protected by a password")
        return share

    @staticmethod
    def _unlocked(link: ShareLinkDB, unlock: str | None) -> bool:
        expires, _, signature = (unlock or "").partition(".")
        if not (expires.isascii() and expires.isdigit() and len(expires) <= 12):
            return False
        if int(expires) < time.time():
            return False
        return hmac.compare_digest(signature, unlock_signature(link, int(expires)))

    async def unlock(self, token: str, password: str) -> tuple[str, int]:
        share = await self._find(token)
        link = share.link
        if link.password_hash and not await verify_password(
            password, link.password_hash
        ):
            logger.warning("Wrong password for share link {}", link.id)
            raise SharePasswordInvalidError("wrong password")
        expires = int(time.time()) + UNLOCK_TTL
        return f"{expires}.{unlock_signature(link, expires)}", UNLOCK_TTL

    async def _max_file_size(self) -> int:
        limits = [
            settings.antivirus.MAX_FILE_SIZE,
            (await root_settings(self._session)).uploads.max_file_size,
        ]
        return min(limit for limit in limits if limit)

    async def info(self, share: Share) -> PublicShareServiceRead:
        link = share.link
        file = None
        if link.file_id:
            file = (await self._files.get_with_chat(link.file_id))[0]
            name = file.name
        elif share.folder:
            name = share.folder.rpartition("/")[2]
        else:
            storage = await self._storages.get_db(link.storage_id)
            info = (await self._storages.channel_infos([storage.tg_chat_id])).get(
                storage.tg_chat_id
            )
            name = info.title if info else ""
        limit = await self._max_file_size()
        return PublicShareServiceRead(
            kind="file" if link.file_id else "folder" if link.folder_id else "storage",
            name=name,
            can_read=share.readable,
            can_upload=share.uploadable,
            expires_at=link.expires_at,
            max_file_size=min(limit, link.max_file_size or limit),
            upload_bytes_left=(
                None
                if link.max_upload_bytes is None
                else max(link.max_upload_bytes - link.uploaded_bytes, 0)
            ),
            file=PublicFileServiceRead.from_db(file) if file else None,
        )

    @staticmethod
    def _require_read(share: Share) -> None:
        if not share.readable:
            raise ShareForbiddenError("this link does not allow viewing")

    async def listing(
        self, share: Share, raw_path: str | None, params: FolderListingServiceCreate
    ) -> PublicListingServiceRead:
        self._require_read(share)
        if share.link.file_id:
            raise ShareForbiddenError("this link shares a single file")
        rest = relative(raw_path)
        listing = await self._folder_service.get_listing(
            share.actor,
            join_path(share.link.storage_id, below(share.folder, rest)),
            params,
            marks=False,
        )
        return PublicListingServiceRead(
            path=rest,
            size=listing.size,
            total_files=listing.total_files,
            total_folders=listing.total_folders,
            direct_files=listing.direct_files,
            items=[
                (
                    PublicFolderServiceRead(
                        id=item.id,
                        name=item.name,
                        path=below(rest, item.name),
                        size=item.size,
                        files=item.files,
                        created_at=item.created_at,
                        updated_at=item.updated_at,
                    )
                    if isinstance(item, FolderEntryServiceRead)
                    else PublicFileServiceRead(
                        **item.model_dump(
                            include=set(PublicFileServiceRead.model_fields)
                            - {"type", "id"}
                        ),
                        id=item.uuid,
                    )
                )
                for item in listing.items
            ],
            next_cursor=listing.next_cursor,
        )

    async def _file(self, share: Share, file_id: UUID) -> None:
        self._require_read(share)
        found = await self._files.get_with_chat(file_id)
        if not found or not share.holds(found[0]):
            raise StoredFileNotFoundError("file not found")

    async def open_download(
        self, share: Share, file_id: UUID, if_none_match: str | None
    ) -> tuple[FileDB, int, list[Piece] | None]:
        await self._file(share, file_id)
        return await self._file_service.open_download(
            share.actor, file_id, if_none_match
        )

    async def thumbnail(
        self, share: Share, file_id: UUID, if_none_match: str | None
    ) -> tuple[str, bytes | None]:
        await self._file(share, file_id)
        return await self._file_service.get_thumbnail(
            share.actor, file_id, if_none_match
        )

    async def upload(
        self,
        share: Share,
        raw_path: str | None,
        name: str,
        size: int | None,
        body: AsyncIterator[bytes],
    ) -> ShareUploadServiceRead:
        link = share.link
        link_id, storage_id = link.id, link.storage_id
        if not link.can_upload:
            raise ShareForbiddenError("this link does not accept uploads")
        rest = relative(raw_path)
        if rest and not share.readable:
            raise ShareForbiddenError("this link accepts files only into its folder")
        if size is None:
            raise LengthRequiredError("Content-Length header is required")
        limit = await self._max_file_size()
        limit = min(limit, link.max_file_size or limit)
        if size > limit:
            raise FileTooLargeError(
                f"file is {size} bytes, this link accepts at most {limit}", limit=limit
            )
        if "/" in name:
            raise InvalidPathError("the file name cannot contain '/'")
        check_segment(name, new=True)
        folder = below(share.folder, rest)
        if rest and not await self._folders.exists(storage_id, folder):
            raise FolderNotFoundError("folder not found")
        if not await self._repo.reserve_upload(link_id, size):
            await self._session.rollback()
            raise ShareQuotaError("the upload does not fit the limit of this link")
        await self._session.commit()
        data = UploadServiceCreate(
            path=join_path(storage_id, folder, name),
            size=size,
            send_as="file",
            on_conflict="keep_both",
            priority="normal",
            allow_unscannable=False,
            skip_scan=False,
            callback_url="",
            force_scan=True,
        )
        try:
            await self._uploads.upload(share.actor, data, body)
        except BaseException as error:
            await self._session.rollback()
            await self._repo.refund_upload(link_id, size)
            await self._session.commit()
            if isinstance(error, UploadInProgressError):
                raise UploadInProgressError(
                    "another upload with this name is in progress, retry"
                ) from None
            raise
        logger.info("Share link {} accepted an upload of {} bytes", link_id, size)
        return ShareUploadServiceRead(size=size)

    async def archive(
        self,
        share: Share,
        file_ids: list[UUID],
        raw_folders: list[str],
        archive_format: ArchiveFormat | None,
    ) -> PublicArchiveServiceRead:
        self._require_read(share)
        link = share.link
        if link.file_id:
            raise ShareForbiddenError("this link shares a single file")
        limit = settings.upload.ARCHIVE_MAX_ITEMS
        if len(file_ids) + len(raw_folders) > limit:
            raise TooManyItemsError(
                f"an archive takes at most {limit} files and folders", limit=limit
            )
        rests = [relative(raw) for raw in raw_folders] or ([] if file_ids else [""])
        storage_id = link.storage_id
        found = await self._files.get_many_with_chat(list(set(file_ids)))
        if len(found) < len(set(file_ids)) or not all(
            share.holds(file) for file, _ in found.values()
        ):
            raise StoredFileNotFoundError("file not found")
        folders = [below(share.folder, rest) for rest in rests]
        for folder in folders:
            if not await self._folders.exists(storage_id, folder):
                raise FolderNotFoundError("folder not found")
        title = share.folder.rpartition("/")[2] or "shared"
        if len(folders) == 1 and not file_ids:
            title = folders[0].rpartition("/")[2] or title
        task = await self._folder_service.create_selection_archive(
            share.actor,
            list(set(file_ids)),
            [join_path(storage_id, folder) for folder in folders],
            archive_format,
            None,
            title,
            link.id,
        )
        logger.info("Share link {} queued archive {}", link.id, task.id)
        return PublicArchiveServiceRead.from_task(task)

    async def archive_status(
        self, share: Share, task_id: UUID
    ) -> PublicArchiveServiceRead:
        self._require_read(share)
        return PublicArchiveServiceRead.from_task(
            await self._tasks.get(task_id, share.actor, share.link.id)
        )

    async def open_archive(self, share: Share, task_id: UUID) -> dict:
        self._require_read(share)
        return await self._tasks.open_archive(task_id, share.actor, share.link.id)
