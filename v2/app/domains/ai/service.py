"""AI 总览构建服务：LLM 配置管理、站点白盒盘点与受控结构化总览生成。"""

import json
import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domains.realtime.hub import read_snapshot
from app.models.existing import ScadaModule, ScadaRule, ScadaSite, ScadaVariable

AI_CONFIG_REDIS_KEY = "hetu:v2:ai:config"

PRESET_INSTRUCTIONS: dict[str, str] = {
    "compliance": (
        "请采用【环保达标监控视角】：优先挑选总排口出水 COD、氨氮、pH、总磷、总氮、瞬时流量以及已配置告警规则的受控点位，"
        "生成 4~6 张核心 ISA-101 模拟量标尺卡（number）+ 1~2 张最关键水质指标的 24h 趋势折线卡（line）。"
    ),
    "energy": (
        "请采用【工艺与能耗运营视角】：优先挑选好氧池溶解氧（DO）、风机频率/电流、液位、加药/流量及电表水表类指标，"
        "生成 4~6 张标尺卡（number）+ 1~2 张核心工艺波动趋势卡（line）。"
    ),
    "executive": (
        "请采用【站长极简巡检视角】：严格精简为 4 张最核心的代表性指标标尺卡（number）+ 1 张核心出水指标趋势卡（line），"
        "避免信息过载，让站长 5 秒扫完站点健康状态。"
    ),
}


class LlmRuntimeConfig(BaseModel):
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"


class LlmConfigOut(BaseModel):
    base_url: str
    model: str
    has_api_key: bool
    api_key_masked: str
    configured: bool


class LlmConfigUpdateIn(BaseModel):
    base_url: str = Field(..., min_length=1, max_length=255)
    model: str = Field(..., min_length=1, max_length=128)
    api_key: str | None = Field(default=None, max_length=512)


