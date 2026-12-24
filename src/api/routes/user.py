from uuid import UUID

from fastapi import APIRouter, Depends, Response, status

from src.api.dependencies import get_actor, get_root
from src.api.routes.auth import delete_auth_cookies
from src.api.schemas import (
    ApiKeyCreate,
    ApiKeyResponse,
    GrantCreate,
    GrantResponse,
    MeResponse,
    UserApprove,
    UserCreate,
    UserResponse,
    UserSessionResponse,
    UserUpdate,
)
from src.application.factory import (
    get_service_api_key,
    get_service_grant,
    get_service_user,
    get_service_user_auth,
)
from src.application.schemas import (
    Actor,
    GrantServiceCreate,
    UserServiceCreate,
    UserServiceUpdate,
)
from src.application.services import (
    ApiKeyService,
    GrantService,
    UserAuthService,
    UserService,
)

router = APIRouter(prefix="/users", tags=["Users"])


@router.get(
    path="/me",
    name="users:me",
    summary="Current user with folder grants",
    status_code=status.HTTP_200_OK,
)
async def me(
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> MeResponse:
    user = await user_service.me(actor)
    return MeResponse(**user.model_dump(), grants=actor.grants, settings=actor.settings)


@router.get(
    path="",
    name="users:list",
    summary="All users (admin)",
    status_code=status.HTTP_200_OK,
)
async def get_users(
    pending: bool | None = None,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> list[UserResponse]:
    return await user_service.get_all(actor, pending)


@router.post(
    path="",
    name="users:create",
    summary="Create a user (admin) or an admin (root) with a personal storage",
    status_code=status.HTTP_201_CREATED,
)
async def create_user(
    data: UserCreate,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> UserResponse:
    return await user_service.create(
        actor,
        UserServiceCreate(
            login=data.login,
            password=data.password.get_secret_value(),
            role=data.role,
        ),
    )


@router.get(
    path="/{user_id}",
    name="users:get",
    summary="User (admin)",
    status_code=status.HTTP_200_OK,
)
async def get_user(
    user_id: UUID,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> UserResponse:
    return await user_service.get(actor, user_id)


@router.patch(
    path="/{user_id}",
    name="users:update",
    summary="Change role, block or reset the password: sessions are logged out",
    status_code=status.HTTP_200_OK,
)
async def update_user(
    user_id: UUID,
    data: UserUpdate,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> UserResponse:
    return await user_service.update(
        actor,
        user_id,
        UserServiceUpdate(
            role=data.role,
            blocked=data.blocked,
            can_share=data.can_share,
            password=data.password.get_secret_value() if data.password else None,
        ),
    )


@router.post(
    path="/{user_id}/approve",
    name="users:approve",
    summary="Approve a self-registered user and create their personal storage",
    status_code=status.HTTP_200_OK,
)
async def approve_user(
    user_id: UUID,
    data: UserApprove | None = None,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> UserResponse:
    return await user_service.approve(actor, user_id, data.can_share if data else False)


@router.delete(
    path="/{user_id}",
    name="users:delete",
    summary="Delete a user with the personal storage, grants, keys and sessions",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_user(
    user_id: UUID,
    actor: Actor = Depends(get_actor),
    user_service: UserService = Depends(get_service_user),
) -> None:
    await user_service.delete(actor, user_id)


@router.get(
    path="/{user_id}/grants",
    name="users:grants",
    summary="Folder grants of a user",
    status_code=status.HTTP_200_OK,
)
async def get_grants(
    user_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> list[GrantResponse]:
    return await grant_service.get_all(actor, user_id)


@router.put(
    path="/{user_id}/grants",
    name="users:grant",
    summary="Grant access to a folder; a grant on the same folder is replaced",
    status_code=status.HTTP_200_OK,
)
async def put_grant(
    user_id: UUID,
    data: GrantCreate,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> GrantResponse:
    return await grant_service.put(
        actor, user_id, GrantServiceCreate.model_validate(data.model_dump())
    )


@router.delete(
    path="/{user_id}/grants/{grant_id}",
    name="users:revoke-grant",
    summary="Take a folder grant away",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_grant(
    user_id: UUID,
    grant_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> None:
    await grant_service.delete(actor, user_id, grant_id)


@router.get(
    path="/{user_id}/api-keys",
    name="users:api-keys",
    summary="API keys of a user (without the keys themselves)",
    status_code=status.HTTP_200_OK,
)
async def get_api_keys(
    user_id: UUID,
    actor: Actor = Depends(get_actor),
    api_key_service: ApiKeyService = Depends(get_service_api_key),
) -> list[ApiKeyResponse]:
    return await api_key_service.get_all(actor, user_id)


@router.post(
    path="/{user_id}/api-keys",
    name="users:create-api-key",
    summary="Issue an API key: it is shown only in this response",
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key(
    user_id: UUID,
    data: ApiKeyCreate,
    actor: Actor = Depends(get_actor),
    api_key_service: ApiKeyService = Depends(get_service_api_key),
) -> ApiKeyResponse:
    return await api_key_service.create(actor, user_id, data.name)


@router.delete(
    path="/{user_id}/api-keys/{key_id}",
    name="users:revoke-api-key",
    summary="Revoke an API key",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_api_key(
    user_id: UUID,
    key_id: UUID,
    actor: Actor = Depends(get_actor),
    api_key_service: ApiKeyService = Depends(get_service_api_key),
) -> None:
    await api_key_service.delete(actor, user_id, key_id)


@router.get(
    path="/{user_id}/sessions",
    name="users:sessions",
    summary="Active sessions of any user (root only)",
    status_code=status.HTTP_200_OK,
)
async def get_user_sessions(
    user_id: UUID,
    actor: Actor = Depends(get_root),
    auth_service: UserAuthService = Depends(get_service_user_auth),
) -> list[UserSessionResponse]:
    return await auth_service.sessions(actor, user_id)


@router.delete(
    path="/{user_id}/sessions/{session_id}",
    name="users:session-revoke",
    summary="End a session of any user (root only)",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_user_session(
    user_id: UUID,
    session_id: UUID,
    response: Response,
    actor: Actor = Depends(get_root),
    auth_service: UserAuthService = Depends(get_service_user_auth),
) -> None:
    if await auth_service.revoke_session(actor, session_id, user_id):
        delete_auth_cookies(response)
