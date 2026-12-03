from app.collector.rule_evaluator import (
    RealtimeRuleEvaluator,
    RuleSpec,
    check_condition,
    parse_duration_seconds,
)


def test_parse_duration_and_conditions() -> None:
    assert parse_duration_seconds("0s") == 0.0
    assert parse_duration_seconds("30s") == 30.0
    assert parse_duration_seconds("2m") == 120.0
    assert parse_duration_seconds("1h") == 3600.0

    assert check_condition(5.2, "gt", 5.0) is True
    assert check_condition(5.2, "hight_limit", 5.0) is True
    assert check_condition(1.2, "lt", 1.5) is True
    assert check_condition(1.2, "low_limit", 1.5) is True
    assert check_condition(5.0, "gt", 5.0) is False


def test_realtime_evaluator_debounce_and_resolve() -> None:
    ev = RealtimeRuleEvaluator()
    rule = RuleSpec(
        id=10,
        site_id=10,
        variable_id=1897,
        variable_name="ATZ_0002",
        name="DO偏高",
        description="",
        alert_type="gt",
        alert_level="critical",
        threshold=2.0,
        state=1,
        duration="10s",
    )

    # t=100: 首次超限，未满 10s 不触发
    assert ev.evaluate(10, [rule], {1897: 3.5}, now_ts=100.0) == []

    # t=105: 仍未满 10s
    assert ev.evaluate(10, [rule], {1897: 3.6}, now_ts=105.0) == []

    # t=110: 满 10s，触发 firing
    fired = ev.evaluate(10, [rule], {1897: 3.7}, now_ts=110.0)
    assert len(fired) == 1
    assert fired[0].status == "firing"
    assert fired[0].fingerprint == "rule-10"

    # t=115: 持续超限不重复触发
    assert ev.evaluate(10, [rule], {1897: 3.8}, now_ts=115.0) == []

    # t=120: 数值恢复，自动 resolved
    resolved = ev.evaluate(10, [rule], {1897: 1.5}, now_ts=120.0)
    assert len(resolved) == 1
    assert resolved[0].status == "resolved"


def test_realtime_evaluator_resolves_when_rule_disabled() -> None:
    ev = RealtimeRuleEvaluator()
    active_rule = RuleSpec(
        id=20,
        site_id=10,
        variable_id=1895,
        variable_name="LTZ_0001",
        name="液位过高",
        description="",
        alert_type="gt",
        alert_level="warning",
        threshold=1.0,
        state=1,
        duration="0s",
    )
    fired = ev.evaluate(10, [active_rule], {1895: 4.0}, now_ts=200.0)
    assert len(fired) == 1 and fired[0].status == "firing"

    disabled_rule = RuleSpec(**{**active_rule.__dict__, "state": 0})
    resolved = ev.evaluate(10, [disabled_rule], {1895: 4.0}, now_ts=205.0)
    assert len(resolved) == 1 and resolved[0].status == "resolved"
