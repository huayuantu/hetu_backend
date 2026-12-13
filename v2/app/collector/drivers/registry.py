"""协议驱动注册表：统一管理所有南向协议适配器与前端动态表单元信息"""

from typing import Any

from app.collector.drivers.base import BaseProtocolDriver, DataSourceConfig, ProtocolMeta
from app.collector.drivers.grm import GrmProtocolDriver
from app.collector.drivers.http_driver import HttpProtocolDriver
from app.collector.drivers.mock_driver import MockProtocolDriver
from app.collector.drivers.mqtt_driver import MqttProtocolDriver


class DriverRegistry:
    def __init__(self) -> None:
        self._drivers: dict[str, type[BaseProtocolDriver]] = {}

    def register(self, driver_cls: type[BaseProtocolDriver]) -> None:
        self._drivers[driver_cls.meta.protocol.lower()] = driver_cls

    def infer_protocol(self, module_url: str, explicit_protocol: str | None = None) -> str:
        if explicit_protocol and explicit_protocol.strip():
            return explicit_protocol.strip().lower()
        lower = (module_url or "").strip().lower()
        if lower.startswith(("mqtt://", "mqtts://")):
            return "mqtt"
        return "grm"

    def create(self, source: DataSourceConfig, redis: Any) -> BaseProtocolDriver:
        proto = self.infer_protocol(source.module_url, source.protocol)
        driver_cls = self._drivers.get(proto)
        if driver_cls is None:
            raise ValueError(f"Unsupported protocol driver: {proto}")
        return driver_cls(source=source, redis=redis)  # type: ignore[call-arg]

    def list_protocols(self) -> list[ProtocolMeta]:
        return [cls.meta for cls in self._drivers.values()]


driver_registry = DriverRegistry()
driver_registry.register(GrmProtocolDriver)
driver_registry.register(HttpProtocolDriver)
driver_registry.register(MqttProtocolDriver)
driver_registry.register(MockProtocolDriver)
