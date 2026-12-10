from uuid import UUID

from src.application.exception import ForbiddenError
from src.application.schemas import Actor, GrantServiceRead
from src.infrastructure.database.models import FileDB
from src.infrastructure.enums import Permission, UserRole
from src.utilities.parsers import split_file


def covers(
    grant: GrantServiceRead, storage_id: UUID, folder: str, subtree: bool
) -> bool:
    if grant.storage_id != storage_id:
        return False
    if folder == grant.folder:
        return grant.recursive or not subtree
    return grant.recursive and (
        grant.folder == "" or folder.startswith(grant.folder + "/")
    )


def allowed(
    actor: Actor,
    storage_id: UUID,
    folder: str,
    permission: Permission,
    subtree: bool = False,
) -> bool:
    if actor.is_admin or storage_id in actor.owned:
        return True
    return any(
        covers(grant, storage_id, folder, subtree)
        and getattr(grant, f"can_{permission}")
        for grant in actor.grants
    )


def visible(
    actor: Actor, file: FileDB, permission: Permission = Permission.READ
) -> bool:
    return any(
        allowed(actor, file.storage_id, file.folder_path, wanted)
        for wanted in {Permission.READ, permission}
    )


def read_scopes(
    actor: Actor,
    storage_id: UUID | None = None,
    permission: Permission = Permission.READ,
) -> list[tuple[UUID, str, bool]] | None:
    if actor.is_admin:
        return None
    return [
        (owned, "", True) for owned in actor.owned if storage_id in (None, owned)
    ] + [
        (grant.storage_id, grant.folder, grant.recursive)
        for grant in actor.grants
        if getattr(grant, f"can_{permission}")
        and storage_id in (None, grant.storage_id)
    ]


def leads_to_grant(actor: Actor, storage_id: UUID, folder: str) -> bool:
    return any(
        grant.storage_id == storage_id
        and grant.can_read
        and (folder == "" or grant.folder.startswith(folder + "/"))
        and grant.folder != folder
        for grant in actor.grants
    )


def require(
    actor: Actor,
    storage_id: UUID,
    folder: str,
    permission: Permission,
    subtree: bool = False,
) -> None:
    if not allowed(actor, storage_id, folder, permission, subtree):
        raise ForbiddenError(f"no {permission} access to this folder")


def require_upload(actor: Actor, path: str, on_conflict: str) -> None:
    storage_id, folder, _ = split_file(path)
    require(actor, storage_id, folder, Permission.UPLOAD)
    if on_conflict == "replace":
        require(actor, storage_id, folder, Permission.DELETE)


def can_see_storage(actor: Actor, storage_id: UUID) -> bool:
    return (
        actor.is_admin
        or storage_id in actor.owned
        or any(grant.storage_id == storage_id for grant in actor.grants)
    )


def manages(actor: Actor, storage_id: UUID) -> bool:
    return actor.is_admin or storage_id in actor.owned


def require_owner(actor: Actor, storage_id: UUID) -> None:
    if not manages(actor, storage_id):
        raise ForbiddenError(
            "only the owner of the storage, admin and root can do this"
        )


def require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise ForbiddenError("only admin and root can do this")


def require_root(actor: Actor) -> None:
    if actor.role != UserRole.ROOT:
        raise ForbiddenError("only root can do this")
