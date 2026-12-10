from datetime import datetime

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
    since: datetime | None = None
    until: datetime | None = None


class GuardFloodServiceRead(BaseModel):
    at: datetime
    seconds: int
    action: str
    background: bool
    paused: list[str]


class GuardUsageServiceRead(BaseModel):
    used: int
    limit: int | None
    remaining: int | None


class GuardCountsServiceRead(BaseModel):
    total: int
    actions: dict[str, int]


class GuardWindowServiceRead(BaseModel):
    actions: dict[str, GuardUsageServiceRead]
    origins: dict[str, GuardCountsServiceRead]
    flood_waits: GuardCountsServiceRead


class GuardStatsServiceRead(BaseModel):
    windows: dict[str, GuardWindowServiceRead]
    series: dict[str, list[int]]


class GuardServiceRead(BaseModel):
    stats: GuardStatsServiceRead
    actions: dict[str, GuardActionServiceRead]
    breaker: GuardBreakerServiceRead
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
