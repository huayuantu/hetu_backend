import base64
import hashlib

import fakeredis.aioredis
import pytest

from app.core.config import settings
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_and_upgrade_password,
)
from app.domains.auth.rate_limit import LoginRateLimiter


def make_django_pbkdf2_hash(password: str, salt: str = "testsalt", iterations: int = 1000) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    encoded = base64.b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${iterations}${salt}${encoded}"


def test_argon2_hash_and_verify() -> None:
    hashed = hash_password("StrongPass123!")
    ok, upgraded = verify_and_upgrade_password("StrongPass123!", hashed)
    assert ok is True
    assert upgraded is None

    bad_ok, bad_upgraded = verify_and_upgrade_password("WrongPass", hashed)
    assert bad_ok is False
    assert bad_upgraded is None


def test_django_pbkdf2_verifies_and_returns_argon2_upgrade() -> None:
    legacy = make_django_pbkdf2_hash("LegacyPass!99")
    ok, upgraded = verify_and_upgrade_password("LegacyPass!99", legacy)
    assert ok is True
    assert upgraded is not None
    assert upgraded.startswith("$argon2")


def test_legacy_sha1_verifies_and_upgrades_to_argon2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "secret_key", "unit-test-secret-key")
    legacy_sha1 = hashlib.sha1(b"unit-test-secret-keyMyOldPass").hexdigest()
    ok, upgraded = verify_and_upgrade_password("MyOldPass", legacy_sha1)
    assert ok is True
    assert upgraded is not None
    assert upgraded.startswith("$argon2")
    assert len(upgraded) <= 100


def test_jwt_and_refresh_token_helpers() -> None:
    token = create_access_token(user_id=7, username="operator", roles=["operator"])
    payload = decode_access_token(token)
    assert payload["sub"] == "7"
    assert payload["username"] == "operator"
    assert payload["roles"] == ["operator"]

    raw, digest = generate_refresh_token()
    assert hash_refresh_token(raw) == digest


@pytest.mark.asyncio
async def test_login_rate_limiter_locks_after_five_failures() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    limiter = LoginRateLimiter(redis=redis, max_attempts=5, lock_seconds=900)

    for idx in range(4):
        status = await limiter.record_failure("operator", "127.0.0.1")
        assert status.locked is False
        assert status.remaining_attempts == 4 - idx

    fifth = await limiter.record_failure("operator", "127.0.0.1")
    assert fifth.locked is True
    assert fifth.retry_after_seconds > 0

    check = await limiter.check_locked("operator", "127.0.0.1")
    assert check.locked is True

    await limiter.reset("operator", "127.0.0.1")
    after_reset = await limiter.check_locked("operator", "127.0.0.1")
    assert after_reset.locked is False
