import fakeredis.aioredis
import httpx
import pytest

from app.collector.grm_client import AsyncGrmClient


@pytest.mark.asyncio
async def test_grm_client_reuses_single_sid_and_never_double_calls() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.url.path}?{request.url.query.decode()}")
        if request.url.path == "/exlog":
            return httpx.Response(200, text="OK\r\nADDR=data.yunplc.com\r\nSID=SID-001")
        if "OP=R" in str(request.url):
            return httpx.Response(200, text="OK\r\n2\r\n34.2\r\n1.18")
        return httpx.Response(404, text="ERROR\r\n404\r\nNot Found")

    transport = httpx.MockTransport(handler)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = AsyncGrmClient(
            module_number="M001",
            module_secret="sec",
            module_url="http://yunplc.com",
            redis=redis,
            http_client=http_client,
        )
        res1 = await client.read_batch(["COD", "DO1"])
        res2 = await client.read_batch(["COD", "DO1"])

    assert [r.value for r in res1] == [34.2, 1.18]
    assert [r.value for r in res2] == [34.2, 1.18]
    # 1 login + 2 single reads (never double-called!)
    assert calls.count("/exlog?") == 1
    assert len([c for c in calls if "OP=R" in c]) == 2
    await redis.aclose()


@pytest.mark.asyncio
async def test_grm_client_refreshes_sid_once_on_error_8() -> None:
    exlog_count = 0
    read_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exlog_count, read_count
        if request.url.path == "/exlog":
            exlog_count += 1
            return httpx.Response(
                200, text=f"OK\r\nADDR=data.yunplc.com\r\nSID=SID-00{exlog_count}"
            )
        if "OP=R" in str(request.url):
            read_count += 1
            if "SID=SID-001" in str(request.url):
                return httpx.Response(200, text="ERROR\r\n8\r\nSID expired")
            return httpx.Response(200, text="OK\r\n1\r\n7.24")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = AsyncGrmClient(
            module_number="M002",
            module_secret="sec",
            module_url="http://yunplc.com",
            redis=redis,
            http_client=http_client,
        )
        items = await client.read_batch(["PH"])

    assert items[0].value == 7.24
    assert exlog_count == 2
    assert read_count == 2
    await redis.aclose()


@pytest.mark.asyncio
async def test_grm_client_chunks_large_read_batches_and_writes_single() -> None:
    chunk_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/exlog":
            return httpx.Response(200, text="OK\r\nADDR=data.yunplc.com\r\nSID=SID-CHUNK")
        if "OP=R" in str(request.url):
            lines = request.content.decode("utf-8").split("\r\n")
            n = int(lines[0])
            chunk_sizes.append(n)
            values = "\r\n".join("1.5" for _ in range(n))
            return httpx.Response(200, text=f"OK\r\n{n}\r\n{values}")
        if "OP=W" in str(request.url):
            return httpx.Response(200, text="OK\r\n1\r\n0")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = AsyncGrmClient(
            module_number="M003",
            module_secret="sec",
            module_url="http://yunplc.com",
            redis=redis,
            http_client=http_client,
            batch_size=200,
        )
        names = [f"V{i}" for i in range(250)]
        items = await client.read_batch(names)
        write_err = await client.write_single("PUMP_1", 1.0)

    assert len(items) == 250
    assert chunk_sizes == [200, 50]
    assert write_err == 0
    await redis.aclose()
