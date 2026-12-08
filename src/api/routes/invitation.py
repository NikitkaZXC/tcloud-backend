from uuid import UUID

from fastapi import APIRouter, Depends, status

from src.api.dependencies import get_actor
from src.api.schemas import GrantResponse, InvitationResponse
from src.application.factory import get_service_grant
from src.application.schemas import Actor
from src.application.services import GrantService

router = APIRouter(prefix="/invitations", tags=["Invitations"])


@router.get(
    path="",
    name="invitations:mine",
    summary="Folder invitations waiting for you",
    status_code=status.HTTP_200_OK,
)
async def get_my_invitations(
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> list[InvitationResponse]:
    return await grant_service.my_invitations(actor)


@router.post(
    path="/{invitation_id}/accept",
    name="invitations:accept",
    summary="Accept an invitation: it becomes your folder grant",
    status_code=status.HTTP_200_OK,
)
async def accept_invitation(
    invitation_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> GrantResponse:
    return await grant_service.accept(actor, invitation_id)


@router.delete(
    path="/{invitation_id}",
    name="invitations:decline",
    summary="Decline an invitation",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def decline_invitation(
    invitation_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> None:
    await grant_service.decline(actor, invitation_id)
