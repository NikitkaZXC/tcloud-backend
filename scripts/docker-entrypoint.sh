#!/bin/sh
set -e

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
    alembic upgrade head
    python -m src.infrastructure.database.roles
fi

exec "$@"
