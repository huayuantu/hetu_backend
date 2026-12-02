"""L3 真实环境只读冒烟测试（严格零 GRM 写入，自动清理测试 Redis 键）"""

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import websockets
from redis.asyncio import Redis
from sqlalchemy import text

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import create_access_token
from app.domains.realtime.hub import TelemetryPoint, latest_hash_key, publish_points

BASE_HTTP = "http://127.0.0.1:18001"
BASE_WS = "ws://127.0.0.1:18001"


async def main() -> None:
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    async with httpx.AsyncClient(base_url=BASE_HTTP, timeout=10.0, trust_env=False) as client:
        # 1. Capabilities
        cap = (await client.get("/api/v2/capabilities")).json()
        assert cap["version"] == "2.0.0"

        # 2. Fetch 1 real active user & 1 readonly variable
        async with AsyncSessionLocal() as db:
            user_row = (
                await db.execute(
                    text("SELECT id, username FROM sys_user WHERE status = 1 ORDER BY id LIMIT 1")
                )
            ).first()
            assert user_row is not None
            user_id, username = int(user_row[0]), str(user_row[1])

            ro_row = (
                await db.execute(
                    text(
                        """
                        SELECT m.site_id, v.id, v.name
                        FROM scada_variable v
                        JOIN scada_module m ON v.module_id = m.id
                        WHERE v.rw = false AND m.site_id IS NOT NULL
                        ORDER BY v.id LIMIT 1
                        """
                    )
                )
            ).first()
            assert ro_row is not None
            ro_site_id, ro_var_id, ro_var_name = int(ro_row[0]), int(ro_row[1]), str(ro_row[2])

        token = create_access_token(user_id=user_id, username=username, roles=["operator"])
        headers = {"Authorization": f"Bearer {token}"}

        # 3. Real PG REST queries (sites / variables / graphs / videos / cards / alerts / rules / presets)
        sites = (await client.get("/api/v2/sites", headers=headers)).json()
        assert len(sites) >= 1
        site_id = sites[0]["id"]

        variables = (await client.get(f"/api/v2/sites/{site_id}/variables", headers=headers)).json()
        graphs = (await client.get(f"/api/v2/sites/{site_id}/graphs", headers=headers)).json()
        videos = (await client.get(f"/api/v2/sites/{site_id}/videos", headers=headers)).json()
        cards = (
            await client.get(f"/api/v2/sites/{site_id}/dashboard/cards", headers=headers)
        ).json()
        alert_cnt = (
            await client.get(f"/api/v2/sites/{site_id}/alerts/count", headers=headers)
        ).json()
        rules = (await client.get(f"/api/v2/sites/{site_id}/alerts/rules", headers=headers)).json()
        presets = (
            await client.get(f"/api/v2/sites/{site_id}/analytics/presets", headers=headers)
        ).json()

        print(
            f"[REST] PASS site={site_id}: sites={len(sites)}, vars={len(variables)}, "
            f"graphs={len(graphs)}, videos={len(videos)}, cards={len(cards)}, "
            f"rules={len(rules)}, alerts={alert_cnt}, presets={len(presets)}"
        )

        # 4. Readonly variable 403 guard (ZERO GRM write!)
        cmd_resp = await client.post(
            f"/api/v2/sites/{ro_site_id}/commands",
            headers=headers,
            json={"variable_id": ro_var_id, "target_value": 1.0},
        )
        assert cmd_resp.status_code == 403
        print(f"[GUARD] PASS readonly {ro_var_name}(id={ro_var_id}) -> HTTP 403 (zero GRM write)")

        # 5. WebSocket snapshot + stale check on isolated site_id=999999
        test_site = 999999
        now_ts = int(time.time())
        # Seed initial snapshot directly into Redis Hash before subscribing
        await redis.hset(
            latest_hash_key(test_site),
            mapping={
                "80001": json.dumps({"id": 80001, "v": 34.25, "ts": now_ts, "q": "good"}),
                "80002": json.dumps({"id": 80002, "v": 1.18, "ts": now_ts - 60, "q": "good"}),
            },
        )
        async with websockets.connect(
            f"{BASE_WS}/api/v2/ws/realtime?token={token}", proxy=None
        ) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "subscribe",
                        "subId": "smoke",
                        "siteId": test_site,
                        "variableIds": [80001, 80002],
                    }
                )
            )
            snap = json.loads(await ws.recv())
            by_id = {p["id"]: p for p in snap["points"]}
            assert by_id[80001]["q"] == "good" and by_id[80002]["q"] == "stale"

            # Verify cross-process Redis Pub/Sub -> FastAPI RedisDeltaBridge -> WebSocket delta push!
            await publish_points(
                redis,
                site_id=test_site,
                points=[TelemetryPoint(id=80001, v=35.88, ts=now_ts + 2, q="good")],
            )
            delta = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            assert delta["type"] == "delta"
            assert delta["points"][0]["id"] == 80001
            assert delta["points"][0]["v"] == 35.88
        await redis.delete(latest_hash_key(test_site))
        print("[WS] PASS real WebSocket snapshot + stale + cross-process Redis Pub/Sub delta push")

    await redis.aclose()
    print("\nALL L3 REAL-ENV READONLY SMOKE CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
