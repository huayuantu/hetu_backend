"""运行台账多时刻排序与老数据 shift 兼容单元测试。"""

import pytest

from app.domains.ledger.router import _shift_sort_minutes


@pytest.mark.unit
def test_shift_sort_minutes_handles_legacy_and_hhmm() -> None:
    assert _shift_sort_minutes("day") == 8 * 60
    assert _shift_sort_minutes("daily") == 12 * 60
    assert _shift_sort_minutes("night") == 20 * 60
    assert _shift_sort_minutes("00:00") == 0
    assert _shift_sort_minutes("08:15") == 8 * 60 + 15
    assert _shift_sort_minutes("14:35") == 14 * 60 + 35
    assert _shift_sort_minutes("23:59") == 23 * 60 + 59
    # 异常值安全回退中午 12:00
    assert _shift_sort_minutes("invalid") == 12 * 60
