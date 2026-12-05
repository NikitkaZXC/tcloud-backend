import itertools
import time

import pytest

from src.config import settings
from src.infrastructure.security import (
    PowExpiredError,
    PowInvalidError,
    check_challenge,
    new_challenge,
    solved,
)


def solve(challenge: str, bits: int) -> str:
    return next(
        str(index) for index in itertools.count() if solved(challenge, str(index), bits)
    )


def test_solution_needs_leading_zero_bits():
    challenge, _ = new_challenge(8, 300)
    solution = solve(challenge, 8)
    assert solved(challenge, solution, 8)
    assert solved(challenge, "anything", 0)


def test_valid_solution_returns_nonce_and_lifetime():
    challenge, expires_at = new_challenge(settings.app.REGISTER_POW_BITS, 300)
    nonce, left = check_challenge(
        challenge, solve(challenge, settings.app.REGISTER_POW_BITS)
    )
    assert nonce == challenge.split(".")[0] and 0 < left <= 300
    assert expires_at - int(time.time()) <= 300


def test_challenge_is_signed_with_the_secret(monkeypatch):
    challenge, _ = new_challenge(settings.app.REGISTER_POW_BITS, 300)
    solution = solve(challenge, settings.app.REGISTER_POW_BITS)
    monkeypatch.setattr(
        settings.app.SECRET_KEY, "get_secret_value", lambda: "another-secret-" * 3
    )
    with pytest.raises(PowInvalidError):
        check_challenge(challenge, solution)


def test_expired_challenge():
    challenge, _ = new_challenge(settings.app.REGISTER_POW_BITS, 0)
    with pytest.raises(PowExpiredError):
        check_challenge(challenge, solve(challenge, settings.app.REGISTER_POW_BITS))
