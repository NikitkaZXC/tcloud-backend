from fastapi import APIRouter, Depends, status

from src.api.dependencies import get_actor
from src.api.schemas import TelegramGuardConfigUpdate, TelegramGuardResponse
from src.application.factory import get_service_guard
from src.application.schemas import Actor
from src.application.services import TelegramGuardService

router = APIRouter(prefix="/telegram/guard", tags=["Telegram guard"])


@router.get(
    path="",
    name="telegram_guard:status",
    summary="Account-wide Telegram limits, pauses, recent flood waits and the breaker",
    status_code=status.HTTP_200_OK,
)
async def guard_status(
    actor: Actor = Depends(get_actor),
    guard_service: TelegramGuardService = Depends(get_service_guard),
) -> TelegramGuardResponse:
    return await guard_service.status(actor)


@router.post(
    path="/resume",
    name="telegram_guard:resume",
    summary="Close the circuit breaker and end slow cool-downs (Telegram pauses stay)",
    status_code=status.HTTP_200_OK,
)
async def guard_resume(
    actor: Actor = Depends(get_actor),
    guard_service: TelegramGuardService = Depends(get_service_guard),
) -> TelegramGuardResponse:
    return await guard_service.resume(actor)


@router.patch(
    path="/config",
    name="telegram_guard:config",
    summary="Change account-wide Telegram limits for every process",
    status_code=status.HTTP_200_OK,
)
async def guard_config(
    data: TelegramGuardConfigUpdate,
    actor: Actor = Depends(get_actor),
    guard_service: TelegramGuardService = Depends(get_service_guard),
) -> TelegramGuardResponse:
    return await guard_service.update_config(actor, data)
