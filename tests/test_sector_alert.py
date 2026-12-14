"""섹터 급변동 알림(sector_alert.py) 단위 테스트. 네이버 접속 없이 고정 자료로 돌린다.

    python -m pytest tests -q
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sector_alert as sa  # noqa: E402

KST = timezone(timedelta(hours=9))
T = datetime(2026, 12, 14, 9, 37, tzinfo=KST)   # 월요일 장중


def sec(name, rate, total=60, rise=None, fall=None, no=1):
    rise = rise if rise is not None else (int(total * 0.75) if rate > 0 else 5)
    fall = fall if fall is not None else (5 if rate > 0 else int(total * 0.75))
    return {"no": no, "name": name, "total": total, "rate": rate, "rise": rise, "fall": fall}


def test_level_needs_breadth_and_excess_over_market():
    sectors = [sec("생물공학", 5.86, total=62, rise=44, fall=9),       # 71% 상승, 시장보다 +3.4%p → 잡힘
               sec("화학", 4.5, total=100, rise=50, fall=40),           # 같은 방향 50% → 안 잡힘
               sec("전기제품", 4.2, total=60, rise=50, fall=5),         # 시장보다 +1.7%p → 안 잡힘
               sec("전기유틸리티", 5.4, total=4, rise=4, fall=0)]       # 종목 4개 → 안 잡힘
    hits = sa.detect(sectors, [], 2.48, set(), T)
    assert [h["name"] for h in hits] == ["생물공학"]
    assert "시장보다" in hits[0]["trigger"]


def test_jump_in_five_minutes():
    hist = [(T - timedelta(minutes=5), {"조선": 0.4})]
    hits = sa.detect([sec("조선", 2.3)], hist, 0.2, set(), T)
    assert hits and "5분 사이 +1.90%p" in hits[0]["trigger"]
    # 4~7분 전 기록이 없으면 급변으로 보지 않는다
    assert sa.detect([sec("조선", 2.3)], [(T - timedelta(minutes=2), {"조선": 0.4})], 0.2, set(), T) == []


def test_falling_sector_is_caught():
    hits = sa.detect([sec("해운사", -5.0, total=20, rise=1, fall=17)], [], -0.3, set(), T)
    assert hits and hits[0]["rate"] < 0


def test_same_sector_only_once_a_day(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    assert sa.detect([sec("생물공학", 6.0)], [], 2.0, {"생물공학"}, T) == []
    sa.save_state("20261214", {"생물공학"})
    assert sa.load_state("20261214") == {"생물공학"}
    assert sa.load_state("20261215") == set()   # 다음 날은 다시 보낼 수 있다


def test_cutoff_skips_weekend():
    assert sa.since_cutoff(T) == datetime(2026, 12, 11, 15, 30, tzinfo=KST)        # 월 → 금 15:30
    assert sa.since_cutoff(T + timedelta(days=1)) == datetime(2026, 12, 14, 15, 30, tzinfo=KST)


def test_leaders_by_trading_value():
    stocks = [{"code": "1", "name": "A", "chg": 20.0, "tv": 300}, {"code": "2", "name": "B", "chg": 13.0, "tv": 9000},
              {"code": "3", "name": "C", "chg": 4.0, "tv": 16000}, {"code": "4", "name": "D", "chg": 1.0, "tv": 99999},
              {"code": "5", "name": "E", "chg": -3.0, "tv": 5000}]
    assert [s["name"] for s in sa.pick_leaders(stocks, True)] == ["C", "B", "A"]


@pytest.fixture
def fake_naver(monkeypatch):
    stocks = [{"code": "298380", "name": "에이비엘바이오", "chg": 10.3, "tv": 7208},
              {"code": "087010", "name": "펩트론", "chg": 13.5, "tv": 9468}]
    news = {"298380": [{"t": "에이비엘바이오 \"ABL103 병용 임상서 ORR 75%\"", "o": "머니투데이", "dt": "202612140907", "b": ""},
                       {"t": "코스피 2% 반등 출발", "o": "뉴스1", "dt": "202612140921", "b": ""}],
            "087010": [{"t": "1년에 52번 맞던 비만약 주사 12번으로", "o": "중앙일보", "dt": "202612131554", "b": ""}]}
    monkeypatch.setattr(sa, "fetch_stocks", lambda no: stocks)
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: news[code])
    monkeypatch.setattr(sa, "stock_disclosures", lambda code, cutoff: [])
    monkeypatch.setattr(sa, "main_news", lambda cutoff: [])


MKT_UP = {"KOSPI": {"price": "5,148.26", "rate": 1.78}, "KOSDAQ": {"price": "730.10", "rate": 3.18}, "avg": 2.48}


def test_explain_and_message(fake_naver):
    s = {**sec("생물공학", 5.86, total=62, rise=44, fall=9), "breadth": 0.71, "trigger": "시장보다 +3.38%p"}
    e = sa.explain(s, [s, sec("소프트웨어", 7.8)], MKT_UP, T)
    assert e["market_wide"] and e["specific"]
    assert e["verdict"].startswith("시장 전체 반등에 업종 재료")
    assert e["peers"] == ["소프트웨어"]
    assert [a["t"] for a in e["market_heads"]] == ["코스피 2% 반등 출발"]   # 시황 기사는 업종 재료가 아니라 시장 흐름 칸으로
    text = sa.message(e, MKT_UP, T)
    assert "[섹터 급변동] 생물공학 강세 (09:37)" in text
    assert "에이비엘바이오: 에이비엘바이오 \"ABL103" in text and "12/13 15:54" in text
    assert "출처: 네이버 증권" in text and len(text) < 4096   # 텔레그램 한 통


def test_verdict_market_only(fake_naver, monkeypatch):
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: [])
    s = {**sec("화학", 4.5), "breadth": 0.75, "trigger": "x"}
    e = sa.explain(s, [s], MKT_UP, T)
    assert e["verdict"].startswith("업종만의 뚜렷한 재료는 아직 안 보임")


def test_tick_sends_once_and_records(tmp_path, monkeypatch, fake_naver):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("생물공학", 5.86, total=62, rise=44, fall=9)])
    sent = []
    monkeypatch.setattr(sa, "telegram", lambda text: sent.append(text) or True)
    sa._hist.clear()
    sa._last["min"] = ""
    assert sa.tick(T) == ["생물공학"]
    assert sa.tick(T + timedelta(minutes=1)) == []          # 같은 날 다시 안 보냄
    assert len(sent) == 1
    assert sa.tick(datetime(2026, 12, 14, 15, 40, tzinfo=KST)) == []   # 장 끝난 뒤
    assert sa.tick(datetime(2026, 12, 13, 10, 0, tzinfo=KST)) == []    # 일요일