class LlmTestIn(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


class LlmTestOut(BaseModel):
    ok: bool
    latency_ms: int | None = None
    model: str = ""
    reply: str = ""
    error: str = ""


class InventoryAlertPoint(BaseModel):
    variable_id: int
    variable_name: str
    details: str
    rule_name: str
    alert_type: str
    alert_level: str
    threshold: float


class SiteInventoryOut(BaseModel):
    site_id: int
    site_name: str
    total_variables: int
    analog_count: int
    switch_count: int
    ledger_column_count: int
    live_point_count: int
    alert_rule_count: int
    alert_points: list[InventoryAlertPoint]
    llm_configured: bool
    llm_model: str


class ChatMessageIn(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=4000)


class CurrentCardIn(BaseModel):
    variable_id: int
    variable_name: str = ""
    title: str = ""
    card_type: str = "number"
    config: dict[str, Any] = Field(default_factory=dict)
    position: int = 0


class AiComposeIn(BaseModel):
    preset: str | None = None
    prompt: str = Field(default="", max_length=2000)
    current_cards: list[CurrentCardIn] = Field(default_factory=list)
    history: list[ChatMessageIn] = Field(default_factory=list)


class ProposedCardOut(BaseModel):
    variable_id: int
    variable_name: str
    title: str
    card_type: str
    config: dict[str, Any] = Field(default_factory=dict)
    position: int = 0
    reason: str = ""


class AiComposeOut(BaseModel):
    reply: str
    cards: list[ProposedCardOut]
    warnings: list[str] = Field(default_factory=list)


def mask_api_key(key: str) -> str:
    clean = key.strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "*" * len(clean)
    return f"{clean[:6]}...{clean[-4:]}"


def normalize_base_url(url: str) -> str:
    return url.strip().rstrip("/")


async def get_llm_config(redis: Any) -> LlmRuntimeConfig:
    raw = await redis.get(AI_CONFIG_REDIS_KEY)
    if raw:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            data = json.loads(text)
            return LlmRuntimeConfig(
                base_url=normalize_base_url(str(data.get("base_url") or settings.llm_base_url)),
                api_key=str(data.get("api_key") or settings.llm_api_key),
                model=str(data.get("model") or settings.llm_model),
            )
        except (ValueError, TypeError):
            pass
    return LlmRuntimeConfig(
        base_url=normalize_base_url(settings.llm_base_url),
        api_key=settings.llm_api_key.strip(),
        model=settings.llm_model.strip() or "deepseek-chat",
    )


async def save_llm_config(redis: Any, payload: LlmConfigUpdateIn) -> LlmRuntimeConfig:
    existing = await get_llm_config(redis)
    next_key = existing.api_key
    if payload.api_key is not None and payload.api_key.strip():
        next_key = payload.api_key.strip()
    updated = LlmRuntimeConfig(
        base_url=normalize_base_url(payload.base_url),
        api_key=next_key,
        model=payload.model.strip(),
    )
    await redis.set(AI_CONFIG_REDIS_KEY, updated.model_dump_json())
    return updated


def to_config_out(cfg: LlmRuntimeConfig) -> LlmConfigOut:
    has_key = bool(cfg.api_key.strip())
    return LlmConfigOut(
        base_url=cfg.base_url,
        model=cfg.model,
        has_api_key=has_key,
        api_key_masked=mask_api_key(cfg.api_key),
        configured=bool(cfg.base_url and cfg.model and has_key),
    )


async def test_llm_connection(cfg: LlmRuntimeConfig) -> LlmTestOut:
    if not cfg.base_url or not cfg.model or not cfg.api_key:
        return LlmTestOut(ok=False, model=cfg.model, error="请先配置完整的 Base URL、Model 与 API Key")

    endpoint = f"{normalize_base_url(cfg.base_url)}/chat/completions"
    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {cfg.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": cfg.model,
                    "messages": [{"role": "user", "content": "请只回复 OK"}],
                    "max_tokens": 16,
                    "temperature": 0,
                },
            )
        elapsed_ms = max(1, int((time.perf_counter() - start) * 1000))
        if resp.status_code >= 400:
            detail = resp.text[:240]
            return LlmTestOut(
                ok=False,
                latency_ms=elapsed_ms,
                model=cfg.model,
                error=f"HTTP {resp.status_code}: {detail}",
            )
        body = resp.json()
        content = str(
            body.get("choices", [{}])[0].get("message", {}).get("content", "")
        ).strip()
        return LlmTestOut(ok=True, latency_ms=elapsed_ms, model=cfg.model, reply=content or "OK")
    except Exception as exc:  # noqa: BLE001
        return LlmTestOut(ok=False, model=cfg.model, error=str(exc))


async def _load_site_context(
    db: AsyncSession,
    redis: Any,
    site_id: int,
) -> tuple[ScadaSite | None, list[ScadaVariable], list[ScadaRule], dict[int, float]]:
    site = await db.get(ScadaSite, site_id)
    if site is None:
        return None, [], [], {}

    variables = list(
        (
            await db.execute(
                select(ScadaVariable)
                .join(ScadaModule, ScadaVariable.module_id == ScadaModule.id)
                .where(ScadaModule.site_id == site_id)
                .order_by(ScadaVariable.id)
            )
        )
        .scalars()
        .all()
    )
    var_ids = [v.id for v in variables]
    rules: list[ScadaRule] = []
    if var_ids:
        rules = list(
            (
                await db.execute(
                    select(ScadaRule)
                    .where(ScadaRule.variable_id.in_(var_ids), ScadaRule.state == 1)
                    .order_by(ScadaRule.id)
                )
            )
            .scalars()
            .all()
        )

    snapshot = await read_snapshot(redis, site_id, var_ids)
    live_values: dict[int, float] = {}
    for pt in snapshot:
        vid = pt.get("id")
        val = pt.get("v")
        if isinstance(vid, int) and isinstance(val, (int, float)):
            live_values[vid] = float(val)
    return site, variables, rules, live_values


