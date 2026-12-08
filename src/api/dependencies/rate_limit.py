import ipaddress
from collections.abc import Awaitable, Callable

from fastapi import Depends, Request
from loguru import logger

from src.api.dependencies.auth import get_actor
from src.application.exception import RateLimitedError
from src.application.factory import get_runtime
from src.application.schemas import Actor
from src.config import settings
from src.config.models import RateLimitRule
from src.infrastructure.background import AppRuntime
from src.infrastructure.cache import RateLimitStore
from src.infrastructure.enums import UserRole

BACKOFF_TTL = 3600


def ip_bucket(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if ip.version == 6 and ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def client_ip(request: Request) -> str:
    return ip_bucket(request.client.host) if request.client is not None else "unknown"


class RateLimiter:
    def __init__(self, store: RateLimitStore) -> None:
        self._store = store

    async def hit(self, scope: str, identity: str, rule: RateLimitRule) -> None:
        if not settings.rate_limit.ENABLED:
            return
        try:
            count, retry_after = await self._store.hit(
                f"{scope}:{identity}", rule.limit, rule.window
            )
        except Exception:
            logger.exception(
                "Rate limit check failed, request allowed: scope={}", scope
            )
            return
        if count > rule.limit:
            logger.warning(
                "Rate limit exceeded: scope={} count={} limit={}/{}s",
                scope,
                count,
                rule.limit,
                rule.window,
            )
            raise RateLimitedError(
                "too many requests, try later", retry_after=max(retry_after, 1)
            )

    async def wait(self, *keys: str) -> None:
        if not settings.rate_limit.ENABLED:
            return
        try:
            left = max([await self._store.locked_for(key) for key in keys])
        except Exception:
            logger.exception("Backoff check failed, request allowed")
            return
        if left:
            raise RateLimitedError(
                "too many wrong attempts, try later", retry_after=left
            )

    async def back_off(self, free: int, caps: dict[str, int]) -> None:
        if not settings.rate_limit.ENABLED:
            return
        for key, cap in caps.items():
            try:
                await self._store.backoff(key, free, cap, BACKOFF_TTL)
            except Exception:
                logger.exception("Backoff not recorded: key={}", key)


def get_rate_limiter(runtime: AppRuntime = Depends(get_runtime)) -> RateLimiter:
    return RateLimiter(runtime.rate_limits)


def rate_limit_by_ip(scope: str, rule: RateLimitRule) -> Callable[..., Awaitable[None]]:
    async def dependency(
        request: Request, limiter: RateLimiter = Depends(get_rate_limiter)
    ) -> None:
        await limiter.hit(scope, f"ip:{client_ip(request)}", rule)

    return dependency


def rate_limit_by_user(
    scope: str, rule: RateLimitRule
) -> Callable[..., Awaitable[None]]:
    async def dependency(
        actor: Actor = Depends(get_actor),
        limiter: RateLimiter = Depends(get_rate_limiter),
    ) -> None:
        await limiter.hit(scope, f"user:{actor.user_id}", rule)

    return dependency


rate_limit_api = rate_limit_by_user("api", settings.rate_limit.API_USER)


async def rate_limit_telegram_write(
    actor: Actor = Depends(get_actor),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> None:
    if actor.role != UserRole.ROOT:
        await limiter.hit(
            "telegram_write",
            f"user:{actor.user_id}",
            settings.rate_limit.TELEGRAM_WRITE_USER,
        )
