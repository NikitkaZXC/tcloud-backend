from fastapi import Depends

from src.application.factory.runtime import get_runtime
from src.application.services import TelegramGuardService
from src.infrastructure.background import AppRuntime


def get_service_guard(
    runtime: AppRuntime = Depends(get_runtime),
) -> TelegramGuardService:
    return TelegramGuardService(runtime=runtime)