async def build_site_inventory(
    db: AsyncSession,
    redis: Any,
    site_id: int,
) -> SiteInventoryOut | None:
    site, variables, rules, live_values = await _load_site_context(db, redis, site_id)
    if site is None:
        return None

    var_by_id = {v.id: v for v in variables}
    ledger_cols = [v for v in variables if v.local]
    scada_vars = [v for v in variables if not v.local]
    switch_vars = [v for v in scada_vars if v.type.upper() in {"B", "BOOL", "BOOLEAN"}]
    analog_vars = [v for v in scada_vars if v not in switch_vars]

    alert_points: list[InventoryAlertPoint] = []
    for r in rules:
        var = var_by_id.get(r.variable_id)
        if var is None:
            continue
        alert_points.append(
            InventoryAlertPoint(
                variable_id=var.id,
                variable_name=var.name,
                details=var.details or var.name,
                rule_name=r.name,
                alert_type=r.alert_type,
                alert_level=r.alert_level,
                threshold=r.threshold,
            )
        )

    cfg = await get_llm_config(redis)
    cfg_out = to_config_out(cfg)
    return SiteInventoryOut(
        site_id=site.id,
        site_name=site.name,
        total_variables=len(scada_vars),
        analog_count=len(analog_vars),
        switch_count=len(switch_vars),
        ledger_column_count=len(ledger_cols),
        live_point_count=len(live_values),
        alert_rule_count=len(alert_points),
        alert_points=alert_points[:20],
        llm_configured=cfg_out.configured,
        llm_model=cfg_out.model,
    )


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("LLM 返回内容不是 JSON 对象")
    return parsed


