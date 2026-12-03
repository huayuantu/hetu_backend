import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from app.core.config import settings

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _verify_django_pbkdf2(password: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    iterations = int(parts[1])
    salt = parts[2]
    expected = parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    actual = base64.b64encode(dk).decode("ascii")
    return hmac.compare_digest(actual, expected)


def _verify_legacy_sha1(password: str, stored_hash: str) -> bool:
    if len(stored_hash) != 40 or not settings.secret_key:
        return False
    digest = hashlib.sha1((settings.secret_key + password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, stored_hash)


def verify_and_upgrade_password(password: str, stored_hash: str) -> tuple[bool, str | None]:
    if stored_hash.startswith("$argon2"):
        try:
            _hasher.verify(stored_hash, password)
        except VerifyMismatchError:
            return False, None
        if _hasher.check_needs_rehash(stored_hash):
            return True, hash_password(password)
        return True, None

    if stored_hash.startswith("pbkdf2_sha256$"):
        if _verify_django_pbkdf2(password, stored_hash):
            return True, hash_password(password)
        return False, None

    if _verify_legacy_sha1(password, stored_hash):
        return True, hash_password(password)

    return False, None


def create_access_token(user_id: int, username: str, roles: list[str]) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "username": username,
        "roles": roles,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.access_token_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


def generate_refresh_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    return raw, token_hash


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
