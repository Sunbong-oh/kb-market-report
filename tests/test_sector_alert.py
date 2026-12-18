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


class FakeTelegram:
    """보낸 메시지를 message_id 별로 기억한다. direct=False 면 GitHub 서버가 대신 보낸 것처럼 id 없이."""

    def __init__(self, direct=True):
        self.direct, self.msgs, self.sends, self.edits, self.relayed = direct, {}, [], [], []

    def post(self, text, relay=True):
        if not self.direct:
            if relay:
                self.relayed.append(text)
            return None
        self.sends.append(text)
        mid = len(self.sends)
        self.msgs[mid] = text
        return mid

    def edit(self, mid, text):
        self.edits.append(mid)
        self.msgs[mid] = text
        return True


@pytest.fixture
def tg(monkeypatch):
    f = FakeTelegram()
    monkeypatch.setattr(sa, "post", f.post)
    monkeypatch.setattr(sa, "edit", f.edit)
    return f


MKT_UP = {"KOSPI": {"price": "5,148.26", "rate": 1.78}, "KOSDAQ": {"price": "730.10", "rate": 3.18}, "avg": 2.48}


def test_explain_and_message(fake_naver):
    s = {**sec("생물공학", 5.86, total=62, rise=44, fall=9), "breadth": 0.71, "trigger": "시장보다 +3.38%p"}
    e = sa.explain(s, [s, sec("소프트웨어", 7.8)], MKT_UP, T)
    assert e["market_wide"] and e["specific"]
    assert e["verdict"].startswith("시장 전체 반등에 업종 재료")
    assert e["peers"] == ["소프트웨어"]
    assert [a["t"] for a in e["market_heads"]] == ["코스피 2% 반등 출발"]   # 시황 기사는 업종 재료가 아니라 시장 흐름 칸으로
    text = sa.message(e, MKT_UP, T)
    assert text.startswith("🚨 [섹터 급변동] 생물공학 급등 (09:37)")
    assert "에이비엘바이오: 에이비엘바이오 \"ABL103" in text and "12/13 15:54" in text
    assert "출처: 네이버 증권" in text and len(text) < 4096   # 텔레그램 한 통


def test_verdict_market_only(fake_naver, monkeypatch):
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: [])
    s = {**sec("화학", 4.5), "breadth": 0.75, "trigger": "x"}
    e = sa.explain(s, [s], MKT_UP, T)
    assert e["verdict"].startswith("업종만의 뚜렷한 재료는 아직 안 보임")


def test_tick_sends_one_message_and_records(tmp_path, monkeypatch, fake_naver, tg):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("생물공학", 5.86, total=62, rise=44, fall=9)])
    sa._hist.clear(); sa._pending.clear()
    sa._last["min"] = ""
    assert sa.tick(T) == ["생물공학"]
    assert sa.tick(T + timedelta(minutes=1)) == []          # 같은 날 다시 안 보냄
    assert len(tg.sends) == 1                               # 텔레그램은 한 통
    assert tg.sends[0].startswith("🚨 [섹터 급변동] 생물공학 급등 (09:37)") and "이유 찾는 중" in tg.sends[0]
    assert tg.edits == [1]                                  # 이유는 같은 메시지에 고쳐 써 넣음
    assert tg.msgs[1].startswith("🚨 [섹터 급변동] 생물공학 급등 (09:37)") and "■ 판단" in tg.msgs[1]
    assert "이유 찾는 중" not in tg.msgs[1]
    assert sa.tick(datetime(2026, 12, 14, 15, 40, tzinfo=KST)) == []   # 장 끝난 뒤
    assert sa.tick(datetime(2026, 12, 13, 10, 0, tzinfo=KST)) == []    # 일요일


def test_alert_goes_out_before_reason_search(tmp_path, monkeypatch, fake_naver):
    """이유 찾기가 실패하거나 느려도 1단계 알림은 먼저 나간다."""
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("생물공학", 5.86, total=62, rise=44, fall=9)])
    log = []
    monkeypatch.setattr(sa, "post", lambda text, relay=True: log.append(("send", text.splitlines()[0])) or 7)
    monkeypatch.setattr(sa, "edit", lambda mid, text: log.append(("edit", mid)) or True)

    def slow_explain(*a, **k):
        log.append(("explain", ""))
        raise TimeoutError("naver")
    monkeypatch.setattr(sa, "explain", slow_explain)
    sa._hist.clear(); sa._pending.clear(); sa._last["min"] = ""
    assert sa.tick(T) == ["생물공학"]
    assert log[0][0] == "send" and log[0][1].startswith("🚨") and log[1] == ("explain", "")
    assert len(log) == 2                                    # 이유가 없으니 고쳐 쓰지 않음
    assert len(sa._pending) == 1 and sa._pending[0]["msg"] == 7   # 이유는 10분 뒤 다시 찾아 같은 메시지에


