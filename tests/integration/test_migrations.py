import asyncio

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.config import settings
from src.infrastructure.database.repositories import StorageRepository, UserRepository


def test_models_match_migrations(migrated: None, alembic_config: Config):
    command.check(alembic_config)


def test_downgrade_and_upgrade_again(migrated: None, alembic_config: Config):
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)


def run_sql(statement: str) -> None:
    async def run() -> None:
        engine = create_async_engine(settings.db.ASYNC_URL.get_secret_value())
        async with engine.begin() as connection:
            await connection.execute(text(statement))
        await engine.dispose()

    asyncio.run(run())


def test_login_case_clash_stops_the_upgrade(migrated: None, alembic_config: Config):
    command.downgrade(alembic_config, "0015")
    try:
        run_sql(
            "INSERT INTO users (id, login, password_hash, role, blocked, "
            "failed_logins, created_at, updated_at) VALUES "
            "(gen_random_uuid(), 'Bob', 'x', 'user', false, 0, now(), now()), "
            "(gen_random_uuid(), 'bob', 'x', 'user', false, 0, now(), now())"
        )
        with pytest.raises(RuntimeError, match="case: (Bob, bob|bob, Bob)$"):
            command.upgrade(alembic_config, "head")
    finally:
        run_sql("DELETE FROM users WHERE lower(login) = 'bob'")
        command.upgrade(alembic_config, "head")


async def test_logins_are_unique_ignoring_case(engine):
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        users = UserRepository(session)
        user = await users.create("Alice", "x", "user", pending=True)
        await session.commit()
        assert (await users.get_by_login("aLICE")).id == user.id
        assert await users.count_pending() == 1
        assert [found.id for found in await users.get_all(pending=True)] == [user.id]
        storage = await StorageRepository(session).create(-1002, user.id)
        await session.commit()
        assert await StorageRepository(session).owned_ids(user.id) == [storage.id]
        with pytest.raises(IntegrityError):
            await users.create("ALICE", "x", "user")
