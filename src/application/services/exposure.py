from collections import defaultdict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.application.schemas import AccessServiceRead
from src.infrastructure.database.repositories import GrantRepository, ShareRepository

Target = tuple[str, UUID | None, bool]
Points = dict[str, list[Target]]


def is_below(path: str, folder: str) -> bool:
    return path != folder and (folder == "" or path.startswith(folder + "/"))


def relation(
    path: str, file_id: UUID | None, recursive: bool, folder: str
) -> str | None:
    if file_id:
        return "inside" if path == folder or is_below(path, folder) else None
    if path == folder:
        return "self"
    if is_below(path, folder):
        return "inside"
    if recursive and is_below(folder, path):
        return "above"
    return None


async def exposure(
    session: AsyncSession, storage_ids: list[UUID]
) -> dict[UUID, Points]:
    points: dict[UUID, Points] = defaultdict(lambda: {"people": [], "links": []})
    for storage_id, path, recursive in await GrantRepository(session).get_targets(
        storage_ids
    ):
        points[storage_id]["people"].append((path, None, recursive))
    for storage_id, folder, file_id, file_folder in await ShareRepository(
        session
    ).get_active_targets(storage_ids):
        points[storage_id]["links"].append(
            (file_folder if file_id else folder or "", file_id, True)
        )
    return points


def strongest(found: set[str | None]) -> str | None:
    return "self" if "self" in found else "inside" if "inside" in found else None


def folder_mark(points: Points, folder: str) -> AccessServiceRead:
    return AccessServiceRead(
        **{
            kind: strongest({relation(*target, folder) for target in targets})
            for kind, targets in points.items()
        }
    )


def file_mark(points: Points, file_id: UUID) -> AccessServiceRead:
    return AccessServiceRead(
        people=None,
        links=(
            "self" if any(target[1] == file_id for target in points["links"]) else None
        ),
    )
