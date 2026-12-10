"""KB OpenAPI 대신 네이버 증권으로 만드는 /api 응답 (장마감 리포트 대체 자료, 2026-12-10).

KB증권 OpenAPI 는 해외 IP(GitHub Actions 러너)를 막아 접속이 ConnectTimeout 으로 끝난다.
그래서 회사 PC가 꺼져 flow-live 에 마감 기록이 없는 날에는 '장마감 수급체크'(close-report.yml)가
리포트를 만들지 못하고 실패했다. 이 모듈은 naver_flow.py 가 이미 쓰고 있는 네이버 증권 공개 API 로
같은 모양의 /api 응답을 만들어, 리포트 화면(app/static) · 사진 · 블로그 본문 · 음성 원고를 그대로
쓰게 한다. 응답에는 "source": "naver" 를 넣어 화면 위쪽에 '네이버 증권 대체' 표시가 뜨게 한다.

자료 순서:
    1) 지금 네이버에서 직접 받는다 (naver_flow.domestic 재사용 - 파서를 새로 쓰지 않는다)
    2) 1)이 실패하면 naver-live 브랜치의 naver.json (naver-flow 작업이 1분마다 올리는 같은 자료)

네이버가 주지 않는 값(금융투자·투신·은행, 콜/풋옵션 수급, 나스닥 선물)은 비워 둔다.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # 루트의 수집 스크립트(naver_flow.py)를 그대로 불러 쓴다
    sys.path.insert(0, str(ROOT))
import naver_flow  # noqa: E402  (경로를 먼저 넣어야 import 된다)

KST = timezone(timedelta(hours=9))
BRANCH = "naver-live"
FILE = "naver.json"
CACHE_TTL = 20.0    # 초: 화면이 15초마다 물어보므로 네이버 호출을 이만큼은 아낀다
IDX_IDS = {"코스피": "KGG01P", "코스닥": "QGG01P"}   # app.js 미니차트가 쓰는 KB 지수 ID
BIG3 = ("외국인", "기관계", "개인")                   # 네이버가 주는 투자자 구분
BREADTH = {"ulmt": "upperCount", "up": "riseCount", "unchng": "steadyCount",
           "dwn": "fallCount", "llmt": "lowerCount"}

_cache: tuple[float, dict | None] | None = None
_lock = threading.Lock()   # 화면이 엔드포인트 3개를 동시에 부를 때 네이버를 세 번 받지 않게


def _today(now: datetime) -> str:
    return now.strftime("%Y%m%d")


def usable(st: dict | None, now: datetime) -> bool:
    """오늘 장 기록인지: 날짜가 오늘이고 지수 값이 있어야 리포트에 쓸 수 있다."""
    return bool(st) and st.get("date") == _today(now) and bool(st.get("ix"))


def from_branch(now: datetime) -> dict | None:
    """naver-live 브랜치의 naver.json (네이버 직접 접속이 실패할 때의 예비)."""
    try:
        subprocess.run(["git", "fetch", "--depth", "1", "origin", BRANCH], cwd=ROOT,
                       check=True, capture_output=True, timeout=120)
        raw = subprocess.run(["git", "show", f"FETCH_HEAD:{FILE}"], cwd=ROOT,
                             check=True, capture_output=True, timeout=60).stdout
        st = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 예비 자료가 없으면 그냥 넘어간다
        print(f"naver-live 자료 못 읽음: {type(exc).__name__}: {exc}", flush=True)
        return None
    if not usable(st, now):
        print(f"naver-live 자료 쓸 수 없음: {st.get('date')} {st.get('time')}", flush=True)
        return None
    return st


def collect(now: datetime) -> dict | None:
    """지금 네이버에서 직접 받아 naver.json 과 같은 구조의 dict 를 만든다 (동기 - 스레드에서 부른다)."""
    st: dict = {}
    try:
        naver_flow.domestic(now, st)   # 지수·수급·등락종목수·프로그램·선물 분봉·외국인 누적
    except Exception as exc:  # noqa: BLE001 - 개별 실패는 naver_flow 안에서 넘어가고, 여기선 전체 실패만
        print(f"네이버 수집 실패: {type(exc).__name__}: {exc}", flush=True)
        return None
    if not usable(st, now):
        return None
    st["time"] = now.strftime("%H:%M")
    return st


def _state(now: datetime, refresh: bool = False) -> dict | None:
    global _cache
    if not refresh and _cache and time.time() - _cache[0] < CACHE_TTL:
        return _cache[1]
    with _lock:  # 기다리는 사이 다른 스레드가 받아 두었으면 그대로 쓴다
        if not refresh and _cache and time.time() - _cache[0] < CACHE_TTL:
            return _cache[1]
        st = collect(now) or from_branch(now)
        _cache = (time.time(), st)
        return st


async def load(now: datetime | None = None, refresh: bool = False) -> dict | None:
    """네이버 자료 묶음 (없으면 None). 네이버 호출은 스레드에서 해 화면 응답을 막지 않는다."""
    return await asyncio.to_thread(_state, now or datetime.now(KST), refresh)


def invalidate() -> None:
    global _cache
    _cache = None


# ------------------------------------------------------------------ 응답 만들기
def _ix(st: dict, name: str) -> dict | None:
    return next((r for r in st.get("ix") or [] if r.get("name") == name), None)


def futures_header(st: dict) -> dict:
    """/api/market · /api/futures 의 'futures' 칸 (네이버는 등락률을 따로 주지 않아 계산한다)."""
    f = (st.get("fut") or {}).get("futures") or {}
    price, change = f.get("price"), f.get("change")
    prev = price - change if price is not None and change is not None else None
    return {"code": "FUT", "name": "KOSPI200 선물", "price": price, "change": change,
            "change_pct": round(change / prev * 100, 2) if prev else None,
            "volume": None, "open_interest": None}


def market_summary(st: dict, now: datetime) -> dict:
    """/api/market: 지수 · 프로그램매매 · 투자자별 순매수(현물·선물) · 등락 종목수."""
    indices = []
    for name in ("코스피", "코스닥"):
        r = _ix(st, name)
        if r:
            indices.append({"id": IDX_IDS[name], "name": name, "value": r.get("v"),
                            "change": r.get("c"), "change_pct": r.get("pct")})
    fut = _ix(st, "K200 선물")
    if fut:
        indices.append({"id": "FUT", "name": "KOSPI200 선물", "value": fut.get("v"),
                        "change": fut.get("c"), "change_pct": fut.get("pct")})

    inv = st.get("inv") or {}

    def side(key: str) -> dict:
        d = inv.get(key) or {}
        return {k: d.get(k) for k in BIG3}

    investors = [{"code": "", "name": name,
                  "kospi": side("코스피").get(name), "kosdaq": side("코스닥").get(name),
                  "futures": side("선물").get(name), "call": None, "put": None}
                 for name in BIG3]
    investors = [r for r in investors if any(r[k] is not None for k in ("kospi", "kosdaq", "futures"))]
    prog = st.get("prog") or {}
    breadth = st.get("breadth") or {}
    return {
        "time": f"{st.get('date') or _today(now)}{str(st.get('time') or '').replace(':', '')}",
        "source": "naver",
        "indices": indices,
        "program": {"arbitrage": prog.get("차익"), "non_arbitrage": prog.get("비차익"),
                    "total": prog.get("합계")},
        "investors": investors,
        "futures": futures_header(st),
        "breadth": {mk: {k: (breadth.get(label) or {}).get(v) for k, v in BREADTH.items()}
                    for mk, label in (("kospi", "코스피"), ("kosdaq", "코스닥"))},
    }


def indices_intraday(st: dict) -> dict:
    """/api/indices/intraday: 코스피·코스닥 당일 1분봉 (미니차트)."""
    idx = (st.get("fut") or {}).get("idx") or {}
    out = {}
    for name, key in IDX_IDS.items():
        d = idx.get(name) or {}
        out[key] = {"date": st.get("date"), "prev_close": d.get("p"),
                    "points": [{"t": t, "c": c} for t, c in d.get("pts") or [] if c is not None]}
    return out


def futures(st: dict, minutes: int = 1) -> dict:
    """/api/futures: KOSPI200 선물 분봉 + 투자자별 선물 순매수.

    네이버에는 투자자별 누적의 과거 기록이 없어 흐름(flows)은 naver-live 가 쌓아 둔 것만 온다.
    장 마감 뒤에 처음 받았으면 마감 값 하나를 15:45 점으로 넣어 교차차트가 마지막 값을 찍게 한다.
    """
    fut = st.get("fut") or {}
    bars = [{"t": b.get("t"), "o": None, "h": None, "l": None, "c": b.get("c"), "v": None, "oi": None}
            for b in fut.get("bars") or [] if b.get("c") is not None]
    if minutes and minutes > 1 and bars:
        bars = [b for i, b in enumerate(bars) if i % minutes == 0] or bars[-1:]
    cur = fut.get("current_flows") or {}
    flows = fut.get("flows") or []
    if not flows and cur and str(st.get("time") or "") >= "15:45":
        flows = [{"t": "1545", **cur}]
    return {"futures": futures_header(st), "bars": bars, "flows": flows,
            "flow_date": st.get("date"), "current_flows": cur,
            "recording": True, "source": "naver"}
