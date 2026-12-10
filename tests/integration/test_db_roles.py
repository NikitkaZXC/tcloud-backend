import asyncpg
import pytest
from pydantic import SecretStr

from src.config import settings
from src.infrastructure.database import roles


async def connect(user: str, password: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=settings.db.HOST,
        port=settings.db.PORT,
        user=user,
        password=password,
        database=settings.db.DB,
    )


async def test_app_role_has_dml_only(migrated: None, monkeypatch):
    monkeypatch.setattr(settings.db, "APP_USER", "tcloud_app_test")
    monkeypatch.setattr(settings.db, "APP_PASSWORD", SecretStr("first"))
    await roles.main()
    monkeypatch.setattr(settings.db, "APP_PASSWORD", SecretStr("it's"))
    await roles.main()
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect("tcloud_app_test", "first")
    app = await connect("tcloud_app_test", "it's")
    try:
        async with app.transaction():
            await app.execute(
                "INSERT INTO users (id, login, password_hash, role, blocked, "
                "failed_logins, created_at, updated_at) VALUES "
                "(gen_random_uuid(), 'role-check', 'x', 'user', false, 0, now(), now())"
            )
            await app.execute(
                "UPDATE users SET blocked = true WHERE login = 'role-check'"
            )
            await app.execute("DELETE FROM users WHERE login = 'role-check'")
        for statement in (
            "CREATE TABLE intruder (id int)",
            "DROP TABLE users",
            "ALTER TABLE users ADD COLUMN x int",
            "TRUNCATE users",
            "CREATE ROLE other",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app.execute(statement)
        assert not await app.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        )
    finally:
        await app.close()


async def test_app_role_must_differ_from_the_owner(monkeypatch):
    monkeypatch.setattr(settings.db, "APP_USER", settings.db.USER.get_secret_value())
    monkeypatch.setattr(settings.db, "APP_PASSWORD", SecretStr("x"))
    with pytest.raises(SystemExit):
        await roles.main()
