"""多渠道告警通知引擎单元测试（配置脱敏、路由过滤、冷却防重、投递日志）。"""

from unittest.mock import AsyncMock, patch

import pytest

from app.domains.alerts.notifier import (
    AlertChannelConfigIn,
    AlertEventPayload,
    delete_channel,
    dispatch_alert_notifications,
    get_channel_raw,
    list_channels,
    list_delivery_logs,
    upsert_channel,
)
from app.domains.alerts.notifier import (
    test_channel_delivery as run_channel_delivery_test,
)
from app.domains.alerts.notifier import (
    test_channel_draft as run_channel_draft_test,
)


class FakeRedis:
    """轻量异步内存 Redis Stub，覆盖 notifier 使用的 hash / list / string 接口。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> int:
        bucket = self.hashes.setdefault(key, {})
        is_new = 0 if field in bucket else 1
        bucket[field] = value
        return is_new

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hdel(self, key: str, field: str) -> int:
        bucket = self.hashes.get(key, {})
        if field in bucket:
            del bucket[field]
            return 1
        return 0

    async def lpush(self, key: str, value: str) -> int:
        arr = self.lists.setdefault(key, [])
        arr.insert(0, value)
        return len(arr)

    async def ltrim(self, key: str, start: int, stop: int) -> bool:
        arr = self.lists.get(key, [])
        self.lists[key] = arr[start : stop + 1]
        return True

    async def lrange(self, key: str, start: int, stop: int) -> list[str]:
        arr = self.lists.get(key, [])
        return arr[start : stop + 1]

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        _ = ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True


def _sample_event(
    *,
    fingerprint: str = "fp-1",
    site_id: int = 1,
    status: str = "firing",
    level: str = "critical",
) -> AlertEventPayload:
    return AlertEventPayload(
        fingerprint=fingerprint,
        site_id=site_id,
        site_name="奉化测试站",
        status=status,
        level=level,
        title="一级好氧池 DO 超限",
        content="当前溶解氧 0.4 mg/L，低于下限 1.5 mg/L",
        variable_name="一级好氧池 DO",
        occurred_at="2026-12-14 12:00:00 UTC",
    )


@pytest.mark.unit
async def test_channel_crud_masks_and_preserves_secrets() -> None:
    redis = FakeRedis()

    created = await upsert_channel(
        redis,
        AlertChannelConfigIn(
            name="运维邮件组",
            channel_type="email",
            smtp_host="smtp.qiye.aliyun.com",
            smtp_port=465,
            smtp_use_ssl=True,
            smtp_username="alert@xinhong.tech",
            smtp_password="super-secret-password",
            email_recipients=["ops@xinhong.tech"],
        ),
    )
    assert created.has_smtp_password is True
    assert not hasattr(created, "smtp_password")

    # 编辑时留空密码应保留原授权码
    updated = await upsert_channel(
        redis,
        AlertChannelConfigIn(
            name="运维邮件组-改名",
            channel_type="email",
            smtp_host="smtp.qiye.aliyun.com",
            smtp_port=465,
            smtp_use_ssl=True,
            smtp_username="alert@xinhong.tech",
            smtp_password="",
            email_recipients=["ops@xinhong.tech", "mgr@xinhong.tech"],
        ),
        channel_id=created.id,
    )
    assert updated.name == "运维邮件组-改名"
    assert updated.has_smtp_password is True
    raw = await get_channel_raw(redis, created.id)
    assert raw is not None
    assert raw["smtp_password"] == "super-secret-password"

    listed = await list_channels(redis)
    assert len(listed) == 1
    assert await delete_channel(redis, created.id) is True
    assert await list_channels(redis) == []


@pytest.mark.unit
async def test_dispatch_routing_cooldown_and_delivery_logs() -> None:
    redis = FakeRedis()

    await upsert_channel(
        redis,
        AlertChannelConfigIn(
            name="站1严重告警飞书群",
            channel_type="feishu",
            site_ids=[1],
            levels=["critical"],
            notify_resolved=False,
            cooldown_minutes=15,
            webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-key",
            webhook_secret="sec-123",
            mention_all_on_critical=True,
        ),
    )

    send_mock = AsyncMock(return_value=None)
    with patch("app.domains.alerts.notifier._send_feishu", send_mock):
        # 站点不匹配 -> 不发送
        sent = await dispatch_alert_notifications(redis, _sample_event(site_id=2, level="critical"))
        assert sent == 0
        assert send_mock.await_count == 0

        # 级别不匹配 -> 不发送
        sent = await dispatch_alert_notifications(redis, _sample_event(site_id=1, level="warning"))
        assert sent == 0
        assert send_mock.await_count == 0

        # 命中路由 -> 发送 1 次并记录日志
        sent = await dispatch_alert_notifications(redis, _sample_event(site_id=1, level="critical"))
        assert sent == 1
        assert send_mock.await_count == 1

        # 冷却期内同 fingerprint -> 跳过，不重复发送
        sent_dup = await dispatch_alert_notifications(
            redis, _sample_event(site_id=1, level="critical")
        )
        assert sent_dup == 0
        assert send_mock.await_count == 1

        # notify_resolved=False -> 恢复事件跳过
        sent_res = await dispatch_alert_notifications(
            redis, _sample_event(site_id=1, level="critical", status="resolved")
        )
        assert sent_res == 0
        assert send_mock.await_count == 1

    stored_logs = await list_delivery_logs(redis, limit=10)
    assert len(stored_logs) == 1
    assert stored_logs[0].channel_name == "站1严重告警飞书群"


@pytest.mark.unit
async def test_send_test_notification_records_error() -> None:
    redis = FakeRedis()
    ch = await upsert_channel(
        redis,
        AlertChannelConfigIn(
            name="企微测试群",
            channel_type="wecom",
            webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo",
        ),
    )

    failing_mock = AsyncMock(side_effect=RuntimeError("mock network timeout"))
    with patch("app.domains.alerts.notifier._send_wecom", failing_mock):
        ok, msg = await run_channel_delivery_test(redis, ch.id)

    assert ok is False
    assert "mock network timeout" in msg
    stored_logs = await list_delivery_logs(redis, limit=5)
    assert len(stored_logs) == 1
    assert stored_logs[0].ok is False


@pytest.mark.unit
async def test_draft_connectivity_reuses_saved_secret() -> None:
    redis = FakeRedis()
    ch = await upsert_channel(
        redis,
        AlertChannelConfigIn(
            name="企微群",
            channel_type="wecom",
            webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=origin-key",
        ),
    )

    captured_url: list[str] = []

    async def fake_wecom(channel: dict[str, object], _event: AlertEventPayload) -> None:
        captured_url.append(str(channel.get("webhook_url", "")))

    with patch("app.domains.alerts.notifier._send_wecom", side_effect=fake_wecom):
        ok, msg = await run_channel_draft_test(
            redis,
            AlertChannelConfigIn(
                name="企微群-编辑中",
                channel_type="wecom",
                webhook_url="",
            ),
            channel_id=ch.id,
        )

    assert ok is True
    assert "成功" in msg
    assert captured_url == ["https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=origin-key"]
