import pytest

from app.collector.drivers import DataSourceConfig, TagConfig, driver_registry
from app.collector.drivers.http_driver import HttpProtocolDriver
from app.collector.drivers.mqtt_driver import MqttProtocolDriver
from app.collector.drivers.utils import (
    coerce_and_scale,
    extract_json_path,
    mqtt_topic_matches,
    render_command_template,
    split_mqtt_address,
)
from app.domains.scada.uploads_router import _sign_oss_put


def test_driver_registry_exposes_all_implemented_protocols() -> None:
    protos = {p.protocol: p for p in driver_registry.list_protocols()}
    assert "grm" in protos and protos["grm"].implemented is True
    assert "mqtt" in protos and protos["mqtt"].implemented is True and protos["mqtt"].mode == "push"
    assert (
        "http" in protos
        and protos["http"].implemented is True
        and protos["http"].mode == "polling"
    )
    assert driver_registry.infer_protocol("mqtt://broker:1883") == "mqtt"
    assert driver_registry.infer_protocol("http://www.yunplc.com:7080") == "grm"
    assert driver_registry.infer_protocol("https://api.example.com/telemetry", "http") == "http"


def test_oss_signature_format() -> None:
    sig = _sign_oss_put(
        access_key_id="LTAI_TEST",
        access_key_secret="SECRET_TEST",
        bucket="hetu-scada",
        object_key="scada/backgrounds/demo.png",
        content_type="image/png",
        date_header="Thu, 03 Dec 2026 07:00:00 GMT",
    )
    assert sig.startswith("OSS LTAI_TEST:")
    assert len(sig.split(":", 1)[1]) > 10


def test_json_path_and_scaling_utils() -> None:
    payload = {
        "data": {
            "sensors": [
                {"do": 6.45, "ph": "7.2"},
                {"temp": 22.5},
            ],
            "pump_on": True,
        }
    }
    assert extract_json_path(payload, "$.data.sensors[0].do") == 6.45
    assert extract_json_path(payload, "data.sensors[1].temp") == 22.5
    assert extract_json_path(payload, "$.data.missing") is None
    assert coerce_and_scale(True) == 1.0
    assert coerce_and_scale("7.2", {"scale": 10, "offset": -2}) == pytest.approx(70.0)


def test_command_template_and_mqtt_topic_matching() -> None:
    rendered = render_command_template(
        '{"cmd":"{{name}}","val":{{value}},"ts":{{ts}}}',
        value=1.0,
        name="pump_1",
        ts=1700000000,
    )
    assert rendered == '{"cmd":"pump_1","val":1,"ts":1700000000}'

    assert mqtt_topic_matches("factory/+/telemetry", "factory/site10/telemetry") is True
    assert mqtt_topic_matches("factory/site10/#", "factory/site10/a/b") is True
    assert mqtt_topic_matches("factory/site10/telemetry", "factory/site11/telemetry") is False

    assert split_mqtt_address("factory/site10/telemetry::$.do", "DO_1") == (
        "factory/site10/telemetry",
        "$.do",
    )
    assert split_mqtt_address("$.ph", "PH_1") == ("#", "$.ph")


def test_mqtt_parse_message_to_points() -> None:
    source = DataSourceConfig(
        site_id=10,
        module_id=99,
        name="MQTT-Test",
        protocol="mqtt",
        module_number="",
        module_secret="",
        module_url="mqtt://127.0.0.1:1883",
    )
    driver = MqttProtocolDriver(source=source)
    tags = [
        TagConfig(
            variable_id=101,
            name="DO_1",
            address="factory/site10/telemetry::$.metrics.do",
            meta={"scale": 0.1, "offset": 0.5},
        ),
        TagConfig(
            variable_id=102,
            name="OTHER",
            address="factory/site11/telemetry::$.metrics.do",
        ),
    ]
    pts = driver.parse_message_to_points(
        "factory/site10/telemetry",
        b'{"metrics": {"do": 80}}',
        tags,
        now_ts=1700000000,
    )
    assert len(pts) == 1
    assert pts[0].id == 101
    assert pts[0].v == pytest.approx(8.5)
    assert pts[0].ts == 1700000000


@pytest.mark.asyncio
async def test_mqtt_and_http_write_require_explicit_command_config() -> None:
    mqtt_driver = MqttProtocolDriver(
        DataSourceConfig(
            site_id=10,
            module_id=99,
            name="MQTT-RO",
            protocol="mqtt",
            module_number="",
            module_secret="",
            module_url="mqtt://127.0.0.1:1883",
        )
    )
    http_driver = HttpProtocolDriver(
        DataSourceConfig(
            site_id=10,
            module_id=100,
            name="HTTP-RO",
            protocol="http",
            module_number="",
            module_secret="",
            module_url="https://api.example.com/telemetry",
        )
    )
    ro_tag = TagConfig(variable_id=201, name="PUMP_1", address="$.pump", rw=True, meta={})
    with pytest.raises(PermissionError):
        await mqtt_driver.write_tag(ro_tag, 1.0)
    with pytest.raises(PermissionError):
        await http_driver.write_tag(ro_tag, 1.0)
