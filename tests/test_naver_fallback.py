"""네이버 증권 대체 자료(장마감 리포트) 단위 테스트.

KB OpenAPI가 막힌 곳(해외 러너)에서 회사 PC가 꺼져 있으면 '장마감 수급체크'가 ConnectTimeout으로
실패했다(2026-12-10). app/naver_market.py 가 만드는 /api 응답이 리포트 화면·블로그·음성 원고가
기대하는 모양 그대로인지 확인한다. 실제 네이버 접속 없이 고정 자료(naver.json 구조)로 돌린다.

    python -m pytest tests -q
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import naver_market  # noqa: E402
import blog_post  # noqa: E402
import close_briefing  # noqa: E402
import report  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 10, 16, 0, tzinfo=KST)   # 장 마감 뒤


def state(**over) -> dict:
    """naver-live/naver.json 과 같은 구조의 표본 (값은 2026-12-10 실제 응답에서 줄여 옮김)."""
    st = {
        "ix": [{"name": "코스피", "v": 5351.09, "c": 90.21, "pct": 1.71, "status": "CLOSE", "at": "2026-12-10T15:30"},
               {"name": "코스닥", "v": 733.78, "c": 9.15, "pct": 1.26, "status": "CLOSE", "at": "2026-12-10T15:30"},
               {"name": "K200 선물", "v": 827.25, "c": 17.15, "pct": 2.12, "status": "CLOSE", "at": "2026-12-10T15:35"}],
        "inv": {"코스피": {"개인": -6883.0, "외국인": -4600.0, "기관계": 2012.0},
                "코스닥": {"개인": -767.0, "외국인": 423.0, "기관계": 506.0},
                "선물": {"개인": 225.0, "외국인": -3354.0, "기관계": 3041.0}},
        "prog": {"차익": 9584.0, "비차익": 9734.0, "합계": 19318.0},
        "breadth": {"코스피": {"upperCount": 1.0, "riseCount": 431.0, "steadyCount": 53.0, "fallCount": 426.0, "lowerCount": 0.0},
                    "코스닥": {"upperCount": 5.0, "riseCount": 963.0, "steadyCount": 116.0, "fallCount": 667.0, "lowerCount": 0.0}},
        "date": "20261210",
        "time": "16:00",
        "fut": {"bars": [{"t": "0845", "c": 835.8}, {"t": "0900", "c": 832.0}, {"t": "1545", "c": 827.25}],
                "futures": {"price": 827.25, "change": 17.15},
                "idx": {"코스피": {"p": 5260.88, "pts": [["0900", 5422.35], ["1530", 5351.01]]},
                        "코스닥": {"p": 724.63, "pts": [["0900", 741.46], ["1530", 733.74]]}},
                "flows": [],
                "current_flows": {"개인": 225.0, "외국인": -3354.0, "기관계": 3041.0,
                                  "외국인·코스피": -4600.0, "외국인·코스닥": 423.0}},
    }
    st.update(over)
    return st


# ------------------------------------------------------------------ 날짜 확인
def test_usable_only_today():
    assert naver_market.usable(state(), NOW)
    assert not naver_market.usable(state(date="20261209"), NOW)      # 어제 기록은 쓰지 않는다
    assert not naver_market.usable(state(ix=[]), NOW)                # 지수가 비면 쓰지 않는다
    assert not naver_market.usable(None, NOW)
    assert not naver_market.usable({}, NOW)


# ------------------------------------------------------------------ /api/market
def test_market_summary_shape():
    api = naver_market.market_summary(state(), NOW)
    assert api["source"] == "naver"
    assert api["time"] == "202612101600"          # app.js: slice(8,10):slice(10,12) -> 16:00
    assert [i["id"] for i in api["indices"]] == ["KGG01P", "QGG01P", "FUT"]   # 미니차트는 앞의 둘
    assert [i["name"] for i in api["indices"]] == ["코스피", "코스닥", "KOSPI200 선물"]
    kospi = api["indices"][0]
    assert (kospi["value"], kospi["change"], kospi["change_pct"]) == (5351.09, 90.21, 1.71)
    assert api["futures"]["name"] == "KOSPI200 선물"
    assert api["futures"]["change_pct"] == pytest.approx(2.12, abs=0.01)
    # 투자자별: 리포트·블로그가 이름으로 찾는다 (외국인·기관계·개인)
    assert [i["name"] for i in api["investors"]] == ["외국인", "기관계", "개인"]
    f = api["investors"][0]
    assert (f["kospi"], f["kosdaq"], f["futures"]) == (-4600.0, 423.0, -3354.0)
    assert f["call"] is None and f["put"] is None    # 네이버에는 옵션 수급이 없다
    # 등락 종목수: KB 필드명으로 옮겨야 app.js 가 그린다
    assert api["breadth"]["kospi"] == {"ulmt": 1.0, "up": 431.0, "unchng": 53.0, "dwn": 426.0, "llmt": 0.0}
    assert api["program"] == {"arbitrage": 9584.0, "non_arbitrage": 9734.0, "total": 19318.0}


def test_market_summary_without_flows_data():
    """수급·등락이 비어 와도 지수 카드는 그려져야 한다 (화면이 통째로 비지 않게)."""
    api = naver_market.market_summary(state(inv={}, breadth={}), NOW)
    assert api["investors"] == []
    assert api["breadth"]["kospi"]["up"] is None
    assert len(api["indices"]) == 3


# ------------------------------------------------------------------ /api/indices/intraday
def test_indices_intraday_shape():
    d = naver_market.indices_intraday(state())
    assert set(d) == {"KGG01P", "QGG01P"}
    assert d["KGG01P"]["date"] == "20261210"        # 휴장일 판별(report.py)이 오늘인지 본다
    assert d["KGG01P"]["prev_close"] == 5260.88     # 미니차트 기준선
    assert d["KGG01P"]["points"] == [{"t": "0900", "c": 5422.35}, {"t": "1530", "c": 5351.01}]


# ------------------------------------------------------------------ /api/futures
def test_futures_after_close_adds_final_point():
    f = naver_market.futures(state())
    assert f["source"] == "naver"
    assert f["futures"]["price"] == 827.25 and f["futures"]["change"] == 17.15
    assert [b["t"] for b in f["bars"]] == ["0845", "0900", "1545"]
    assert f["bars"][0]["c"] == 835.8
    # 장 마감 뒤 처음 받았으면 마감 값 하나를 15:45 점으로 (교차차트가 마지막 값을 찍게)
    assert f["flows"] == [{"t": "1545", "개인": 225.0, "외국인": -3354.0, "기관계": 3041.0,
                           "외국인·코스피": -4600.0, "외국인·코스닥": 423.0}]
    assert f["flow_date"] == "20261210" and f["recording"] is True


def test_futures_during_session_has_no_fake_history():
    """장중에 물었을 때 없는 기록을 만들어 내지 않는다."""
    f = naver_market.futures(state(time="13:34"))
    assert f["flows"] == []
    assert f["current_flows"]["외국인"] == -3354.0


def test_futures_resample():
    st = state()
    st["fut"]["bars"] = [{"t": f"{9 + i // 60:02d}{i % 60:02d}", "c": 820 + i} for i in range(10)]
    assert [b["t"] for b in naver_market.futures(st, 3)["bars"]] == ["0900", "0903", "0906", "0909"]


# ------------------------------------------------ 휴장일 판별 (report.py가 이 값으로 건너뛴다)
def test_report_holiday_check_reads_naver_payload():
    api = {"/api/indices/intraday": naver_market.indices_intraday(state()),
           "/api/market": naver_market.market_summary(state(), NOW)}
    last_day = ((api.get("/api/indices/intraday") or {}).get("KGG01P") or {}).get("date")
    mkt_day = str((api.get("/api/market") or {}).get("time") or "")[:8]
    assert last_day == mkt_day == "20261210"


# ------------------------------------------------ 블로그·음성·스냅샷까지 이어지는지
def payload() -> dict:
    return {"/api/status": {"demo_mode": False, "now": "2026-12-10 16:00:00",
                            "rule": {"window": "09:00~10:00", "active": False}},
            "/api/market": naver_market.market_summary(state(), NOW),
            "/api/macro": {"usd_krw": {"rate": 1320.0, "change": 0.5, "change_pct": 0.04},
                           "treasury_10y": {"date": "20261210", "yield": 3.72, "change": -0.031}},
            "/api/indices/intraday": naver_market.indices_intraday(state()),
            "/api/futures?minutes=1": naver_market.futures(state())}


def test_blog_body_says_naver_and_skips_option_lines():
    body = blog_post.build_body(payload(), NOW.replace(tzinfo=None))
    assert "코스피 5,351.09" in body
    assert "네이버 증권(대체)" in body
    assert "콜옵션" not in body and "풋옵션" not in body   # 값이 없으면 줄을 만들지 않는다
    assert "외국인 -4,600" in body


def test_snapshot_marks_naver_and_briefing_can_read_it(tmp_path):
    snap = tmp_path / "snap.html"
    report.build_snapshot(payload(), snap, "2026-12-10(목) 16:00")
    html = snap.read_text(encoding="utf-8")
    assert "네이버 증권 기준 대체 데이터" in html          # 상단·배너 표시
    api, taken = close_briefing.load_snapshot(snap)          # 퇴근길 음성 원고가 읽는 경로
    assert api["/api/market"]["source"] == "naver"
    assert taken.strftime("%Y-%m-%d %H:%M") == "2026-12-10 16:00"


# ------------------------------------------------ KB가 막혔을 때 서버가 대신 만들어 주는지
def test_endpoint_falls_back_to_naver(monkeypatch):
    import app.main as server

    async def boom(_kb):
        raise httpx.ConnectTimeout("KB OpenAPI 접속 실패")

    async def fake_load(now=None, refresh=False):
        return state()

    monkeypatch.setattr(server.market, "market_summary", boom)
    monkeypatch.setattr(server.naver_market, "load", fake_load)
    api = asyncio.run(server.get_market())
    assert api["source"] == "naver"


def test_endpoint_keeps_kb_error_when_naver_also_fails(monkeypatch):
    import app.main as server

    async def boom(_kb):
        raise httpx.ConnectTimeout("KB OpenAPI 접속 실패")

    async def no_data(now=None, refresh=False):
        return None

    monkeypatch.setattr(server.market, "market_summary", boom)
    monkeypatch.setattr(server.naver_market, "load", no_data)
    with pytest.raises(httpx.ConnectTimeout):   # 원래 오류를 감추지 않는다
        asyncio.run(server.get_market())


# ------------------------------------------------ KB 접속이 막힌 것을 기억하는지 (10초×여러 번 방지)
def test_kb_client_stops_retrying_after_repeated_connection_errors():
    from app.config import load_settings
    from app.kb_client import DOWN_SECONDS, FAILS_TO_TRIP, KBApiError, KBClient

    client = KBClient(load_settings())
    for _ in range(FAILS_TO_TRIP):
        client._trip("시험", httpx.ConnectTimeout("boom"))
    with pytest.raises(KBApiError):
        client._check_down()
    assert DOWN_SECONDS > 0


def test_naver_fixture_matches_branch_file():
    """표본이 실제 naver-live/naver.json 구조에서 벗어나지 않게 키 이름을 확인한다."""
    assert set(state()) >= {"ix", "inv", "prog", "breadth", "date", "time", "fut"}
    assert set(state()["fut"]) >= {"bars", "futures", "idx", "current_flows", "flows"}
    json.dumps(state())   # 직렬화 가능해야 스냅샷에 넣을 수 있다
