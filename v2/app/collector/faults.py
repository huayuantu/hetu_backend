"""协议无关的南向采集故障统一抽象与可扩展分类器"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx

from app.collector.grm_client import GrmError

FaultCategory = Literal[
    "device_offline",
    "auth_failed",
    "timeout",
    "network",
    "protocol_error",
    "config_error",
    "partial_failure",
    "unknown",
]


@dataclass(frozen=True)
class CollectionFault:
    category: FaultCategory
    summary: str
    suggestion: str
    detail: str
    protocol_code: str | None = None


ProtocolFaultClassifier = Callable[[Exception], CollectionFault | None]

_PROTOCOL_CLASSIFIERS: dict[str, ProtocolFaultClassifier] = {}


def register_protocol_classifier(protocol: str, classifier: ProtocolFaultClassifier) -> None:
    """注册协议专属故障映射器（未来接入 Modbus / OPC-UA / MQTT 仅需注册映射函数）"""
    _PROTOCOL_CLASSIFIERS[protocol.strip().lower()] = classifier


def _classify_grm_error(exc: Exception) -> CollectionFault | None:
    if not isinstance(exc, GrmError):
        return None
    code = exc.code
    detail = str(exc)
    proto_code = f"GRM:{code}"

    if code == 9:
        return CollectionFault(
            category="device_offline",
            summary="设备离线，未连接到网关云端",
            suggestion="请检查现场网关供电、4G/SIM 卡流量或网线连接状态",
            detail=detail,
            protocol_code=proto_code,
        )
    if code in {1, 2, 3, 8}:
        return CollectionFault(
            category="auth_failed",
            summary="网关鉴权失败或会话失效",
            suggestion="请核对模块编号、密钥配置，若持续失败请检查是否被其他终端抢占会话",
            detail=detail,
            protocol_code=proto_code,
        )
    if code >= 500:
        return CollectionFault(
            category="network",
            summary=f"网关云端服务异常（HTTP {code}）",
            suggestion="请稍后观察自动重试，若长时间未恢复请联系云网关服务商",
            detail=detail,
            protocol_code=f"HTTP:{code}",
        )
    return CollectionFault(
        category="protocol_error",
        summary=f"设备返回协议异常（错误码 {code}）",
        suggestion="请展开查看原始错误详情并核对设备寄存器与点位配置",
        detail=detail,
        protocol_code=proto_code,
    )


register_protocol_classifier("grm", _classify_grm_error)


def _classify_generic_error(exc: Exception) -> CollectionFault:
    detail = str(exc).strip() or exc.__class__.__name__

    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return CollectionFault(
            category="timeout",
            summary="设备或网关通信超时",
            suggestion="请检查现场网络延迟、防火墙放行规则及轮询超时设置",
            detail=detail,
            protocol_code="TIMEOUT",
        )
    if isinstance(exc, (httpx.ConnectError, ConnectionError, OSError)):
        return CollectionFault(
            category="network",
            summary="无法建立网络连接",
            suggestion="请检查目标地址、端口可达性以及 DNS/路由配置",
            detail=detail,
            protocol_code=exc.__class__.__name__.upper(),
        )
    if isinstance(exc, (ValueError, KeyError)):
        return CollectionFault(
            category="config_error",
            summary="采集源或点位配置异常",
            suggestion="请在系统设置中核对采集模块地址、协议参数与点位绑定",
            detail=detail,
            protocol_code="CONFIG",
        )
    return CollectionFault(
        category="unknown",
        summary="采集过程发生未预期异常",
        suggestion="请展开原始详情或查看采集器日志进一步排查",
        detail=detail,
        protocol_code=exc.__class__.__name__.upper(),
    )


def classify_collection_error(protocol: str, exc: Exception) -> CollectionFault:
    """将任意协议驱动抛出的底层异常归一映射为前端可统一消费的结构化故障"""
    classifier = _PROTOCOL_CLASSIFIERS.get(protocol.strip().lower())
    if classifier is not None:
        matched = classifier(exc)
        if matched is not None:
            return matched
    return _classify_generic_error(exc)


def make_partial_failure_fault(
    *,
    protocol: str,
    failed_samples: list[tuple[str, int]],
    total_points: int,
    failed_points: int,
) -> CollectionFault:
    """构造部分点位读取异常的结构化故障（对应 degraded 状态）"""
    sample_text = "、".join(
        f"{name}(码:{code})" if code else name for name, code in failed_samples[:5]
    )
    suffix = f" 等 {failed_points} 个点位" if failed_points > 5 else ""
    detail = f"异常点位示例：{sample_text}{suffix}" if sample_text else f"共 {failed_points} 个点位无有效值"
    return CollectionFault(
        category="partial_failure",
        summary=f"部分点位读取失败（{failed_points}/{total_points}）",
        suggestion="设备在线，请核对异常点位在 PLC/网关中的变量名或寄存器地址",
        detail=detail,
        protocol_code=f"{protocol.strip().upper()}:PARTIAL",
    )
