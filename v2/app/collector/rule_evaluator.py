"""实时告警规则评估引擎（供单进程采集器每轮采集后即时评估 scada_rule）"""

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class RuleSpec:
    id: int
    site_id: int
    variable_id: int
    variable_name: str
    name: str
    description: str
    alert_type: str
    alert_level: str
    threshold: float
    state: int
    duration: str


@dataclass(frozen=True)
class AlertTransition:
    fingerprint: str
    status: str  # "firing" | "resolved"
    site_id: int
    rule_id: int
    variable_id: int
    variable_name: str
    level: str
    title: str
    content: str


def parse_duration_seconds(raw: str | None) -> float:
    if not raw:
        return 0.0
    m = _DURATION_RE.match(raw)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    multiplier = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}.get(unit, 1.0)
    return max(0.0, val * multiplier)


def check_condition(value: float, alert_type: str, threshold: float) -> bool:
    op = (alert_type or "gt").strip().lower()
    if op in ("gt", "hight_limit", "high_limit", ">"):
        return value > threshold
    if op in ("lt", "low_limit", "<"):
        return value < threshold
    if op in ("gte", ">="):
        return value >= threshold
    if op in ("lte", "<="):
        return value <= threshold
    if op in ("eq", "=", "=="):
        return abs(value - threshold) < 1e-6
    return False


def format_op_symbol(alert_type: str) -> str:
    op = (alert_type or "gt").strip().lower()
    return {
        "gt": ">",
        "hight_limit": ">",
        "high_limit": ">",
        "lt": "<",
        "low_limit": "<",
        "gte": "≥",
        "lte": "≤",
        "eq": "=",
    }.get(op, op)


class RealtimeRuleEvaluator:
    """有状态防抖评估器：持续超限满 duration 秒触发 firing，恢复/停用/删除触发 resolved"""

    def __init__(self) -> None:
        self._breach_since: dict[int, float] = {}
        self._firing: dict[int, RuleSpec] = {}

    def evaluate(
        self,
        site_id: int,
        rules: list[RuleSpec],
        live_by_var_id: dict[int, float],
        now_ts: float,
    ) -> list[AlertTransition]:
        transitions: list[AlertTransition] = []
        active_rule_ids: set[int] = set()

        for rule in rules:
            if rule.state != 1:
                continue
            active_rule_ids.add(rule.id)
            val = live_by_var_id.get(rule.variable_id)
            if val is None:
                continue

            breached = check_condition(val, rule.alert_type, rule.threshold)
            duration_sec = parse_duration_seconds(rule.duration)

            if breached:
                first_seen = self._breach_since.setdefault(rule.id, now_ts)
                if (now_ts - first_seen) >= duration_sec and rule.id not in self._firing:
                    self._firing[rule.id] = rule
                    op_sym = format_op_symbol(rule.alert_type)
                    desc = (
                        f"当前值 {val:.2f} {op_sym} 阈值 {rule.threshold}（持续 {rule.duration}）"
                    )
                    if rule.description:
                        desc = f"{desc} · {rule.description}"
                    transitions.append(
                        AlertTransition(
                            fingerprint=f"rule-{rule.id}",
                            status="firing",
                            site_id=rule.site_id,
                            rule_id=rule.id,
                            variable_id=rule.variable_id,
                            variable_name=rule.variable_name,
                            level=rule.alert_level or "warning",
                            title=rule.name,
                            content=desc,
                        )
                    )
            else:
                self._breach_since.pop(rule.id, None)
                if rule.id in self._firing:
                    self._firing.pop(rule.id, None)
                    transitions.append(
                        AlertTransition(
                            fingerprint=f"rule-{rule.id}",
                            status="resolved",
                            site_id=rule.site_id,
                            rule_id=rule.id,
                            variable_id=rule.variable_id,
                            variable_name=rule.variable_name,
                            level=rule.alert_level or "warning",
                            title=rule.name,
                            content=f"数值已恢复正常（当前值 {val:.2f}）",
                        )
                    )

        # 已停用或已删除的规则若此前处于 firing，自动结单 resolved
        stale_firing_ids = [
            rid
            for rid, spec in self._firing.items()
            if spec.site_id == site_id and rid not in active_rule_ids
        ]
        for rid in stale_firing_ids:
            spec = self._firing.pop(rid)
            self._breach_since.pop(rid, None)
            transitions.append(
                AlertTransition(
                    fingerprint=f"rule-{spec.id}",
                    status="resolved",
                    site_id=spec.site_id,
                    rule_id=spec.id,
                    variable_id=spec.variable_id,
                    variable_name=spec.variable_name,
                    level=spec.alert_level or "warning",
                    title=spec.name,
                    content="告警规则已停用或删除，自动结单",
                )
            )

        return transitions


async def dispatch_alert_transitions(
    api_base_url: str,
    transitions: list[AlertTransition],
    webhook_secret: str = "",
) -> None:
    if not transitions or not api_base_url:
        return
    url = f"{api_base_url.rstrip('/')}/api/v2/alerts/webhook"
    payload: dict[str, Any] = {
        "alerts": [
            {
                "fingerprint": t.fingerprint,
                "status": t.status,
                "labels": {
                    "site_id": str(t.site_id),
                    "rule_id": str(t.rule_id),
                    "variable_id": str(t.variable_id),
                    "variable_name": t.variable_name,
                    "severity": t.level,
                    "alertname": t.title,
                },
                "annotations": {
                    "summary": t.title,
                    "description": t.content,
                },
            }
            for t in transitions
        ]
    }
    headers: dict[str, str] = {}
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            logger.info("Dispatched %d alert transition(s): %s", len(transitions), resp.text)
    except Exception as exc:
        logger.warning("Failed to dispatch alert transitions: %s", exc)
