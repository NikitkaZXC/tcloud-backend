from uuid import UUID

from loguru import logger

from src.application.exception import DailyUploadLimitError
from src.application.schemas import Actor
from src.config import settings
from src.infrastructure.cache import RateLimitStore
from src.infrastructure.enums import UserRole
from src.infrastructure.integrations import Limit, TelegramGuard
from src.infrastructure.limits import file_limit
from src.infrastructure.security import cipher_size

DAY = 86400
GiB = 1024**3


def send_rules(actor: Actor, public: bool = False) -> tuple:
    if (actor.role == UserRole.ROOT and not public) or not settings.rate_limit.ENABLED:
        return ()
    return (
        ("telegram_send_minute", settings.rate_limit.TELEGRAM_SEND_MINUTE_USER),
        ("telegram_send_day", settings.rate_limit.TELEGRAM_SEND_DAY_USER),
    )


def _send_hits(
    actor: Actor, public: bool, parts: int, minute_parts: int | None
) -> list[tuple]:
    return [
        (
            scope,
            rule,
            (
                minute_parts
                if minute_parts is not None and scope == "telegram_send_minute"
                else parts
            ),
        )
        for scope, rule in send_rules(actor, public)
    ]


def send_parts(size: int | None, encrypt: bool) -> int:
    if not size:
        return 1
    stored = cipher_size(size) if encrypt else size
    return max(1, -(-stored // file_limit(False)))


async def take_send(
    limits: RateLimitStore, user_id: UUID | str, parts: int = 1, record: bool = True
) -> int:
    if not settings.rate_limit.ENABLED:
        return 0
    parts = max(parts, 1)
    wait = await limits.take(
        [
            (f"{scope}:user:{user_id}", rule.limit, rule.window, min(parts, rule.limit))
            for scope, rule in (
                ("telegram_send_minute", settings.rate_limit.TELEGRAM_SEND_MINUTE_USER),
                ("telegram_send_day", settings.rate_limit.TELEGRAM_SEND_DAY_USER),
            )
        ],
        record,
    )
    return max(wait, 1) if wait else 0


async def record_send(
    limits: RateLimitStore,
    actor: Actor,
    public: bool = False,
    parts: int = 1,
    minute_parts: int | None = None,
) -> None:
    for scope, rule, hits in _send_hits(actor, public, parts, minute_parts):
        try:
            await limits.hit(
                f"{scope}:user:{actor.user_id}", rule.limit, rule.window, True, hits
            )
        except Exception:
            logger.exception("Telegram send quota not recorded: scope={}", scope)


def counts_volume(actor: Actor, public: bool = False) -> bool:
    return public or not actor.is_admin


async def check_upload_volume(
    limits: RateLimitStore,
    guard: TelegramGuard,
    actor: Actor,
    size: int | None,
    public: bool = False,
) -> None:
    if not counts_volume(actor, public):
        return
    limit = int((await guard.config()).daily_upload_gb * GiB)
    if not limit:
        return
    allowed, used, retry_after = await limits.volume(
        f"upload_bytes:user:{actor.user_id}", size or 0, limit, DAY
    )
    if not allowed:
        await guard.limit_hit(Limit.DAILY_UPLOAD, actor.user_id)
        raise DailyUploadLimitError(
            f"at most {limit} bytes can be uploaded in 24 hours",
            retry_after=max(retry_after, 1),
            limit=limit,
            used=used,
        )


async def record_upload_volume(
    limits: RateLimitStore, user_id: UUID | str, size: int | None
) -> None:
    if not size:
        return
    try:
        await limits.volume(f"upload_bytes:user:{user_id}", size, 0, DAY, True)
    except Exception:
        logger.exception("Daily upload volume not recorded: user={}", user_id)
