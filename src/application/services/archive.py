import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from uuid import UUID

from loguru import logger

from src.application.exception import FileChangedError
from src.application.schemas import task_warning
from src.application.services.file import file_body, open_pieces, telegram_reader
from src.application.services.temp import temp_path, write_body
from src.infrastructure.archive import ArchiveWriter
from src.infrastructure.database.models import FileDB, FilePartDB
from src.infrastructure.enums import ArchiveFormat
from src.infrastructure.integrations import (
    TelegramBusyError,
    TelegramClient,
    TelegramFloodWaitError,
    TelegramMessageGoneError,
)
from src.infrastructure.security import DecryptionError
from src.utilities.errors import TCloudError


def entry_name(base: str, file: FileDB) -> str:
    inner = (
        file.folder_path.removeprefix(base).lstrip("/") if base else file.folder_path
    )
    return f"{inner}/{file.name}" if inner else file.name


async def read_file(
    telegram: TelegramClient,
    chat_id: int,
    file: FileDB,
    parts: list[FilePartDB],
    wait: Callable[[TCloudError], Awaitable[None]],
) -> AsyncIterator[bytes]:
    done = 0
    while True:
        try:
            pieces = await open_pieces(
                lambda message_id: telegram.message_media(chat_id, message_id),
                file,
                parts,
            )
            async for chunk in file_body(
                telegram_reader(telegram), pieces, file, done, file.size - 1
            ):
                done += len(chunk)
                yield chunk
            return
        except (TelegramFloodWaitError, TelegramBusyError) as error:
            await wait(error)


async def build_archive(
    telegram: TelegramClient,
    chat_id: int,
    files: list[FileDB],
    parts: dict[UUID, list[FilePartDB]],
    base: str,
    archive_format: ArchiveFormat,
    target: Path,
    progress: Callable[[int], None],
    checkpoint: Callable[[], Awaitable[None]],
    wait: Callable[[TCloudError], Awaitable[None]],
) -> list[dict]:
    warnings: list[dict] = []
    done = 0
    with target.open("wb") as output:
        target.chmod(0o600)
        writer = ArchiveWriter(archive_format, output)
        try:
            for file in files:
                await checkpoint()
                name = entry_name(base, file)
                part = temp_path(file.name)
                try:
                    offset = done
                    try:
                        await write_body(
                            read_file(
                                telegram, chat_id, file, parts.get(file.id, []), wait
                            ),
                            part,
                            file.size,
                            lambda written: progress(offset + written),
                        )
                    except TelegramMessageGoneError:
                        logger.warning(
                            "File {} is gone from Telegram, not archived", file.id
                        )
                        warnings.append(
                            task_warning(
                                "archive_file_gone",
                                f"{name}: gone from Telegram, not archived",
                                name=name,
                            )
                        )
                        continue
                    except FileChangedError:
                        logger.warning(
                            "File {} changed in Telegram, not archived", file.id
                        )
                        warnings.append(
                            task_warning(
                                "archive_file_changed",
                                f"{name}: changed in Telegram, not archived",
                                name=name,
                            )
                        )
                        continue
                    except DecryptionError as error:
                        logger.warning(
                            "File {} not archived: {}", file.id, error.message
                        )
                        warnings.append(
                            task_warning(
                                "archive_file_undecryptable",
                                f"{name}: {error.message}, not archived",
                                name=name,
                            )
                        )
                        continue
                    await asyncio.to_thread(
                        writer.add, part, name, file.updated_at.timestamp()
                    )
                finally:
                    part.unlink(missing_ok=True)
                done += file.size
                progress(done)
            await asyncio.to_thread(writer.close)
        except BaseException:
            writer.abort()
            raise
    return warnings
