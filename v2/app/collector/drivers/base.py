"""南向多协议驱动抽象基类（参考 FUXA Device Driver + Tag Engine 模式）"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.collector.grm_client import GrmReadItem
from app.domains.realtime.hub import TelemetryPoint


@dataclass(frozen=True)
class ProtocolFieldMeta:
    key: str
    label: str
    field_type: str = "text"  # text | password | number | textarea
    required: bool = True
    placeholder: str = ""


@dataclass(frozen=True)
class ProtocolMeta:
    protocol: str
    display_name: str
    mode: str  # "polling" | "push"
    supports_write: bool
    implemented: bool
    description: str
    fields: list[ProtocolFieldMeta] = field(default_factory=list)


@dataclass(frozen=True)
class TagConfig:
    variable_id: int
    name: str
    address: str  # 协议寻址路径（GRM 为变量名，MQTT 为 topic::$.json.path，HTTP 为 $.json.path）
    rw: bool = False
    pulse: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DataSourceConfig:
    site_id: int
    module_id: int
    name: str
    protocol: str  # "grm" | "mqtt" | "http" | ...
    module_number: str
    module_secret: str
    module_url: str
    poll_interval_seconds: int = 5  # 热路径轮询间隔（4G 流量卡站点可配 30~60s）
    history_push_interval_seconds: int = 60  # 冷路径数据分析全量归档间隔（默认 60s）
    config: dict[str, Any] = field(default_factory=dict)


OnPointsCallback = Callable[[list[TelemetryPoint]], Awaitable[None]]


class BaseProtocolDriver(ABC):
    """统一南向协议驱动基类：同时支持轮询型（GRM/HTTP）与推送型（MQTT）数据源"""

    meta: ProtocolMeta

    @abstractmethod
    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        """批量读取点位原始值（轮询型驱动实现；推送型驱动可返回当前内存快照）"""

    async def read_tags(self, tags: list[TagConfig]) -> list[GrmReadItem]:
        """按完整 TagConfig 批量读取（默认回退到 read_batch）"""
        return await self.read_batch([t.address or t.name for t in tags])

    @abstractmethod
    async def write_single(self, variable_name: str, value: float) -> int:
        """向目标设备下发单点控制指令（不支持写入的协议应抛出 PermissionError）"""

    async def write_tag(self, tag: TagConfig, value: float) -> int:
        """按完整 TagConfig（含可配置写指令模板）下发控制"""
        return await self.write_single(tag.address or tag.name, value)

    async def run_push_loop(
        self,
        tags: list[TagConfig],
        on_points: OnPointsCallback,
        stop_event: Any,
    ) -> None:
        """推送型驱动（如 MQTT）长连接事件循环；轮询型驱动无需覆写"""
        _ = (tags, on_points, stop_event)
        raise NotImplementedError(f"Driver {self.meta.protocol} does not support push mode")

    async def close(self) -> None:
        """释放长连接或底层客户端资源"""
        return None
