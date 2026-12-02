"""Alertmanager Webhook 通知接收与去重逻辑测试。"""

import json

from django.test import RequestFactory, TestCase

from apps.scada.models import Notify
from apps.scada.view.alert import ack_notify, create_notify, get_activated_notifies


class AlertNotifyWebhookTest(TestCase):
    """测试 create_notify 对 firing / repeat / ack / resolved 的处理逻辑。"""

    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.fingerprint = "abc1234567890"

    def _build_payload(
        self,
        status: str,
        starts_at: str,
        ends_at: str = "0001-01-01T00:00:00Z",
        severity: str = "warning",
    ) -> dict:
        return {
            "alerts": [
                {
                    "status": status,
                    "fingerprint": self.fingerprint,
                    "startsAt": starts_at,
                    "endsAt": ends_at,
                    "labels": {
                        "alertname": "溶氧偏低",
                        "severity": severity,
                        "module_number": "1001",
                        "variable_name": "DO",
                    },
                    "annotations": {
                        "site_id": "1",
                        "module_id": "2",
                        "variable_id": "3",
                        "rule_id": "4",
                        "value": "2.1",
                    },
                }
            ]
        }

    def _post_webhook(self, payload: dict) -> str:
        request = self.factory.post(
            "/api/scada/alert/notify",
            data=json.dumps(payload),
            content_type="application/json",
        )
        return create_notify(request)

    def test_repeat_firing_does_not_duplicate_when_unacked(self) -> None:
        """同一告警持续未确认时，Alertmanager 重发不应重复插库。"""
        payload = self._build_payload("firing", "2026-12-01T10:00:00Z")

        self._post_webhook(payload)
        self._post_webhook(payload)
        self._post_webhook(payload)

        self.assertEqual(Notify.objects.filter(external_id=self.fingerprint).count(), 1)
        notify = Notify.objects.get(external_id=self.fingerprint)
        self.assertFalse(notify.ack)
        self.assertTrue(notify.title.endswith("触发警告"))

    def test_repeat_firing_does_not_reactivate_when_acked(self) -> None:
        """用户已读后，同一告警重发不应再次激活或插库。"""
        payload = self._build_payload("firing", "2026-12-01T10:00:00Z")
        self._post_webhook(payload)
        notify = Notify.objects.get(external_id=self.fingerprint)

        ack_notify(self.factory.patch("/"), site_id=1, notify_id=notify.id)
        self._post_webhook(payload)

        notifies = Notify.objects.filter(external_id=self.fingerprint)
        self.assertEqual(notifies.count(), 1)
        self.assertTrue(notifies.first().ack)  # type: ignore[union-attr]

    def test_resolved_acks_firing_and_deduplicates_repeat_resolved(self) -> None:
        """收到 resolved 后自动将未读触发警告置为已读，且重复 resolved 不重复插库。"""
        self._post_webhook(self._build_payload("firing", "2026-12-01T10:00:00Z"))
        resolved_payload = self._build_payload(
            "resolved",
            starts_at="2026-12-01T10:00:00Z",
            ends_at="2026-12-01T10:15:00Z",
        )

        self._post_webhook(resolved_payload)
        self._post_webhook(resolved_payload)

        firing_records = Notify.objects.filter(
            external_id=self.fingerprint, title__endswith="触发警告"
        )
        resolved_records = Notify.objects.filter(
            external_id=self.fingerprint, title__endswith="解除警告"
        )
        self.assertEqual(firing_records.count(), 1)
        self.assertTrue(firing_records.first().ack)  # type: ignore[union-attr]
        self.assertEqual(resolved_records.count(), 1)
        self.assertEqual(resolved_records.first().level, "info")  # type: ignore[union-attr]

    def test_new_firing_after_resolved_creates_new_alert(self) -> None:
        """告警解除后再次触发新的 firing（startsAt 更新），应正常创建新告警。"""
        self._post_webhook(self._build_payload("firing", "2026-12-01T10:00:00Z"))
        self._post_webhook(
            self._build_payload(
                "resolved",
                starts_at="2026-12-01T10:00:00Z",
                ends_at="2026-12-01T10:15:00Z",
            )
        )
        self._post_webhook(self._build_payload("firing", "2026-12-01T11:00:00Z"))

        firing_records = Notify.objects.filter(
            external_id=self.fingerprint, title__endswith="触发警告"
        ).order_by("notified_at")
        self.assertEqual(firing_records.count(), 2)
        self.assertTrue(firing_records[0].ack)
        self.assertFalse(firing_records[1].ack)

    def test_acked_alert_stays_in_activated_until_resolved(self) -> None:
        """用户点击已处理后，若未收到 resolved，告警仍处于激活列表且 ack=True；收到 resolved 后才退出激活。"""
        self._post_webhook(self._build_payload("firing", "2026-12-01T10:00:00Z"))
        notify = Notify.objects.get(external_id=self.fingerprint)

        # 点击已处理
        ack_notify(self.factory.patch("/"), site_id=1, notify_id=notify.id)

        # 未解除前：仍在激活列表中，且 ack=True
        resp = get_activated_notifies(self.factory.get("/"), site_id=1)
        activated = list(resp.data)
        self.assertEqual(len(activated), 1)
        self.assertEqual(activated[0].id, notify.id)
        self.assertTrue(activated[0].ack)

        # 收到 resolved 后：退出激活列表
        self._post_webhook(
            self._build_payload(
                "resolved",
                starts_at="2026-12-01T10:00:00Z",
                ends_at="2026-12-01T10:20:00Z",
            )
        )
        resp_after_resolved = get_activated_notifies(self.factory.get("/"), site_id=1)
        self.assertEqual(len(list(resp_after_resolved.data)), 0)

        # 问题再次发生（新 startsAt）：重新进入激活列表且 ack=False
        self._post_webhook(self._build_payload("firing", "2026-12-01T11:00:00Z"))
        resp_refired = get_activated_notifies(self.factory.get("/"), site_id=1)
        refired = list(resp_refired.data)
        self.assertEqual(len(refired), 1)
        self.assertFalse(refired[0].ack)
        self.assertNotEqual(refired[0].id, notify.id)
