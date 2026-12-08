import threading

from src.infrastructure.security import hashing


async def test_argon2_runs_on_its_own_bounded_pool():
    name = await hashing._run(lambda: threading.current_thread().name)
    assert name.startswith("argon2")
    assert hashing._pool._max_workers >= 2
    assert await hashing.verify_password("x", await hashing.hash_password("x"))
