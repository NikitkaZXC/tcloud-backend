import asyncio

import asyncpg
from loguru import logger

from src.config import settings


async def grant_app_role(
    connection: asyncpg.Connection, user: str, password: str, database: str
) -> None:
    name = await connection.fetchval("SELECT quote_ident($1::text)", user)
    secret = await connection.fetchval("SELECT quote_literal($1::text)", password)
    db = await connection.fetchval("SELECT quote_ident($1::text)", database)
    exists = await connection.fetchval(
        "SELECT 1 FROM pg_roles WHERE rolname = $1", user
    )
    verb = "ALTER" if exists else "CREATE"
    for statement in (
        f"{verb} ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
        f"NOREPLICATION NOBYPASSRLS PASSWORD {secret}",
        f"GRANT CONNECT ON DATABASE {db} TO {name}",
        f"GRANT USAGE ON SCHEMA public TO {name}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {name}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {name}",
    ):
        await connection.execute(statement)


async def main() -> None:
    db = settings.db
    user, password = db.APP_USER, db.APP_PASSWORD.get_secret_value()
    if not user:
        return
    if user == db.USER.get_secret_value() or not password:
        raise SystemExit(
            "POSTGRES_APP_USER must differ from POSTGRES_USER and have POSTGRES_APP_PASSWORD"
        )
    connection = await asyncpg.connect(
        host=db.HOST,
        port=db.PORT,
        user=db.USER.get_secret_value(),
        password=db.PASSWORD.get_secret_value(),
        database=db.DB,
    )
    try:
        async with connection.transaction():
            await grant_app_role(connection, user, password, db.DB)
    finally:
        await connection.close()
    logger.info("Postgres app role {} is ready", user)


if __name__ == "__main__":
    asyncio.run(main())
