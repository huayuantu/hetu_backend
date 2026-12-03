"""轻量零依赖异步 MQTT v3.1.1 推送驱动（支持 Topic 通配符订阅、JSONPath 提取与可选写指令模板）"""

import asyncio
import json
import logging
import struct
import time
import uuid
from typing import Any
from urllib.parse import urlparse

from app.collector.drivers.base import (
    BaseProtocolDriver,
    DataSourceConfig,
    OnPointsCallback,
    ProtocolFieldMeta,
    ProtocolMeta,
    TagConfig,
)
from app.collector.drivers.utils import (
    coerce_and_scale,
    extract_json_path,
    mqtt_topic_matches,
    render_command_template,
    split_mqtt_address,
)
from app.collector.grm_client import GrmReadItem
from app.domains.realtime.hub import TelemetryPoint

logger = logging.getLogger(__name__)


def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _build_connect_packet(
    client_id: str, username: str = "", password: str = "", keepalive: int = 30
) -> bytes:
    flags = 0x02  # Clean Session
    payload = bytearray(_encode_utf8(client_id))
    if username:
        flags |= 0x80
        payload.extend(_encode_utf8(username))
    if password:
        flags |= 0x40
        payload.extend(_encode_utf8(password))
    var_header = _encode_utf8("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive)
    body = var_header + bytes(payload)
    return bytes([0x10]) + _encode_remaining_length(len(body)) + body


def _build_subscribe_packet(packet_id: int, topics: list[str]) -> bytes:
    body = bytearray(struct.pack("!H", packet_id))
    for topic in topics:
        body.extend(_encode_utf8(topic))
        body.append(0)  # QoS 0
    return bytes([0x82]) + _encode_remaining_length(len(body)) + bytes(body)


def _build_publish_packet(topic: str, payload: bytes, retain: bool = False) -> bytes:
    header_byte = 0x30 | (0x01 if retain else 0x00)
    body = _encode_utf8(topic) + payload
    return bytes([header_byte]) + _encode_remaining_length(len(body)) + body


async def _read_remaining_length(reader: asyncio.StreamReader) -> int:
    multiplier = 1
    value = 0
    while True:
        raw = await reader.readexactly(1)
        encoded = raw[0]
        value += (encoded & 127) * multiplier
        if (encoded & 128) == 0:
            return value
        multiplier *= 128
        if multiplier > 128 * 128 * 128:
            raise ValueError("Malformed MQTT remaining length")


class MqttProtocolDriver(BaseProtocolDriver):
    meta = ProtocolMeta(
        protocol="mqtt",
        display_name="MQTT Broker（长连接推送）",
        mode="push",
        supports_write=True,
        implemented=True,
        description="订阅 MQTT Topic 并按 JSONPath 实时解析点位；仅在点位显式配置写指令 Topic 后允许控制下发",
        fields=[
            ProtocolFieldMeta(
                key="broker_url",
                label="Broker 地址",
                placeholder="mqtt://127.0.0.1:1883",
            ),
            ProtocolFieldMeta(
                key="topics",
                label="订阅 Topic（逗号分隔）",
                placeholder="factory/site10/telemetry, factory/site10/#",
            ),
            ProtocolFieldMeta(key="username", label="用户名", required=False),
            ProtocolFieldMeta(key="password", label="密码", field_type="password", required=False),
        ],
    )

    def __init__(self, source: DataSourceConfig, redis: Any = None) -> None:
        self._source = source
        self._redis = redis
        self._latest: dict[str, float] = {}

    def _parse_broker(self) -> tuple[str, int, str, str]:
        raw_url = str(
            self._source.config.get("broker_url") or self._source.module_url or ""
        ).strip()
        if "://" not in raw_url:
            raw_url = f"mqtt://{raw_url}"
        parsed = urlparse(raw_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (8883 if parsed.scheme == "mqtts" else 1883)
        username = str(
            self._source.config.get("username")
            or parsed.username
            or self._source.module_number
            or ""
        )
        password = str(
            self._source.config.get("password")
            or parsed.password
            or self._source.module_secret
            or ""
        )
        return host, port, username, password

    def _collect_topics(self, tags: list[TagConfig]) -> list[str]:
        topics: set[str] = set()
        raw_topics = self._source.config.get("topics")
        if isinstance(raw_topics, list):
            for t in raw_topics:
                if str(t).strip():
                    topics.add(str(t).strip())
        elif isinstance(raw_topics, str):
            for t in raw_topics.split(","):
                if t.strip():
                    topics.add(t.strip())
        for tag in tags:
            t_pat, _ = split_mqtt_address(tag.address, tag.name)
            if t_pat and t_pat != "#":
                topics.add(t_pat)
        return sorted(topics) or ["#"]

    def parse_message_to_points(
        self,
        topic: str,
        payload_bytes: bytes,
        tags: list[TagConfig],
        now_ts: int | None = None,
    ) -> list[TelemetryPoint]:
        ts = now_ts if now_ts is not None else int(time.time())
        text = payload_bytes.decode("utf-8", errors="ignore").strip()
        parsed_data: Any = None
        try:
            parsed_data = json.loads(text)
        except ValueError:
            parsed_data = text

        points: list[TelemetryPoint] = []
        for tag in tags:
            t_pat, jpath = split_mqtt_address(tag.address, tag.name)
            if not mqtt_topic_matches(t_pat, topic):
                continue
            raw_val = (
                extract_json_path(parsed_data, jpath)
                if isinstance(parsed_data, (dict, list))
                else parsed_data
            )
            scaled = coerce_and_scale(raw_val, tag.meta)
            if scaled is not None:
                self._latest[tag.name] = scaled
                points.append(TelemetryPoint(id=tag.variable_id, v=scaled, ts=ts, q="good"))
        return points

    async def run_push_loop(
        self,
        tags: list[TagConfig],
        on_points: OnPointsCallback,
        stop_event: Any,
    ) -> None:
        host, port, username, password = self._parse_broker()
        topics = self._collect_topics(tags)
        backoff = 2

        while not stop_event.is_set():
            writer: asyncio.StreamWriter | None = None
            ping_task: asyncio.Task[None] | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=8.0
                )
                client_id = f"hetu-v2-{self._source.module_id}-{uuid.uuid4().hex[:6]}"
                writer.write(_build_connect_packet(client_id, username, password, keepalive=30))
                await writer.drain()

                # 读取 CONNACK
                connack_head = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
                rem_len = connack_head[1]
                connack_body = await asyncio.wait_for(reader.readexactly(rem_len), timeout=5.0)
                if len(connack_body) < 2 or connack_body[1] != 0:
                    raise ConnectionError(f"MQTT CONNACK rejected: {connack_body!r}")

                writer.write(_build_subscribe_packet(1, topics))
                await writer.drain()
                backoff = 2
                logger.info("MQTT connected %s:%s subscribed=%s", host, port, topics)

                async def _keepalive(stream_writer: asyncio.StreamWriter) -> None:
                    while not stop_event.is_set():
                        await asyncio.sleep(20)
                        stream_writer.write(bytes([0xC0, 0x00]))
                        await stream_writer.drain()

                ping_task = asyncio.create_task(_keepalive(writer))

                while not stop_event.is_set():
                    first = await reader.readexactly(1)
                    pkt_type = first[0] >> 4
                    qos = (first[0] >> 1) & 0x03
                    rem = await _read_remaining_length(reader)
                    body = await reader.readexactly(rem) if rem > 0 else b""

                    if pkt_type == 3:  # PUBLISH
                        t_len = struct.unpack("!H", body[:2])[0]
                        topic = body[2 : 2 + t_len].decode("utf-8", errors="ignore")
                        pos = 2 + t_len + (2 if qos > 0 else 0)
                        payload_bytes = body[pos:]
                        pts = self.parse_message_to_points(topic, payload_bytes, tags)
                        if pts:
                            await on_points(pts)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "MQTT driver %s disconnected (%s), retry in %ss",
                    self._source.name,
                    exc,
                    backoff,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except TimeoutError:
                    backoff = min(30, backoff * 2)
            finally:
                if ping_task is not None:
                    ping_task.cancel()
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        return [
            GrmReadItem(
                name=name,
                value=self._latest.get(name),
                error_code=0 if name in self._latest else 1,
            )
            for name in variable_names
        ]

    async def write_single(self, variable_name: str, value: float) -> int:
        _ = (variable_name, value)
        raise PermissionError("MQTT 点位需要通过点位写指令配置 (meta.command.topic) 才允许下发")

    async def write_tag(self, tag: TagConfig, value: float) -> int:
        cmd_cfg = tag.meta.get("command") if isinstance(tag.meta, dict) else None
        if not isinstance(cmd_cfg, dict) or not str(cmd_cfg.get("topic") or "").strip():
            raise PermissionError("该 MQTT 点位未配置写指令 Topic，仅支持只读")

        topic = str(cmd_cfg["topic"]).strip()
        retain = bool(cmd_cfg.get("retain", False))
        rendered = render_command_template(
            str(cmd_cfg.get("payload_template") or "{{value}}"),
            value=value,
            name=tag.name,
        )
        host, port, username, password = self._parse_broker()
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=6.0)
        try:
            client_id = f"hetu-cmd-{uuid.uuid4().hex[:8]}"
            writer.write(_build_connect_packet(client_id, username, password, keepalive=15))
            await writer.drain()
            head = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
            body = await asyncio.wait_for(reader.readexactly(head[1]), timeout=5.0)
            if len(body) < 2 or body[1] != 0:
                raise ConnectionError("MQTT broker rejected command connection")
            writer.write(_build_publish_packet(topic, rendered.encode("utf-8"), retain=retain))
            writer.write(bytes([0xE0, 0x00]))  # DISCONNECT
            await writer.drain()
            return 0
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
