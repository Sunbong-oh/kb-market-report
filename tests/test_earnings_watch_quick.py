"""earnings_watch: 홈페이지 ⚡ 실적 감지가 이미 알린 미국 회사는 텔레그램을 다시 보내지 않는다 (2026-12-18)."""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import earnings_watch as ew  # noqa: E402

NOW = datetime(2026, 12, 18, 8, 14, tzinfo=ew.KST)


def setup_function():
    ew._quick.clear()
    ew._quick["items"] = [{"key": "20261218-마이크론", "sym": "MU", "first_iso": "2026-12-18T06:05:00+09:00"},
                          {"key": "20261215-오라클", "sym": "ORCL", "first_iso": "2026-12-15T06:05:00+09:00"}]


def test_already_announced_us_company_is_skipped():
    assert ew.quick_announced({"kr": False, "sym": "MU"}, NOW)


def test_other_or_old_or_domestic_still_sends():
    assert not ew.quick_announced({"kr": False, "sym": "NVDA"}, NOW)
    assert not ew.quick_announced({"kr": False, "sym": "ORCL"}, NOW)      # 36시간 넘게 지난 감지
    assert not ew.quick_announced({"kr": False, "sym": None}, NOW)        # 도쿄일렉트론처럼 미국 심볼 없음
    assert not ew.quick_announced({"kr": True, "sym": None}, NOW)


def test_unreadable_list_sends():
    ew._quick["items"] = []
    assert not ew.quick_announced({"kr": False, "sym": "MU"}, NOW)
