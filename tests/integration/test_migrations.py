import asyncio
import json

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


def run_sql(statement: str) -> list:
    async def run() -> list:
        engine = create_async_engine(settings.db.ASYNC_URL.get_secret_value())
        async with engine.begin() as connection:
            result = await connection.execute(text(statement))
            rows = list(result.all()) if result.returns_rows else []
        await engine.dispose()
        return rows

    return asyncio.run(run())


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


def test_oldest_storage_of_a_user_becomes_personal(
    migrated: None, alembic_config: Config
):
    command.downgrade(alembic_config, "0021")
    try:
        run_sql(
            "INSERT INTO users (id, login, password_hash, role, blocked, "
            "failed_logins, created_at, updated_at) SELECT gen_random_uuid(), role, "
            "'x', role, false, 0, now(), now() "
            "FROM unnest(ARRAY['user', 'admin', 'root']) AS role"
        )
        run_sql(
            "INSERT INTO storages (id, tg_chat_id, owner_id, created_at, updated_at) "
            "SELECT gen_random_uuid(), row_number() OVER (ORDER BY login, age), "
            "users.id, now() - age * interval '1 day', now() "
            "FROM users, generate_series(1, 3) AS age"
        )
        run_sql(
            "INSERT INTO storages (id, tg_chat_id, created_at, updated_at) "
            "VALUES (gen_random_uuid(), 100, now(), now())"
        )
        command.upgrade(alembic_config, "head")
        marked = run_sql(
            "SELECT users.login, storages.created_at = "
            "(SELECT min(created_at) FROM storages AS s WHERE s.owner_id = users.id) "
            "FROM storages JOIN users ON users.id = owner_id WHERE personal"
        )
        assert marked == [("user", True)]
        with pytest.raises(IntegrityError):
            run_sql("UPDATE storages SET personal = true")
        command.downgrade(alembic_config, "0021")
        assert run_sql("SELECT count(*) FROM storages") == [(10,)]
    finally:
        run_sql("DELETE FROM storages")
        run_sql("DELETE FROM users")
        command.upgrade(alembic_config, "head")


def test_removed_themes_become_dark_or_light(migrated: None, alembic_config: Config):
    def themed(theme: str) -> dict:
        return {
            "uploads": {"priority": "high"},
            "interface": {"theme": theme, "folder_view": "grid"},
        }

    themes = {
        "sunset": "dark",
        "navy": "dark",
        "lavender": "light",
        "clay": "light",
        "dark": "dark",
        "light": "light",
        "system": "system",
    }
    unthemed = {"empty": {}, "no-theme": {"interface": {"folder_view": "grid"}}}
    before = {theme: themed(theme) for theme in themes} | unthemed
    after = {old: themed(new) for old, new in themes.items()} | unthemed
    command.downgrade(alembic_config, "0022")
    try:
        run_sql(
            "INSERT INTO users (id, login, password_hash, role, blocked, "
            "failed_logins, settings, created_at, updated_at) "
            "SELECT gen_random_uuid(), key, 'x', 'user', false, 0, value, now(), now() "
            f"FROM jsonb_each('{json.dumps(before)}')"
        )
        command.upgrade(alembic_config, "head")
        assert dict(run_sql("SELECT login, settings FROM users")) == after
        command.downgrade(alembic_config, "0022")
        assert dict(run_sql("SELECT login, settings FROM users")) == after
    finally:
        run_sql("DELETE FROM users")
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
