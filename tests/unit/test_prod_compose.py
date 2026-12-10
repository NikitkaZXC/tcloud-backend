from pathlib import Path

from tests.fixtures.infrastructure import REDIS_APP_ACL

COMPOSE = (Path(__file__).resolve().parents[2] / "docker-compose.prod.yml").read_text()


def test_tests_run_with_the_prod_redis_acl():
    assert "resetkeys ~tcloud:* resetchannels -@all +@all -@dangerous" == REDIS_APP_ACL
    assert REDIS_APP_ACL in COMPOSE


def test_app_containers_never_get_owner_credentials():
    app_env = COMPOSE.split("x-worker-depends")[0]
    assert "POSTGRES_PASSWORD: ${POSTGRES_APP_PASSWORD:?" in app_env
    assert "REDIS_PASSWORD: ${REDIS_APP_PASSWORD:?" in app_env
    assert "8000:8000" not in COMPOSE
