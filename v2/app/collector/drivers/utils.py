"""多协议驱动通用工具：JSONPath 提取、量程换算、写指令模板渲染与 MQTT 通配符匹配"""

import re
import time
from typing import Any

_SEGMENT_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def extract_json_path(data: Any, path: str) -> Any:
    """支持 $.data.sensors[0].do / data.do / do 等路径提取"""
    clean = (path or "").strip()
    if not clean or clean == "$":
        return data
    if clean.startswith("$."):
        clean = clean[2:]
    elif clean.startswith("$"):
        clean = clean[1:]

    cur: Any = data
    for key_part, idx_part in _SEGMENT_RE.findall(clean):
        if key_part:
            if isinstance(cur, dict) and key_part in cur:
                cur = cur[key_part]
            else:
                return None
        elif idx_part:
            idx = int(idx_part)
            if isinstance(cur, list) and 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return None
    return cur


def coerce_and_scale(raw: Any, meta: dict[str, Any] | None = None) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        num = 1.0 if raw else 0.0
    else:
        try:
            num = float(raw)
        except (TypeError, ValueError):
            return None
    cfg = meta or {}
    scale = float(cfg.get("scale", 1.0) or 1.0)
    offset = float(cfg.get("offset", 0.0) or 0.0)
    return num * scale + offset


def render_command_template(
    template: str | None,
    *,
    value: float,
    name: str,
    ts: int | None = None,
) -> str:
    """渲染控制指令模板，支持 {{value}} / {{name}} / {{ts}} 占位符"""
    now_ts = ts if ts is not None else int(time.time())
    val_str = str(int(value)) if float(value).is_integer() else str(value)
    raw = (template or "").strip()
    if not raw:
        return val_str
    return (
        raw.replace("{{value}}", val_str)
        .replace("{{name}}", name)
        .replace("{{ts}}", str(now_ts))
    )


def mqtt_topic_matches(pattern: str, topic: str) -> bool:
    """标准 MQTT 主题匹配（支持单层 + 与多层 # 通配符）"""
    pat_parts = pattern.split("/")
    top_parts = topic.split("/")
    for idx, pat in enumerate(pat_parts):
        if pat == "#":
            return True
        if idx >= len(top_parts):
            return False
        if pat != "+" and pat != top_parts[idx]:
            return False
    return len(pat_parts) == len(top_parts)


def split_mqtt_address(address: str, fallback_name: str) -> tuple[str, str]:
    """解析 MQTT 点位地址：'topic::$.json.path' -> (topic, json_path)"""
    raw = (address or "").strip()
    if "::" in raw:
        topic, jpath = raw.split("::", 1)
        return topic.strip(), jpath.strip()
    if raw.startswith("$") or "." in raw:
        return "#", raw
    if "/" in raw:
        return raw, "$"
    return "#", f"$.{raw or fallback_name}"