def _sanitize_card_config(
    raw_cfg: Any,
    card_type: str,
    live_val: float | None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    out: dict[str, Any] = {}
    if isinstance(cfg.get("unit"), str) and cfg["unit"].strip():
        out["unit"] = cfg["unit"].strip()[:16]
    precision = cfg.get("precision")
    if isinstance(precision, (int, float)):
        out["precision"] = max(0, min(4, int(precision)))
    else:
        out["precision"] = 2

    if card_type == "number":
        raw_min = cfg.get("min")
        raw_max = cfg.get("max")
        min_v = float(raw_min) if isinstance(raw_min, (int, float)) else 0.0
        max_v = float(raw_max) if isinstance(raw_max, (int, float)) else 100.0
        if max_v <= min_v:
            base = abs(live_val) if live_val is not None and live_val != 0 else 100.0
            min_v = 0.0
            max_v = round(max(base * 1.5, 10.0), 2)
        raw_smin = cfg.get("safeMin")
        raw_smax = cfg.get("safeMax")
        smin = float(raw_smin) if isinstance(raw_smin, (int, float)) else min_v + (max_v - min_v) * 0.15
        smax = float(raw_smax) if isinstance(raw_smax, (int, float)) else min_v + (max_v - min_v) * 0.75
        smin = max(min_v, min(smin, max_v))
        smax = max(smin, min(smax, max_v))
        out["min"] = round(min_v, 3)
        out["max"] = round(max_v, 3)
        out["safeMin"] = round(smin, 3)
        out["safeMax"] = round(smax, 3)
    elif card_type in {"line", "bar"}:
        ti = str(cfg.get("timeInterval") or "15min")
        out["timeInterval"] = ti if ti in {"5min", "15min", "1hour"} else "15min"
    return out


async def compose_dashboard(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    payload: AiComposeIn,
) -> AiComposeOut:
    cfg = await get_llm_config(redis)
    if not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError("AI 助手尚未配置 API Key，请先在「系统设置 → AI 助手配置」中完成配置")

    site, variables, rules, live_values = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")

    var_by_id = {v.id: v for v in variables}
    candidate_vars = [v for v in variables if not v.local][:120]
    if not candidate_vars:
        candidate_vars = variables[:120]

    rules_by_var: dict[int, list[dict[str, Any]]] = {}
    for r in rules:
        rules_by_var.setdefault(r.variable_id, []).append(
            {
                "name": r.name,
                "type": r.alert_type,
                "level": r.alert_level,
                "threshold": r.threshold,
            }
        )

    catalog = [
        {
            "id": v.id,
            "name": v.name,
            "details": v.details or "",
            "group": v.group or "",
            "type": v.type,
            "live": round(live_values[v.id], 3) if v.id in live_values else None,
            "alerts": rules_by_var.get(v.id, []),
        }
        for v in candidate_vars
    ]

    system_prompt = (
        "你是河图工业水务 SCADA 系统的 ISA-101 运营总览设计专家。\n"
        "你的职责是根据真实站点点位清单、实时读数、告警规则和用户意图，生成或优化【只读运营总览卡片方案】。\n"
        "严格遵守以下规则：\n"
        "1. 只能从提供的站点点位清单中选择真实存在的 variable_id，绝对禁止编造不存在的 ID。\n"
        "2. 卡片总数建议 4~8 张（最多 10 张），优先展示高价值模拟量标尺卡（card_type='number'）与 1~2 张核心趋势折线卡（card_type='line'），尽量少放零散开关卡。\n"
        "3. 对于 card_type='number'，config 必须包含 unit, precision, min, max, safeMin, safeMax（其中 safeMin/safeMax 是工艺目标区间，量程 min~max 必须合理覆盖当前 live 值及告警 threshold）。\n"
        "4. 每张卡片必须提供简明中文 title 和 1 句 reason（解释为什么选它以及量程/目标区间设定依据，不超过 40 字）。\n"
        "5. 必须且只能输出合法 JSON 对象，格式如下：\n"
        '{"reply": "一句中文总结本次方案思路", "cards": [{"variable_id": 1, "title": "总排口出水 COD", "card_type": "number", "reason": "已关联 50 mg/L 告警，量程设为 0~60", "config": {"unit": "mg/L", "precision": 1, "min": 0, "max": 60, "safeMin": 10, "safeMax": 35}}]}'
    )

    preset_text = PRESET_INSTRUCTIONS.get(payload.preset or "", "")
    user_intent = payload.prompt.strip() or preset_text or "请根据本站真实点位和告警规则，构建一套专业、精炼的 ISA-101 运营总览方案。"
    if preset_text and payload.prompt.strip():
        user_intent = f"{preset_text}\n用户补充要求：{payload.prompt.strip()}"

    context_block = json.dumps(
        {
            "site": {"id": site.id, "name": site.name},
            "current_cards": [c.model_dump() for c in payload.current_cards],
            "variables": catalog,
        },
        ensure_ascii=False,
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.append({"role": "user", "content": f"以下是当前站点真实上下文（JSON）：\n{context_block}"})
    for msg in payload.history[-6:]:
        messages.append({"role": msg.role, "content": msg.content})
    messages.append({"role": "user", "content": user_intent})

    endpoint = f"{normalize_base_url(cfg.base_url)}/chat/completions"
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg.model,
                "messages": messages,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
            },
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}")

    body = resp.json()
    raw_content = str(
        body.get("choices", [{}])[0].get("message", {}).get("content", "")
    )
    parsed = _extract_json_object(raw_content)

    raw_cards = parsed.get("cards")
    if not isinstance(raw_cards, list):
        raise ValueError("LLM 未返回有效的 cards 数组")

    warnings: list[str] = []
    proposed: list[ProposedCardOut] = []
    for idx, item in enumerate(raw_cards[:12]):
        if not isinstance(item, dict):
            continue
        vid = item.get("variable_id")
        if not isinstance(vid, int) or vid not in var_by_id:
            warnings.append(f"已自动过滤无效点位 ID: {vid}")
            continue
        var = var_by_id[vid]
        ctype = str(item.get("card_type") or "number")
        if ctype not in {"number", "switch", "line", "bar"}:
            ctype = "number"
        title = str(item.get("title") or var.details or var.name).strip()[:60]
        reason = str(item.get("reason") or "").strip()[:120]
        safe_cfg = _sanitize_card_config(item.get("config"), ctype, live_values.get(vid))
        proposed.append(
            ProposedCardOut(
                variable_id=var.id,
                variable_name=var.name,
                title=title,
                card_type=ctype,
                config=safe_cfg,
                position=idx,
                reason=reason,
            )
        )

    if not proposed:
        raise ValueError("AI 未能匹配到当前站点的有效点位，请补充更具体的需求后重试")

    reply = str(parsed.get("reply") or f"已为你生成包含 {len(proposed)} 张卡片的 ISA-101 总览方案。").strip()
    return AiComposeOut(reply=reply, cards=proposed, warnings=warnings)


