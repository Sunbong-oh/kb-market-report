"""주간 주도주 점검(leader_screen.py) 단위 테스트. 네트워크 없이 고정 자료로 돌린다.

    python -m pytest tests -q
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import leader_screen as ls  # noqa: E402


def dates(n: int) -> list[str]:
    return [f"w{i:03d}" for i in range(n)]


def test_delta_matches_report_numbers():
    # 안랩: 333 → 425 → 588 (억원), SK하이닉스: 472,063 → 2,847,750 → 4,630,844
    ahn = {2024: 277, 2025: 333, 2026: 425, 2027: 588}
    assert round(ls.delta(ahn, 2027), 1) == 10.7
    skh = {2024: 234673, 2025: 472063, 2026: 2847750, 2027: 4630844}
    assert round(ls.delta(skh, 2027), 1) == -440.6
    gen = {2024: 98, 2025: 70, 2026: 122, 2027: 152}
    assert round(ls.delta(gen, 2027), 1) == -49.7


def test_delta_none_when_prior_loss():
    op = {2025: -10, 2026: 20, 2027: 40}
    assert ls.growth(op, 2026) is None
    assert ls.delta(op, 2027) is None
    assert ls.turn(op, 2026) is True


def test_signals_bull_and_streak():
    close = [100.0] * 60 + [100 + 3 * i for i in range(1, 21)]   # 60주 횡보 뒤 20주 상승
    s = ls.signals(dates(len(close)), close)
    assert s["bull"] and s["bull_weeks"] >= 1 and not s["dc413"]
    assert s["bull_start"] is not None


def test_signals_dead_cross_after_peak():
    close = [100.0] * 40 + [100 + 10 * i for i in range(1, 31)] + [400 - 30 * i for i in range(1, 9)]
    s = ls.signals(dates(len(close)), close)
    assert not s["bull"]
    assert s["below4"] and s["dc413"]


def test_signals_too_short():
    assert ls.signals(dates(30), [1.0] * 30) is None


def base_sig(**kw):
    s = {"dc426": False, "dc413": False, "below4": False, "bull_weeks": 10}
    s.update(kw)
    return s


def test_stage_ladder():
    # 원자료(PDF) 기준만: 4-26 DC 확정 > 4-13 DC 경고 > 델타 음전환·정배열 2년 > 정상. 4주선 이탈은 단계가 아니다.
    assert ls.stage(base_sig(dc426=True, dc413=True, below4=True), 5)[0] == 3
    assert ls.stage(base_sig(dc413=True, below4=True), 5)[0] == 2
    assert ls.stage(base_sig(below4=True), 5)[0] == -1
    assert ls.stage(base_sig(), -1)[0] == 1
    assert ls.stage(base_sig(bull_weeks=104), 5)[0] == 1
    assert ls.stage(base_sig(bull_weeks=60), 5)[0] == -1
    assert ls.stage(base_sig(), 5)[0] == -1


def test_grade():
    top = {"rank": 3}
    out = {"rank": 25}
    assert ls.grade({"d_next": 10, "srank": top}, 2026) == "후보"
    assert ls.grade({"d_next": 10, "srank": out}, 2026) == "섹터 대기"
    assert ls.grade({"d_next": 10, "srank": None}, 2026) == "섹터 대기"
    assert ls.grade({"d_next": -5, "srank": top}, 2026) == "델타 경고"
    assert ls.grade({"d_next": None, "srank": top}, 2026) == "실적 미확인"
    # 업종은 Top 10 밖이어도 테마(예: 보안주(정보))가 Top 10 이면 후보
    assert ls.grade({"d_next": 10, "srank": out, "trank": {"rank": 2}}, 2026) == "후보"
    assert ls.grade({"d_next": 10, "srank": out, "trank": {"rank": 30}}, 2026) == "섹터 대기"


def test_theme_ranks():
    def row(ths, r):
        return {"themes": ths, "sig": {"ret52": r, "bull": r > 50}}
    rows = [row(["보안"], 200 + i) for i in range(5)] + [row(["철강"], -10 + i) for i in range(5)] + [row(["소수"], 999)]
    tr = ls.theme_ranks(rows)
    assert tr["보안"]["rank"] == 1 and tr["철강"]["rank"] == 2 and "소수" not in tr
    assert ls.best_theme({"themes": ["철강", "보안"]}, tr)["theme"] == "보안"


def test_sector_ranks_median_order():
    def row(sec, r):
        return {"sector": sec, "sig": {"ret52": r, "bull": r > 50}}
    rows = [row("A", x) for x in (10, 20, 30, 40)] + [row("B", x) for x in (60, 70, 80, 90)] + [row("C", 99)]
    rk = ls.sector_ranks(rows)
    assert rk["B"]["rank"] == 1 and rk["A"]["rank"] == 2
    assert "C" not in rk                      # 종목 수 부족
    assert rk["B"]["bull"] == 4


def test_is_partial_weekday():
    import leader_screen as ls
    assert ls.is_partial("20261216") is True    # 수요일 주봉 = 진행 중
    assert ls.is_partial("20261218") is False   # 지난 금요일 = 확정


def test_wise_breaker_keeps_fnguide_cache(monkeypatch):
    import datetime as dt
    calls = []

    def boom(code):
        calls.append(code)
        raise TimeoutError("timed out")

    monkeypatch.setattr(ls, "consensus_wise", boom)
    monkeypatch.setattr(ls, "consensus_naver", lambda code: {2025: 1.0, 2026: 2.0})
    monkeypatch.setattr(ls, "_WISE", {"fail": 0, "off": False})
    monkeypatch.setattr(ls.time, "sleep", lambda s: None)
    cache = {"A": {"t": "2026-12-01", "op": {"2027": 9.0}, "src": "FnGuide"}}
    rows = [{"code": c} for c in ["A", "B", "C", "D", "E"]]
    ls.fetch_cons(rows, cache, dt.date(2026, 12, 22))
    assert ls.wise_off()                                  # 연속 실패로 꺼짐
    assert cache["A"]["src"] == "FnGuide"                  # FnGuide 2년치를 네이버로 덮지 않음
    assert len(calls) <= ls.WISE_MAX_FAIL + 2             # 꺼진 뒤에는 더 묻지 않음 (스레드 3개 동시 진행분만)


def test_rel_strength():
    d = ["w1", "w2", "w3", "w4", "w5"]
    c = [100, 110, 120, 130, 150]
    idx = {"w1": 1000, "w2": 1000, "w3": 1000, "w4": 1000, "w5": 1100}
    assert round(ls.rel_strength(d, c, idx, 4), 1) == 40.0      # 종목 +50% − 지수 +10%
    assert ls.rel_strength(d, c, idx, 13) is None              # 주봉이 모자라면 계산 안 함
    assert ls.rel_strength(d, c, {"w5": 1}, 4) is None          # 지수 날짜가 안 맞으면 계산 안 함
    assert "코스닥 대비 4주 +40" in ls.rs_text({"mkt": "KQ", "rs4": 40.0, "rs13": None})