def test_recheck_adds_reason_to_same_message(tmp_path, monkeypatch, fake_naver, tg):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("조선", 4.6, total=30, rise=25, fall=2)])
    news = {"298380": [], "087010": []}
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: news[code])
    monkeypatch.setattr(sa, "main_news", lambda cutoff: [])
    sa._hist.clear(); sa._pending.clear(); sa._last["min"] = ""
    sa.tick(T)
    assert len(tg.sends) == 1 and "10분·20분 뒤" in tg.msgs[1] and "이 메시지에 덧붙입니다" in tg.msgs[1]
    sa.tick(T + timedelta(minutes=5))                       # 아직 다시 볼 때가 아님
    assert tg.edits == [1]
    news["087010"] = [{"t": "펩트론, 美 빅파마와 1조 기술이전", "o": "연합뉴스", "dt": "202612140945", "b": ""},
                      {"t": "펩트론 기술수출 기대", "o": "뉴스1", "dt": "202612140946", "b": ""}]
    news["298380"] = [{"t": "에이비엘바이오도 기술수출 협상", "o": "머니투데이", "dt": "202612140946", "b": ""}]
    sa.tick(T + timedelta(minutes=10))
    assert len(tg.sends) == 1 and tg.edits == [1, 1]        # 새 메시지 없이 같은 메시지에 덧붙임
    assert tg.msgs[1].startswith("🚨 [섹터 급변동] 조선 급등 (09:37)") and "(이유 09:47에 덧붙임)" in tg.msgs[1]
    assert "기술이전" in tg.msgs[1] and not sa._pending


def test_recheck_gives_up_after_last_try(tmp_path, monkeypatch, fake_naver, tg):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("조선", 4.6, total=30, rise=25, fall=2)])
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: [])
    sa._hist.clear(); sa._pending.clear(); sa._last["min"] = ""
    for m in (0, 10, 20, 30):
        sa.tick(T + timedelta(minutes=m))
    assert len(tg.sends) == 1 and tg.edits == [1, 1]
    assert "20분 동안 업종만의 기사·공시를 못 찾았습니다" in tg.msgs[1] and "다시 찾아" not in tg.msgs[1]
    assert not sa._pending


def test_blocked_direct_send_relays_one_combined_message(tmp_path, monkeypatch, fake_naver):
    """직접 보내기가 막히면 고쳐 쓸 수 없으니, 이유까지 찾은 뒤 알림+이유 한 통만 대신 보낸다 (다시 찾기 없음)."""
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("조선", 4.6, total=30, rise=25, fall=2)])
    monkeypatch.setattr(sa, "stock_news", lambda code, cutoff: [])
    f = FakeTelegram(direct=False)
    monkeypatch.setattr(sa, "post", f.post)
    monkeypatch.setattr(sa, "edit", f.edit)
    monkeypatch.setattr(sa, "_relay", lambda text: f.relayed.append(text) or True)
    sa._hist.clear(); sa._pending.clear(); sa._last["min"] = ""
    for m in (0, 10, 20, 30):
        sa.tick(T + timedelta(minutes=m))
    assert len(f.relayed) == 1 and not f.sends and not f.edits and not sa._pending
    assert f.relayed[0].startswith("🚨 [섹터 급변동] 조선 급등 (09:37)") and "■ 판단" in f.relayed[0]
    assert "다시 찾아" not in f.relayed[0]


def test_edit_failure_falls_back_to_one_new_message(tmp_path, monkeypatch, fake_naver):
    monkeypatch.setattr(sa, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(sa, "fetch_market", lambda: {**MKT_UP, "open": True})
    monkeypatch.setattr(sa, "fetch_sectors", lambda: [sec("생물공학", 5.86, total=62, rise=44, fall=9)])
    f = FakeTelegram()
    monkeypatch.setattr(sa, "post", f.post)
    monkeypatch.setattr(sa, "edit", lambda mid, text: False)
    sa._hist.clear(); sa._pending.clear(); sa._last["min"] = ""
    sa.tick(T)
    assert len(f.sends) == 2 and "■ 판단" in f.sends[1]
