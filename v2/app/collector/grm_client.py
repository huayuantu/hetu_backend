import asyncio
import json
from dataclasses import dataclass
from typing import Any

import httpx

SID_TTL_SECONDS = 540
SID_LOCK_TTL_SECONDS = 10
GRM_SID_EXPIRED_CODE = 8
GRM_SID_RETRY_CODES = frozenset({8, 9})


class GrmError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"GRM error {code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GrmToken:
    sid: str
    data_url: str


@dataclass(frozen=True)
class GrmReadItem:
    name: str
    value: float | None = None
    error_code: int = 0


class AsyncGrmClient:
    """集中式异步 GRM 客户端：单模块唯一 Redis SID + 串行锁 (In-flight=1) + 超量分片"""

    _headers = {
        "Accept": "*/*",
        "Connection": "keep-alive",
        "Content-Type": "text/plain;charset=UTF-8",
    }

    def __init__(
        self,
        module_number: str,
        module_secret: str,
        module_url: str,
        redis: Any,
        http_client: httpx.AsyncClient | None = None,
        batch_size: int = 200,
        timeout: float = 8.0,
    ) -> None:
        self._module_number = module_number
        self._module_secret = module_secret
        self._module_url = module_url.rstrip("/")
        self._redis = redis
        self._http = http_client
        self._batch_size = max(1, batch_size)
        self._timeout = timeout
        self._serial_lock = asyncio.Lock()

    @property
    def _sid_key(self) -> str:
        return f"grm:sid:{self._module_number}"

    @property
    def _sid_lock_key(self) -> str:
        return f"grm:sid:lock:{self._module_number}"

    async def _post_text(self, url: str, body: str) -> str:
        if self._http is not None:
            resp = await self._http.post(
                url, headers=self._headers, content=body.encode("utf-8"), timeout=self._timeout
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout, trust_env=False) as client:
                resp = await client.post(url, headers=self._headers, content=body.encode("utf-8"))
        if resp.status_code != 200:
            raise GrmError(resp.status_code, f"HTTP {resp.status_code}")
        return resp.text

    async def _exlogon(self) -> GrmToken:
        data = f"GRM={self._module_number}\r\nPASS={self._module_secret}"
        text = await self._post_text(f"{self._module_url}/exlog", data)
        lines = text.split("\r\n")
        if lines[0] == "OK" and len(lines) >= 3:
            data_url = lines[1].split("=", 1)[1]
            sid = lines[2].split("=", 1)[1]
            return GrmToken(sid=sid, data_url=data_url)
        if lines[0] == "ERROR" and len(lines) >= 3:
            raise GrmError(int(lines[1]), lines[2])
        raise GrmError(-1, "Unexpected /exlog response")

    async def get_or_refresh_token(self, force_refresh: bool = False) -> GrmToken:
        if not force_refresh:
            cached = await self._redis.get(self._sid_key)
            if cached:
                parsed = json.loads(cached)
                return GrmToken(sid=parsed["sid"], data_url=parsed["data_url"])

        acquired = await self._redis.set(self._sid_lock_key, "1", nx=True, ex=SID_LOCK_TTL_SECONDS)
        if not acquired:
            await asyncio.sleep(0.15)
            cached = await self._redis.get(self._sid_key)
            if cached:
                parsed = json.loads(cached)
                return GrmToken(sid=parsed["sid"], data_url=parsed["data_url"])

        try:
            token = await self._exlogon()
            await self._redis.set(
                self._sid_key,
                json.dumps({"sid": token.sid, "data_url": token.data_url}),
                ex=SID_TTL_SECONDS,
            )
            return token
        finally:
            if acquired:
                await self._redis.delete(self._sid_lock_key)

    async def _exdata_once(self, token: GrmToken, data: str, op: str) -> list[str]:
        url = f"http://{token.data_url}/exdata?SID={token.sid}&OP={op}"
        text = await self._post_text(url, data)
        lines = text.split("\r\n")
        if lines[0] == "OK":
            await self._redis.expire(self._sid_key, SID_TTL_SECONDS)
            return lines[1:]
        if lines[0] == "ERROR" and len(lines) >= 3:
            raise GrmError(int(lines[1]), lines[2])
        raise GrmError(-1, "Unexpected /exdata response")

    async def _exdata_with_single_retry(self, data: str, op: str) -> list[str]:
        async with self._serial_lock:
            token = await self.get_or_refresh_token(force_refresh=False)
            try:
                return await self._exdata_once(token, data, op)
            except GrmError as err:
                if err.code not in GRM_SID_RETRY_CODES:
                    raise
                await self._redis.delete(self._sid_key)
                refreshed = await self.get_or_refresh_token(force_refresh=True)
                return await self._exdata_once(refreshed, data, op)

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        if not variable_names:
            return []
        results: list[GrmReadItem] = []
        for start in range(0, len(variable_names), self._batch_size):
            chunk = variable_names[start : start + self._batch_size]
            body = f"{len(chunk)}\r\n" + "\r\n".join(chunk)
            lines = await self._exdata_with_single_retry(body, "R")
            count = int(lines[0])
            for name, row in zip(chunk, lines[1 : count + 1], strict=True):
                if row.startswith("#ERROR#"):
                    results.append(GrmReadItem(name=name, value=None, error_code=int(row[7:])))
                else:
                    results.append(GrmReadItem(name=name, value=float(row), error_code=0))
        return results

    async def write_single(self, variable_name: str, value: float) -> int:
        body = f"1\r\n{variable_name}\r\n{value}\r\n"
        lines = await self._exdata_with_single_retry(body, "W")
        return int(lines[1]) if len(lines) > 1 else 0
