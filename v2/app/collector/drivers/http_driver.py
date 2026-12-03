"""HTTP / WebAPI 轮询驱动（支持 JSONPath 寻址、量程换算与可选写指令模板）"""

import json
from typing import Any

import httpx

from app.collector.drivers.base import (
    BaseProtocolDriver,
    DataSourceConfig,
    ProtocolFieldMeta,
    ProtocolMeta,
    TagConfig,
)
from app.collector.drivers.utils import (
    coerce_and_scale,
    extract_json_path,
    render_command_template,
)
from app.collector.grm_client import GrmReadItem


class HttpProtocolDriver(BaseProtocolDriver):
    meta = ProtocolMeta(
        protocol="http",
        display_name="HTTP / WebAPI 轮询",
        mode="polling",
        supports_write=True,
        implemented=True,
        description="周期性请求 REST API 并按 JSONPath 提取指标值；仅在点位显式配置写指令 URL 后允许控制下发",
        fields=[
            ProtocolFieldMeta(
                key="endpoint_url",
                label="采集接口 URL",
                placeholder="https://api.example.com/v1/telemetry",
            ),
            ProtocolFieldMeta(
                key="method",
                label="HTTP 方法",
                required=False,
                placeholder="GET 或 POST（默认 GET）",
            ),
            ProtocolFieldMeta(
                key="headers",
                label="自定义请求头 (JSON)",
                field_type="textarea",
                required=False,
                placeholder='{"Authorization": "Bearer xxx"}',
            ),
        ],
    )

    def __init__(self, source: DataSourceConfig, redis: Any = None) -> None:
        self._source = source
        self._redis = redis

    def _endpoint_url(self) -> str:
        return str(self._source.config.get("endpoint_url") or self._source.module_url or "").strip()

    def _headers(self) -> dict[str, str]:
        raw = self._source.config.get("headers")
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(k): str(v) for k, v in parsed.items()}
            except ValueError:
                pass
        return {}

    async def _fetch_json(self) -> Any:
        url = self._endpoint_url()
        if not url:
            raise ValueError("HTTP 数据源未配置 endpoint_url")
        method = str(self._source.config.get("method") or "GET").upper()
        headers = self._headers()
        req_body = self._source.config.get("body")
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            if method == "POST":
                resp = await client.post(url, headers=headers, json=req_body)
            else:
                resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()

    async def read_batch(self, variable_names: list[str]) -> list[GrmReadItem]:
        data = await self._fetch_json()
        results: list[GrmReadItem] = []
        for name in variable_names:
            raw = extract_json_path(data, name)
            val = coerce_and_scale(raw)
            if val is None:
                results.append(GrmReadItem(name=name, value=None, error_code=1))
            else:
                results.append(GrmReadItem(name=name, value=val, error_code=0))
        return results

    async def read_tags(self, tags: list[TagConfig]) -> list[GrmReadItem]:
        data = await self._fetch_json()
        results: list[GrmReadItem] = []
        for tag in tags:
            raw = extract_json_path(data, tag.address or tag.name)
            val = coerce_and_scale(raw, tag.meta)
            if val is None:
                results.append(GrmReadItem(name=tag.name, value=None, error_code=1))
            else:
                results.append(GrmReadItem(name=tag.name, value=val, error_code=0))
        return results

    async def write_single(self, variable_name: str, value: float) -> int:
        _ = (variable_name, value)
        raise PermissionError("HTTP 点位需要通过点位写指令配置 (meta.command.url) 才允许下发")

    async def write_tag(self, tag: TagConfig, value: float) -> int:
        cmd_cfg = tag.meta.get("command") if isinstance(tag.meta, dict) else None
        if not isinstance(cmd_cfg, dict) or not str(cmd_cfg.get("url") or "").strip():
            raise PermissionError("该 HTTP 点位未配置写指令目标 URL，仅支持只读")

        url = str(cmd_cfg["url"]).strip()
        method = str(cmd_cfg.get("method") or "POST").upper()
        headers = {**self._headers()}
        extra_headers = cmd_cfg.get("headers")
        if isinstance(extra_headers, dict):
            headers.update({str(k): str(v) for k, v in extra_headers.items()})

        rendered = render_command_template(
            str(cmd_cfg.get("payload_template") or '{"value": {{value}}}'),
            value=value,
            name=tag.name,
        )
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            try:
                body_json = json.loads(rendered)
                resp = await client.request(method, url, headers=headers, json=body_json)
            except ValueError:
                resp = await client.request(
                    method, url, headers=headers, content=rendered.encode("utf-8")
                )
        resp.raise_for_status()
        return 0
