from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RateLimitStatus:
    locked: bool
    remaining_attempts: int
    retry_after_seconds: int


class LoginRateLimiter:
    def __init__(self, redis: Any, max_attempts: int = 5, lock_seconds: int = 900) -> None:
        self._redis = redis
        self._max_attempts = max_attempts
        self._lock_seconds = lock_seconds

    @staticmethod
    def _fail_key(identifier: str, ip: str) -> str:
        return f"auth:fail:{identifier.lower()}:{ip}"

    @staticmethod
    def _lock_key(identifier: str, ip: str) -> str:
        return f"auth:lock:{identifier.lower()}:{ip}"

    async def check_locked(self, identifier: str, ip: str) -> RateLimitStatus:
        ttl = await self._redis.ttl(self._lock_key(identifier, ip))
        if ttl and ttl > 0:
            return RateLimitStatus(locked=True, remaining_attempts=0, retry_after_seconds=int(ttl))
        raw_fails = await self._redis.get(self._fail_key(identifier, ip))
        fails = int(raw_fails) if raw_fails is not None else 0
        return RateLimitStatus(
            locked=False,
            remaining_attempts=max(self._max_attempts - fails, 0),
            retry_after_seconds=0,
        )

    async def record_failure(self, identifier: str, ip: str) -> RateLimitStatus:
        fail_key = self._fail_key(identifier, ip)
        lock_key = self._lock_key(identifier, ip)
        fails = int(await self._redis.incr(fail_key))
        await self._redis.expire(fail_key, self._lock_seconds)
        if fails >= self._max_attempts:
            await self._redis.set(lock_key, "1", ex=self._lock_seconds)
            return RateLimitStatus(
                locked=True,
                remaining_attempts=0,
                retry_after_seconds=self._lock_seconds,
            )
        return RateLimitStatus(
            locked=False,
            remaining_attempts=self._max_attempts - fails,
            retry_after_seconds=0,
        )

    async def reset(self, identifier: str, ip: str) -> None:
        await self._redis.delete(self._fail_key(identifier, ip), self._lock_key(identifier, ip))
