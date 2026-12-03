"""巨控 GRM 云协议驱动适配器（基于 AsyncGrmClient 实现统一 BaseProtocolDriver 契约）"""

from typing import Any

from app.collector.drivers.base import (
    BaseProtocolDriver,
    DataSourceConfig,
    ProtocolFieldMeta,
    ProtocolMeta,
)
from app.collector.grm_client import AsyncGrmClient, GrmReadItem
from app.core.config import settings


class GrmProtocolDriver(BaseProtocolDriver):
    meta = ProtocolMeta(
        protocol="grm",
        display_name="巨控 GRM 云网关",
        mode="polling",
        supports_write=True,
        implemented=True,
        description="通过巨控云 HTTP 接口进行周期性只读轮询 (OP=R) 与双向控制下发 (OP=W)",
        fields=[
            ProtocolFieldMeta(
                key="module_number",
                label="模块编号",
                placeholder="例如：55513650106",
            ),
            ProtocolFieldMeta(
                key="module_secret",
                label="模块密钥",
                field_type="password",
                placeholder="巨控模块通信密码",
            ),
            ProtocolFieldMeta(
                key="module_url",
                label="网关地址",
                placeholder="http://www.yunplc.com:7080",
            ),
        ],
    )

    def __init__(self, source: DataSourceConfig, redis: Any) -> None:
        self._client = AsyncGrmClient(
            module_number=source.module_number,
            module_secret=source.module_secret,
            module_url=source.module_url,
            redis=redis,
            batch_size=settings.grm_batch_size,
        )

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        return await self._client.read_batch(variable_names)

    async def write_single(self, variable_name: str, value: float) -> int:
        return await self._client.write_single(variable_name, value)