# ─────────────────────────────────────────────────────────────
# 数据分析页 AI 能力：自然语言查数配图 / 曲线归因诊断 / 巡检报告生成
# ─────────────────────────────────────────────────────────────


class AnalyticsAiQueryIn(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)


class AnalyticsAiQueryOut(BaseModel):
    variable_ids: list[int]
    time_range: str = "24h"
    step: int = 300
    view_mode: str = "dual"
    summary: str = ""


class AnalyticsSeriesFactIn(BaseModel):
    variable_id: int
    variable_name: str
    unit: str = ""
    is_manual: bool = False
    avg: float | None = None
    min: float | None = None
    max: float | None = None
    latest: float | None = None
    sample_count: int = 0
    exceed_count: int = 0
    exceed_rate: float = 0.0
    min_time: str = ""
    max_time: str = ""


class AnalyticsAiDiagnoseIn(BaseModel):
    prompt: str = Field(default="", max_length=1000)
    window_label: str = Field(default="", max_length=120)
    range_label: str = Field(default="近 24h", max_length=120)
    series_facts: list[AnalyticsSeriesFactIn] = Field(default_factory=list)
    history: list[ChatMessageIn] = Field(default_factory=list)


class AnalyticsAiDiagnoseOut(BaseModel):
    summary: str
    findings: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class AnalyticsReportSectionsIn(BaseModel):
    kpi: bool = True
    anomaly: bool = True
    ledger: bool = True
    advice: bool = True


class AnalyticsAiReportIn(BaseModel):
    template: str = Field(default="shift", pattern="^(shift|weekly|incident)$")
    format: str = Field(default="wechat", pattern="^(wechat|markdown)$")
    sections: AnalyticsReportSectionsIn = Field(default_factory=AnalyticsReportSectionsIn)
    range_label: str = Field(default="近 24h", max_length=120)
    step_label: str = Field(default="5m", max_length=32)
    series_facts: list[AnalyticsSeriesFactIn] = Field(default_factory=list)
    ledger_summary: dict[str, Any] = Field(default_factory=dict)


class AnalyticsAiReportOut(BaseModel):
    report: str


async def _call_llm_json(
    cfg: LlmRuntimeConfig,
    messages: list[dict[str, str]],
    timeout: float = 40.0,
) -> dict[str, Any]:
    endpoint = f"{normalize_base_url(cfg.base_url)}/chat/completions"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg.model,
                "messages": messages,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
            },
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}")
    body = resp.json()
    raw_content = str(body.get("choices", [{}])[0].get("message", {}).get("content", ""))
    return _extract_json_object(raw_content)


def _extract_var_unit(var: ScadaVariable) -> str:
    meta = var.meta if isinstance(var.meta, dict) else {}
    unit = meta.get("unit")
    return str(unit).strip() if isinstance(unit, str) else ""


