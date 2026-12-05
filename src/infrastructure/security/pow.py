import hashlib
import hmac
import secrets
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.config import settings
from src.infrastructure.security.exception import PowExpiredError, PowInvalidError


def _sign(body: str) -> str:
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"tcloud-register-pow"
    ).derive(settings.app.SECRET_KEY.get_secret_value().encode())
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def new_challenge(bits: int, ttl: int) -> tuple[str, int]:
    expires_at = int(time.time()) + ttl
    body = f"{secrets.token_hex(16)}.{expires_at}.{bits}"
    return f"{body}.{_sign(body)}", expires_at


def solved(challenge: str, solution: str, bits: int) -> bool:
    digest = hashlib.sha256(f"{challenge}:{solution}".encode()).digest()
    return int.from_bytes(digest) >> (256 - bits) == 0 if bits else True


def check_challenge(challenge: str, solution: str) -> tuple[str, int]:
    parts = challenge.split(".")
    if len(parts) != 4:
        raise PowInvalidError("malformed challenge")
    nonce, expires_at, bits, signature = parts
    if not hmac.compare_digest(signature, _sign(f"{nonce}.{expires_at}.{bits}")):
        raise PowInvalidError("challenge signature is wrong")
    if int(bits) < settings.app.REGISTER_POW_BITS:
        raise PowInvalidError("challenge is easier than required")
    left = int(expires_at) - int(time.time())
    if left <= 0:
        raise PowExpiredError("challenge expired, get a new one")
    if not solved(challenge, solution, int(bits)):
        raise PowInvalidError("solution does not solve the challenge")
    return nonce, left
