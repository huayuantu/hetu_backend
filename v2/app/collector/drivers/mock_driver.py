"""本地仿真数据源驱动（Mock）：基于 Redis 哈希持久化模拟点位读写，用于零硬件风险联调与演示。"""

from typing import Any

from app.collector.drivers.base import (
    BaseProtocolDriver,
    DataSourceConfig,
    ProtocolMeta,
    TagConfig,
)
from app.collector.grm_client import GrmReadItem

MOCK_HASH_PREFIX = "hetu:v2:mock:module:"


class MockProtocolDriver(BaseProtocolDriver):
    """基于 Redis 共享状态的仿真驱动：支持实时读写回读确认与脉冲自动归零。"""

    meta = ProtocolMeta(
        protocol="mock",
        display_name="本地仿真数据源 (Mock)",
        mode="polling",
        supports_write=True,
        implemented=True,
        description="纯软件仿真数据源，读写存储在 Redis，用于本地联调、演示与控制回路测试（零硬件风险）。",
        fields=[],
    )

    def __init__(self, source: DataSourceConfig, redis: Any) -> None:
        self._source = source
        self._redis = redis
        self._key = f"{MOCK_HASH_PREFIX}{source.module_id}"

    @staticmethod
    def _decode(raw: Any) -> float | None:
        if raw is None:
            return None
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            return float(text)
        except (ValueError, TypeError):
            return None

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        if not variable_names:
            return []
        raw_vals = await self._redis.hmget(self._key, *variable_names)
        items: list[GrmReadItem] = []
        for name, raw in zip(variable_names, raw_vals, strict=True):
            val = self._decode(raw)
            if val is None:
                val = 0.0
                await self._redis.hset(self._key, name, str(val))
            items.append(GrmReadItem(name=name, value=val))
        return items

    async def read_tags(self, tags: list[TagConfig]) -> list[GrmReadItem]:
        if not tags:
            return []
        names = [t.address or t.name for t in tags]
        raw_vals = await self._redis.hmget(self._key, *names)
        items: list[GrmReadItem] = []
        for tag, key_name, raw in zip(tags, names, raw_vals, strict=True):
            val = self._decode(raw)
            if val is None:
                default_val = tag.meta.get("default")
                val = float(default_val) if isinstance(default_val, (int, float)) else 0.0
                await self._redis.hset(self._key, key_name, str(val))
            items.append(GrmReadItem(name=tag.name, value=val))
        return items

    async def write_single(self, variable_name: str, value: float) -> int:
        await self._redis.hset(self._key, variable_name, str(float(value)))
        if variable_name.endswith("_CMD"):
            feedback_name = f"{variable_name[:-4]}_RUN"
            await self._redis.hset(self._key, feedback_name, str(float(value)))
        return 0

    async def write_tag(self, tag: TagConfig, value: float) -> int:
        key_name = tag.address or tag.name
        return await self.write_single(key_name, value)
