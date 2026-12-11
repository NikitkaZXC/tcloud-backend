import asyncio
from types import SimpleNamespace
from uuid import uuid7

import pytest

from src.application.services import send_queue as send_queue_module
from src.application.services.send_queue import SendQueue
from src.config import settings
from src.infrastructure.cache import RateLimitStore, TaskStore


@pytest.fixture
def sent(monkeypatch) -> list[str]:
    queued: list[str] = []

    async def enqueue(queue, level, task_id, generation):
        queued.append(task_id)

    monkeypatch.setattr(send_queue_module, "enqueue", enqueue)
    return queued


def runtime(redis) -> SimpleNamespace:
    return SimpleNamespace(
        store=TaskStore(redis),
        rate_limits=RateLimitStore(redis),
        handoff_lock=asyncio.Lock(),
        spawn=lambda coroutine: asyncio.ensure_future(coroutine),
    )


async def park(store: TaskStore, user: str) -> str:
    task_id = uuid7()
    await store.create(
        {
            "id": task_id,
            "user_id": user,
            "status": "queued",
            "path": f"tcloud/x/{task_id}",
            "priority_level": 2,
            "waiting": {"reason": "send_quota", "until": 1},
            "params": {"file": "/nonexistent", "quota_parts": 1},
        }
    )
    await store.activate(task_id)
    await store.park_send(task_id, user)
    return str(task_id)


async def test_parked_tasks_leave_in_order_as_the_quota_frees(redis, sent, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 2)
    first = runtime(redis)
    user, other = str(uuid7()), str(uuid7())
    ids = [await park(first.store, user) for _ in range(3)]
    stranger = await park(first.store, other)
    assert await SendQueue(first).release() == 3
    assert [item for item in sent if item in ids] == ids[:2] and stranger in sent
    task = await first.store.get(ids[2])
    assert task["waiting"]["reason"] == "send_quota" and task["waiting"]["until"] > 1
    assert (await first.store.get(ids[0]))["waiting"] == {
        "reason": "queue:uploads.telegram"
    }
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 3)
    restarted = runtime(redis)
    assert await SendQueue(restarted).release() == 1
    assert sent[-1] == ids[2]
    assert await restarted.store.send_users() == []


async def test_cancelled_and_gone_tasks_are_dropped(redis, sent, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 1)
    current = runtime(redis)
    user = str(uuid7())
    cancelled = await park(current.store, user)
    await current.store.update(cancelled, cancel=True)
    gone = await park(current.store, user)
    await redis.delete(f"tcloud:task:{gone}")
    waiting = await park(current.store, user)
    assert await SendQueue(current).release() == 1
    assert sent == [waiting]
    assert (await current.store.get(cancelled))["status"] == "cancelled"
    assert await current.store.send_parked(user) == []
