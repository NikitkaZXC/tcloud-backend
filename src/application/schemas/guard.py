from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from src.infrastructure.integrations import GuardConfig


class GuardActionServiceRead(BaseModel):
    limit: int | None = None
    window: int | None = None
    effective: float | None = None
    used: int | None = None
    active: int | None = None
    paused_until: datetime | None = None
    slow_until: datetime | None = None


class GuardBreakerServiceRead(BaseModel):
    open: bool
    reason: str | None = None
    kind: str | None = None
    since: datetime | None = None
    until: datetime | None = None


class GuardFloodServiceRead(BaseModel):
    at: datetime
    seconds: int
    action: str
    kind: str = "flood_wait"
    origin: str | None = None
    background: bool
    paused: list[str]


class GuardUsageServiceRead(BaseModel):
    used: int
    limit: int | None
    remaining: int | None


class GuardCountsServiceRead(BaseModel):
    total: int
    actions: dict[str, int]


class GuardFloodCountsServiceRead(GuardCountsServiceRead):
    kinds: dict[str, int] = {}


class GuardLimitServiceRead(BaseModel):
    count: int
    wait_seconds: float = 0


class GuardLimitUserServiceRead(BaseModel):
    user_id: UUID
    login: str | None = None
    count: int
    limits: dict[str, int]


class GuardLimitsServiceRead(BaseModel):
    total: int = 0
    items: dict[str, GuardLimitServiceRead] = {}
    users: list[GuardLimitUserServiceRead] = []


class GuardWindowServiceRead(BaseModel):
    actions: dict[str, GuardUsageServiceRead]
    origins: dict[str, GuardCountsServiceRead]
    flood_waits: GuardFloodCountsServiceRead
    limits: GuardLimitsServiceRead


class GuardStatsServiceRead(BaseModel):
    windows: dict[str, GuardWindowServiceRead]
    series: dict[str, list[int]]
    limits_series: list[int]
    limits_recent: dict[str, int]


class GuardRestrictedServiceRead(BaseModel):
    kind: str
    action: str
    at: datetime
    probe_at: datetime | None = None
    backoff: int | None = None
    probes: int = 0


class GuardServiceRead(BaseModel):
    stats: GuardStatsServiceRead
    actions: dict[str, GuardActionServiceRead]
    breaker: GuardBreakerServiceRead
    restricted: GuardRestrictedServiceRead | None = None
    floods: list[GuardFloodServiceRead]
    config: GuardConfig


class GuardConfigServiceUpdate(BaseModel):
    send_per_minute: int | None = None
    delete_per_minute: int | None = None
    edit_per_minute: int | None = None
    read_per_minute: int | None = None
    create_per_day: int | None = None
    downloads: int | None = None
    background_slowdown: float | None = None
    cooldown_seconds: int | None = None
    account_wide_seconds: int | None = None
    breaker_seconds: int | None = None
    breaker_floods: int | None = None
    breaker_cooldown_seconds: int | None = None
    daily_upload_gb: float | None = None
    restricted_probe_seconds: int | None = None
    restricted_max_probe_seconds: int | None = None
