"""多渠道告警异步派发引擎（邮件 SMTP / 企业微信群机器人 / 飞书群机器人）。

- 渠道配置与投递日志持久化在 Redis（零数据库迁移风险，密钥脱敏不回显）
- 支持按站点、告警级别、恢复通知与冷却防重（Cooldown）路由
- 所有外部网络投递均异步执行并带严格超时，绝不阻塞实时采集与 WS 推送
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import smtplib
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

CHANNELS_HASH_KEY = "v2:alerts:channels"
DELIVERY_LOGS_KEY = "v2:alerts:delivery_logs"
MAX_DELIVERY_LOGS = 100

ChannelType = Literal["email", "wecom", "feishu"]


class AlertChannelConfigIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    channel_type: ChannelType
    enabled: bool = True
    site_ids: list[int] = Field(default_factory=list)
    levels: list[str] = Field(default_factory=lambda: ["warning", "critical"])
    notify_resolved: bool = True
    cooldown_minutes: int = Field(default=15, ge=0, le=1440)
    # Email (SMTP)
    smtp_host: str = ""
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_use_ssl: bool = True
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_name: str = "河图 SCADA 告警中心"
    email_recipients: list[str] = Field(default_factory=list)
    # WeCom / Feishu Webhook
    webhook_url: str = ""
    webhook_secret: str = ""
    mention_all_on_critical: bool = False
    mention_mobiles: list[str] = Field(default_factory=list)


class AlertChannelOut(BaseModel):
    id: str
    name: str
    channel_type: ChannelType
    enabled: bool
    site_ids: list[int]
    levels: list[str]
    notify_resolved: bool
    cooldown_minutes: int
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_use_ssl: bool = True
    smtp_username: str = ""
    has_smtp_password: bool = False
    smtp_from_name: str = "河图 SCADA 告警中心"
    email_recipients: list[str] = Field(default_factory=list)
    webhook_url_masked: str = ""
    has_webhook_url: bool = False
    has_webhook_secret: bool = False
    mention_all_on_critical: bool = False
    mention_mobiles: list[str] = Field(default_factory=list)
    updated_at: str = ""


class AlertDeliveryLogOut(BaseModel):
    id: str
    channel_id: str
    channel_name: str
    channel_type: str
    site_id: int
    site_name: str
    alert_title: str
    alert_status: str
    level: str
    ok: bool
    error: str = ""
    created_at: str


@dataclass(frozen=True)
class AlertEventPayload:
    fingerprint: str
    site_id: int
    site_name: str
    status: str  # "firing" | "resolved"
    level: str  # "warning" | "critical"
    title: str
    content: str
    variable_name: str
    occurred_at: str


def _mask_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    if len(clean) <= 28:
        return clean[:8] + "****"
    return f"{clean[:24]}…{clean[-6:]}"


def _to_channel_out(raw: dict[str, Any]) -> AlertChannelOut:
    return AlertChannelOut(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        channel_type=raw.get("channel_type", "email"),
        enabled=bool(raw.get("enabled", True)),
        site_ids=[int(x) for x in raw.get("site_ids", []) if str(x).isdigit()],
        levels=[str(x).lower() for x in raw.get("levels", ["warning", "critical"])],
        notify_resolved=bool(raw.get("notify_resolved", True)),
        cooldown_minutes=int(raw.get("cooldown_minutes", 15)),
        smtp_host=str(raw.get("smtp_host") or ""),
        smtp_port=int(raw.get("smtp_port") or 465),
        smtp_use_ssl=bool(raw.get("smtp_use_ssl", True)),
        smtp_username=str(raw.get("smtp_username") or ""),
        has_smtp_password=bool(str(raw.get("smtp_password") or "").strip()),
        smtp_from_name=str(raw.get("smtp_from_name") or "河图 SCADA 告警中心"),
        email_recipients=[str(x).strip() for x in raw.get("email_recipients", []) if str(x).strip()],
        webhook_url_masked=_mask_url(str(raw.get("webhook_url") or "")),
        has_webhook_url=bool(str(raw.get("webhook_url") or "").strip()),
        has_webhook_secret=bool(str(raw.get("webhook_secret") or "").strip()),
        mention_all_on_critical=bool(raw.get("mention_all_on_critical", False)),
        mention_mobiles=[str(x).strip() for x in raw.get("mention_mobiles", []) if str(x).strip()],
        updated_at=str(raw.get("updated_at") or ""),
    )


async def list_channels(redis: Any) -> list[AlertChannelOut]:
    raw_map: dict[str, str] = await redis.hgetall(CHANNELS_HASH_KEY)
    items: list[dict[str, Any]] = []
    for raw_val in raw_map.values():
        try:
            items.append(json.loads(raw_val))
        except json.JSONDecodeError:
            continue
    items.sort(key=lambda x: str(x.get("created_at") or x.get("id") or ""))
    return [_to_channel_out(item) for item in items]


async def get_channel_raw(redis: Any, channel_id: str) -> dict[str, Any] | None:
    raw = await redis.hget(CHANNELS_HASH_KEY, channel_id)
    if not raw:
        return None
    return json.loads(raw)


async def upsert_channel(
    redis: Any,
    payload: AlertChannelConfigIn,
    channel_id: str | None = None,
) -> AlertChannelOut:
    existing = await get_channel_raw(redis, channel_id) if channel_id else None
    cid = channel_id or f"ch_{uuid.uuid4().hex[:10]}"
    now_iso = datetime.now(UTC).isoformat()

    # 留空密码/Webhook/Secret 时保留旧值，防止编辑表单误清空
    smtp_password = payload.smtp_password.strip() or (
        str(existing.get("smtp_password") or "") if existing else ""
    )
    webhook_url = payload.webhook_url.strip() or (
        str(existing.get("webhook_url") or "") if existing else ""
    )
    webhook_secret = payload.webhook_secret.strip() or (
        str(existing.get("webhook_secret") or "") if existing else ""
    )

    doc: dict[str, Any] = {
        "id": cid,
        "name": payload.name.strip(),
        "channel_type": payload.channel_type,
        "enabled": payload.enabled,
        "site_ids": sorted({int(s) for s in payload.site_ids if int(s) > 0}),
        "levels": sorted({lv.lower().strip() for lv in payload.levels if lv.strip()})
        or ["warning", "critical"],
        "notify_resolved": payload.notify_resolved,
        "cooldown_minutes": payload.cooldown_minutes,
        "smtp_host": payload.smtp_host.strip(),
        "smtp_port": payload.smtp_port,
        "smtp_use_ssl": payload.smtp_use_ssl,
        "smtp_username": payload.smtp_username.strip(),
        "smtp_password": smtp_password,
        "smtp_from_name": payload.smtp_from_name.strip() or "河图 SCADA 告警中心",
        "email_recipients": [r.strip() for r in payload.email_recipients if r.strip()],
        "webhook_url": webhook_url,
        "webhook_secret": webhook_secret,
        "mention_all_on_critical": payload.mention_all_on_critical,
        "mention_mobiles": [m.strip() for m in payload.mention_mobiles if m.strip()],
        "created_at": str(existing.get("created_at") or now_iso) if existing else now_iso,
        "updated_at": now_iso,
    }
    await redis.hset(CHANNELS_HASH_KEY, cid, json.dumps(doc, ensure_ascii=False))
    return _to_channel_out(doc)


async def delete_channel(redis: Any, channel_id: str) -> bool:
    removed = await redis.hdel(CHANNELS_HASH_KEY, channel_id)
    return bool(removed)


async def list_delivery_logs(redis: Any, limit: int = 50) -> list[AlertDeliveryLogOut]:
    raw_list: list[str] = await redis.lrange(DELIVERY_LOGS_KEY, 0, max(0, limit - 1))
    out: list[AlertDeliveryLogOut] = []
    for raw in raw_list:
        try:
            out.append(AlertDeliveryLogOut(**json.loads(raw)))
        except Exception:
            continue
    return out


async def _record_delivery_log(
    redis: Any,
    channel: dict[str, Any],
    event: AlertEventPayload,
    ok: bool,
    error: str = "",
) -> None:
    entry = AlertDeliveryLogOut(
        id=uuid.uuid4().hex[:12],
        channel_id=str(channel.get("id") or ""),
        channel_name=str(channel.get("name") or ""),
        channel_type=str(channel.get("channel_type") or ""),
        site_id=event.site_id,
        site_name=event.site_name,
        alert_title=event.title,
        alert_status=event.status,
        level=event.level,
        ok=ok,
        error=error[:240],
        created_at=datetime.now(UTC).isoformat(),
    )
    await redis.lpush(DELIVERY_LOGS_KEY, entry.model_dump_json())
    await redis.ltrim(DELIVERY_LOGS_KEY, 0, MAX_DELIVERY_LOGS - 1)


def _level_label(level: str) -> str:
    low = (level or "").lower()
    if low in {"critical", "error"}:
        return "严重告警"
    return "一般警告"


def _send_email_sync(channel: dict[str, Any], event: AlertEventPayload) -> None:
    host = str(channel.get("smtp_host") or "").strip()
    port = int(channel.get("smtp_port") or 465)
    use_ssl = bool(channel.get("smtp_use_ssl", True))
    username = str(channel.get("smtp_username") or "").strip()
    password = str(channel.get("smtp_password") or "").strip()
    from_name = str(channel.get("smtp_from_name") or "河图 SCADA 告警中心").strip()
    recipients = [str(r).strip() for r in channel.get("email_recipients", []) if str(r).strip()]

    if not host or not username or not password or not recipients:
        raise ValueError("邮件通道配置不完整（需填写 SMTP 地址、账号、授权码及至少一个收件人）")

    is_resolved = event.status == "resolved"
    is_crit = event.level.lower() in {"critical", "error"}
    status_tag = "已恢复" if is_resolved else _level_label(event.level)
    banner_color = "#10b981" if is_resolved else ("#dc2626" if is_crit else "#d97706")
    subject = f"[{status_tag}] {event.site_name} · {event.title}"

    html = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 560px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
      <div style="background: {banner_color}; color: #ffffff; padding: 14px 18px; font-weight: 700; font-size: 15px;">
        河图 SCADA · {status_tag}
      </div>
      <div style="padding: 16px 18px; font-size: 13px; color: #1e293b; line-height: 1.7;">
        <p style="margin: 0 0 8px;"><strong>站点：</strong>{event.site_name}</p>
        <p style="margin: 0 0 8px;"><strong>告警规则：</strong>{event.title}</p>
        <p style="margin: 0 0 8px;"><strong>监测点位：</strong>{event.variable_name or '--'}</p>
        <p style="margin: 0 0 8px;"><strong>详情说明：</strong>{event.content}</p>
        <p style="margin: 0; color: #64748b; font-size: 12px;">时间：{event.occurred_at}</p>
      </div>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg["From"] = formataddr((Header(from_name, "utf-8").encode(), username))
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html, "html", "utf-8"))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=10) as server:
            server.login(username, password)
            server.sendmail(username, recipients, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(username, password)
            server.sendmail(username, recipients, msg.as_string())


async def _send_wecom(channel: dict[str, Any], event: AlertEventPayload) -> None:
    url = str(channel.get("webhook_url") or "").strip()
    if not url:
        raise ValueError("企业微信群机器人 Webhook 地址未配置")

    is_resolved = event.status == "resolved"
    is_crit = event.level.lower() in {"critical", "error"}
    status_tag = "✅ 告警已恢复" if is_resolved else (
        "🚨 严重告警" if is_crit else "⚠️ 一般警告"
    )
    color = "info" if is_resolved else ("warning" if not is_crit else "warning")
    md_content = (
        f"### <font color=\"{color}\">{status_tag}</font> · {event.site_name}\n"
        f"> **规则**：{event.title}\n"
        f"> **点位**：{event.variable_name or '--'}\n"
        f"> **详情**：{event.content}\n"
        f"> **时间**：{event.occurred_at}"
    )

    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
        resp = await client.post(url, json={"msgtype": "markdown", "markdown": {"content": md_content}})
        resp.raise_for_status()
        body = resp.json()
        if int(body.get("errcode", 0)) != 0:
            raise RuntimeError(f"企微返回错误: {body.get('errmsg', body)}")

        # 严重告警触发时按配置 @指定人 / @所有人（企微 markdown 不支持 @，需补发轻量 text）
        if not is_resolved and is_crit:
            mobiles = [str(m).strip() for m in channel.get("mention_mobiles", []) if str(m).strip()]
            if bool(channel.get("mention_all_on_critical", False)):
                mobiles.append("@all")
            if mobiles:
                await client.post(
                    url,
                    json={
                        "msgtype": "text",
                        "text": {
                            "content": f"【严重告警提醒】{event.site_name} - {event.title}，请尽快处理。",
                            "mentioned_mobile_list": mobiles,
                        },
                    },
                )


def _feishu_sign(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


async def _send_feishu(channel: dict[str, Any], event: AlertEventPayload) -> None:
    url = str(channel.get("webhook_url") or "").strip()
    if not url:
        raise ValueError("飞书群机器人 Webhook 地址未配置")

    is_resolved = event.status == "resolved"
    is_crit = event.level.lower() in {"critical", "error"}
    template = "green" if is_resolved else ("red" if is_crit else "orange")
    title_text = (
        f"✅ 已恢复 · {event.site_name}"
        if is_resolved
        else f"{'🚨 严重告警' if is_crit else '⚠️ 一般警告'} · {event.site_name}"
    )
    at_line = (
        "\n<at id=all></at>"
        if (not is_resolved and is_crit and bool(channel.get("mention_all_on_critical", False)))
        else ""
    )

    body: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title_text},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**规则**：{event.title}\n"
                            f"**点位**：{event.variable_name or '--'}\n"
                            f"**详情**：{event.content}\n"
                            f"**时间**：{event.occurred_at}{at_line}"
                        ),
                    },
                }
            ],
        },
    }

    secret = str(channel.get("webhook_secret") or "").strip()
    if secret:
        ts = str(int(time.time()))
        body["timestamp"] = ts
        body["sign"] = _feishu_sign(ts, secret)

    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
        resp = await client.post(url, json=body)
        resp.raise_for_status()
        res = resp.json()
        code = res.get("code", res.get("StatusCode", 0))
        if int(code) != 0:
            raise RuntimeError(f"飞书返回错误: {res.get('msg', res)}")


async def send_to_channel(channel: dict[str, Any], event: AlertEventPayload) -> None:
    ctype = str(channel.get("channel_type") or "")
    if ctype == "email":
        await asyncio.to_thread(_send_email_sync, channel, event)
    elif ctype == "wecom":
        await _send_wecom(channel, event)
    elif ctype == "feishu":
        await _send_feishu(channel, event)
    else:
        raise ValueError(f"不支持的告警渠道类型: {ctype}")


async def test_channel_draft(
    redis: Any,
    payload: AlertChannelConfigIn,
    channel_id: str | None = None,
) -> tuple[bool, str]:
    """在保存前直接测试表单草稿的连通性（编辑态留空密钥时自动沿用已保存值）。"""
    existing = await get_channel_raw(redis, channel_id) if channel_id else None
    merged: dict[str, Any] = payload.model_dump()
    if existing:
        if not merged.get("smtp_password"):
            merged["smtp_password"] = existing.get("smtp_password", "")
        if not merged.get("webhook_url"):
            merged["webhook_url"] = existing.get("webhook_url", "")
        if not merged.get("webhook_secret"):
            merged["webhook_secret"] = existing.get("webhook_secret", "")
    merged["id"] = channel_id or "draft"

    event = AlertEventPayload(
        fingerprint=f"test-draft-{int(time.time())}",
        site_id=0,
        site_name="河图测试站点",
        status="firing",
        level="warning",
        title="告警渠道连通性测试",
        content="这是一条来自河图 SCADA 告警中心的测试消息，收到即代表渠道配置正常。",
        variable_name="TEST_PING",
        occurred_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )
    try:
        await send_to_channel(merged, event)
        return True, "连通性测试成功，测试消息已送达"
    except Exception as exc:
        return False, str(exc)


async def test_channel_delivery(redis: Any, channel_id: str) -> tuple[bool, str]:
    channel = await get_channel_raw(redis, channel_id)
    if channel is None:
        raise LookupError("告警渠道不存在")
    event = AlertEventPayload(
        fingerprint=f"test-{channel_id}",
        site_id=0,
        site_name="河图测试站点",
        status="firing",
        level="warning",
        title="告警渠道连通性测试",
        content="这是一条来自河图 SCADA 告警中心的测试消息，收到即代表渠道配置正常。",
        variable_name="TEST_PING",
        occurred_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )
    try:
        await send_to_channel(channel, event)
        await _record_delivery_log(redis, channel, event, ok=True)
        return True, "测试消息发送成功"
    except Exception as exc:
        err_msg = str(exc)
        await _record_delivery_log(redis, channel, event, ok=False, error=err_msg)
        return False, err_msg


async def dispatch_alert_notifications(redis: Any, event: AlertEventPayload) -> int:
    """将告警事件异步派发到所有匹配的已启用渠道（含冷却防重）"""
    raw_map: dict[str, str] = await redis.hgetall(CHANNELS_HASH_KEY)
    if not raw_map:
        return 0

    sent_count = 0
    ev_level = (event.level or "warning").lower()
    if ev_level == "error":
        ev_level = "critical"

    for raw_val in raw_map.values():
        try:
            ch = json.loads(raw_val)
        except json.JSONDecodeError:
            continue
        if not bool(ch.get("enabled", True)):
            continue
        site_ids = [int(x) for x in ch.get("site_ids", []) if str(x).isdigit()]
        if site_ids and event.site_id not in site_ids:
            continue
        if event.status == "resolved":
            if not bool(ch.get("notify_resolved", True)):
                continue
        else:
            levels = {str(x).lower() for x in ch.get("levels", ["warning", "critical"])}
            if levels and ev_level not in levels:
                continue
            cooldown_min = int(ch.get("cooldown_minutes", 15))
            if cooldown_min > 0:
                cd_key = f"v2:alerts:cooldown:{ch['id']}:{event.fingerprint}"
                acquired = await redis.set(cd_key, "1", ex=cooldown_min * 60, nx=True)
                if not acquired:
                    continue

        try:
            await send_to_channel(ch, event)
            await _record_delivery_log(redis, ch, event, ok=True)
            sent_count += 1
        except Exception as exc:
            logger.warning("Alert channel %s delivery failed: %s", ch.get("id"), exc)
            await _record_delivery_log(redis, ch, event, ok=False, error=str(exc))

    return sent_count
