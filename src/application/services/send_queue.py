import asyncio
import time

from loguru import logger

from src.application.services.quota import take_send
from src.application.services.temp import cancel_task
from src.infrastructure.background import AppRuntime, QueueUnavailableError, enqueue
from src.infrastructure.enums import TaskStatus, UploadQueue

POLL = 1.0
REASON = "send_quota"


def parked_waiting(wait: float) -> dict:
    return {"reason": REASON, "until": time.time() + max(wait, POLL)}


class SendQueue:
    def __init__(self, runtime: AppRuntime) -> None:
        self._runtime = runtime

    async def release(self) -> int:
        store = self._runtime.store
        released = 0
        for user_id in await store.send_users():
            for task_id in await store.send_parked(user_id):
                task = await store.get(task_id)
                if task and task.get("cancel"):
                    await cancel_task(store, task_id, self._runtime.spawn)
                    task = None
                if (
                    not task
                    or task["status"] in TaskStatus.finished()
                    or (task.get("waiting") or {}).get("reason") != REASON
                ):
                    await store.unpark_send(task_id, user_id)
                    continue
                parts = task["params"].get("quota_parts", 1)
                limits = self._runtime.rate_limits
                wait = await take_send(limits, user_id, parts, record=False)
                if wait:
                    until = time.time() + wait
                    if abs(until - (task["waiting"].get("until") or 0)) > POLL:
                        await store.update(task_id, waiting=parked_waiting(wait))
                    break
                if not await self._enqueue(task):
                    break
                await take_send(limits, user_id, parts)
                await store.unpark_send(task_id, user_id)
                released += 1
        return released

    async def _enqueue(self, task: dict) -> bool:
        store = self._runtime.store
        queue = UploadQueue.TELEGRAM
        await store.update(task["id"], waiting={"reason": f"queue:{queue}"})
        try:
            async with self._runtime.handoff_lock:
                await store.join_queue(task["id"], queue, task["priority_level"])
                await enqueue(
                    queue,
                    task["priority_level"],
                    task_id=str(task["id"]),
                    generation=task.get("generation") or 0,
                )
        except QueueUnavailableError:
            logger.warning("Task {}: broker unavailable, stays parked", task["id"])
            await store.leave_queues(task["id"])
            await store.update(task["id"], waiting=parked_waiting(POLL))
            return False
        logger.info("Task {} left the send quota queue", task["id"])
        return True

    async def run(self) -> None:
        while True:
            await asyncio.sleep(POLL)
            try:
                await self.release()
            except Exception:
                logger.exception("Send quota queue failed")
