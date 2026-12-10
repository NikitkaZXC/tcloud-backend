from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.factory.runtime import get_runtime
from src.application.factory.storage import (
    get_service_file,
    get_service_folder,
    get_service_storage,
)
from src.application.factory.upload import get_service_upload
from src.application.services import (
    FileService,
    FolderService,
    StorageService,
    UploadService,
    WebdavService,
)
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.session import get_session


def get_service_webdav(
    session: AsyncSession = Depends(get_session),
    runtime: AppRuntime = Depends(get_runtime),
    storage_service: StorageService = Depends(get_service_storage),
    file_service: FileService = Depends(get_service_file),
    folder_service: FolderService = Depends(get_service_folder),
    upload_service: UploadService = Depends(get_service_upload),
) -> WebdavService:
    return WebdavService(
        session=session,
        runtime=runtime,
        storage_service=storage_service,
        file_service=file_service,
        folder_service=folder_service,
        upload_service=upload_service,
    )