async def ai_query_analytics(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    payload: AnalyticsAiQueryIn,
) -> AnalyticsAiQueryOut:
    cfg = await get_llm_config(redis)
    if not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError("AI 助手尚未配置 API Key，请先在「系统设置 → AI 助手配置」中完成配置")

    site, variables, rules, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")

    var_by_id = {v.id: v for v in variables}
    catalog = [
        {
            "id": v.id,
            "name": v.name,
            "details": v.details or "",
            "group": v.group or "",
            "unit": _extract_var_unit(v),
            "manual": bool(v.local),
        }
        for v in variables[:150]
    ]
    alert_ids = [r.variable_id for r in rules]

    system_prompt = (
        "你是河图工业水务 SCADA 数据分析系统的自然语言查数助手。\n"
        "根据用户的中文查询需求与站点真实点位清单，挑选最匹配的 1~6 个点位 ID、合适的时间范围、步长和视图模式。\n"
        "严格规则：\n"
        "1. variable_ids 只能从清单中真实存在的 id 里选，绝对禁止编造。\n"
        "2. time_range 只能是 '1h'、'6h'、'24h'、'7d' 之一。\n"
        "3. step 只能是 15、60、300、900、3600 之一（24h 默认 300，7d 默认 3600，1h 默认 60）。\n"
        "4. view_mode 只能是 'dual'（1~2种量纲）、'stacked'（3种以上量纲分图堆叠）或 'normalized'（用户明确要求看相关性/归一化波动）。\n"
        "5. 必须仅输出合法 JSON："
        '{"variable_ids": [1, 2], "time_range": "24h", "step": 300, "view_mode": "dual", "summary": "一句中文说明匹配了哪些点位"}'
    )
    context_json = json.dumps(
        {"site_name": site.name, "alert_variable_ids": alert_ids, "variables": catalog},
        ensure_ascii=False,
    )
    parsed = await _call_llm_json(
        cfg,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"站点点位清单：\n{context_json}\n\n用户需求：{payload.prompt.strip()}"},
        ],
    )

    raw_ids = parsed.get("variable_ids")
    valid_ids: list[int] = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, int) and item in var_by_id and item not in valid_ids:
                valid_ids.append(item)
            if len(valid_ids) >= 6:
                break
    if not valid_ids:
        raise ValueError("未能从当前站点匹配到相关监测点位，请尝试描述更具体的指标名称")

    time_range = str(parsed.get("time_range") or "24h")
    if time_range not in {"1h", "6h", "24h", "7d"}:
        time_range = "24h"

    raw_step = parsed.get("step")
    step = int(raw_step) if isinstance(raw_step, int) and raw_step in {15, 60, 300, 900, 3600} else (
        3600 if time_range == "7d" else 60 if time_range == "1h" else 300
    )

    distinct_units = {_extract_var_unit(var_by_id[vid]) or var_by_id[vid].name for vid in valid_ids}
    view_mode = str(parsed.get("view_mode") or ("stacked" if len(distinct_units) >= 3 else "dual"))
    if view_mode not in {"dual", "normalized", "stacked"}:
        view_mode = "stacked" if len(distinct_units) >= 3 else "dual"

    matched_names = "、".join((var_by_id[vid].details or var_by_id[vid].name) for vid in valid_ids[:4])
    summary = str(parsed.get("summary") or f"已为你匹配：{matched_names}（{time_range}）").strip()[:140]
    return AnalyticsAiQueryOut(
        variable_ids=valid_ids,
        time_range=time_range,
        step=step,
        view_mode=view_mode,
        summary=summary,
    )


async def ai_diagnose_analytics(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    payload: AnalyticsAiDiagnoseIn,
) -> AnalyticsAiDiagnoseOut:
    cfg = await get_llm_config(redis)
    if not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError("AI 助手尚未配置 API Key，请先在「系统设置 → AI 助手配置」中完成配置")

    site, _, rules, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")
    if not payload.series_facts:
        raise ValueError("当前没有可供诊断的曲线数据，请先选择变量查询")

    var_ids = {f.variable_id for f in payload.series_facts}
    matched_rules = [
        {"variable_id": r.variable_id, "name": r.name, "type": r.alert_type, "threshold": r.threshold}
        for r in rules
        if r.variable_id in var_ids
    ]

    system_prompt = (
        "你是养殖尾水处理工艺与 SCADA 时序数据诊断专家。\n"
        "严格基于提供的实测统计数据（series_facts）与告警规则进行客观分析，所有数字必须直接引用输入数据，严禁编造未出现的数值或传感器。\n"
        "严禁输出学术统计学黑话（如 Pearson r），用运维人员一眼能懂的工艺语言表达。\n"
        "必须仅输出合法 JSON："
        '{"summary": "一句话核心诊断结论", "findings": ["发现1（引用真实数值与时刻）", "发现2"], "suggestions": ["现场排查建议1", "现场排查建议2"]}'
    )
    fact_json = json.dumps(
        {
            "site_name": site.name,
            "range_label": payload.range_label,
            "window_label": payload.window_label,
            "series_facts": [f.model_dump() for f in payload.series_facts],
            "alert_rules": matched_rules,
        },
        ensure_ascii=False,
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"以下是本次实测曲线统计数据：\n{fact_json}"},
    ]
    for msg in payload.history[-6:]:
        messages.append({"role": msg.role, "content": msg.content})
    user_q = payload.prompt.strip() or (
        f"请重点分析 {payload.window_label} 时段的指标波动原因并给出养殖尾水工艺排查建议。"
        if payload.window_label
        else "请综合解读当前各指标的运行趋势、异常超标情况，并给出实用的现场排查建议。"
    )
    messages.append({"role": "user", "content": user_q})

    parsed = await _call_llm_json(cfg, messages)
    summary = str(parsed.get("summary") or "已完成当前时段曲线诊断。").strip()
    findings = [str(x).strip() for x in parsed.get("findings", []) if str(x).strip()][:5] if isinstance(parsed.get("findings"), list) else []
    suggestions = [str(x).strip() for x in parsed.get("suggestions", []) if str(x).strip()][:5] if isinstance(parsed.get("suggestions"), list) else []
    return AnalyticsAiDiagnoseOut(summary=summary, findings=findings, suggestions=suggestions)


async def ai_generate_analytics_report(
    db: AsyncSession,
    redis: Any,
    site_id: int,
    payload: AnalyticsAiReportIn,
) -> AnalyticsAiReportOut:
    cfg = await get_llm_config(redis)
    if not cfg.api_key or not cfg.base_url or not cfg.model:
        raise ValueError("AI 助手尚未配置 API Key，请先在「系统设置 → AI 助手配置」中完成配置")

    site, _, _, _ = await _load_site_context(db, redis, site_id)
    if site is None:
        raise LookupError("站点不存在")
    if not payload.series_facts:
        raise ValueError("当前没有曲线统计数据，请先选择变量查询后再生成报告")

    tpl_labels = {"shift": "交接班运行简报", "weekly": "周度运营复盘报告", "incident": "异常波动专报"}
    fmt_instruction = (
        "输出适合直接发微信/钉钉工作群的精简纯文本（不要使用 Markdown 星号或井号，使用【】和分点符号）。"
        if payload.format == "wechat"
        else "输出排版清晰的正式 Markdown 文档。"
    )
    system_prompt = (
        f"你是养殖尾水处理厂运行简报撰写助手。请根据提供的实测统计数据生成【{tpl_labels.get(payload.template, '运行简报')}】。\n"
        f"{fmt_instruction}\n"
        "严格规则：\n"
        "1. 报告中出现的所有数值必须 100% 原样取自输入的 series_facts 与 ledger_summary，绝对禁止估算或编造任何数值。\n"
        "2. 仅包含 sections 中为 true 的板块，为 false 的板块不要输出。\n"
        '3. 必须仅输出合法 JSON：{"report": "完整报告正文"}'
    )
    fact_json = json.dumps(
        {
            "site_name": site.name,
            "range_label": payload.range_label,
            "step_label": payload.step_label,
            "sections": payload.sections.model_dump(),
            "series_facts": [f.model_dump() for f in payload.series_facts],
            "ledger_summary": payload.ledger_summary,
        },
        ensure_ascii=False,
    )
    parsed = await _call_llm_json(
        cfg,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请依据以下实测数据生成报告：\n{fact_json}"},
        ],
    )
    report = str(parsed.get("report") or "").strip()
    if not report:
        raise ValueError("AI 未返回有效报告内容，请重试")
    return AnalyticsAiReportOut(report=report)
