"""주도주 점검: 새 주도주 후보와 보유·관심 종목의 탈락 신호를 점검한다 (평일 홈페이지, 금요일 텔레그램).

판정 틀은 한규범 「주도주 사이클로 읽는 2027년 투자전략」(2026.12.15)의 네 가지 신호다.
  ① 정배열   주봉 종가 4·13·26·52주 단순이동평균이 4 > 13 > 26 > 52 순서
  ② 실적 델타 영업이익 증가율(%)의 전년 대비 변화(%p). 내년 증가율이 올해보다 빠르면 플러스
  ③ 섹터 순위 업종 12개월(52주) 수익률 순위 Top 10
  ④ 시간     정배열 완성 뒤 1년 차에 가속, 상승 국면의 95% 이상이 정배열 후 2년(104주) 안에 끝남

후보 등급
  후보        정배열 후 CAND_WEEKS주(1년) 안 + 내년 델타 플러스 + 업종 또는 테마 순위 Top 10
              (최근 MAX_NEW_WEEKS주 안에 정배열이 된 종목은 '새 정배열'로 따로 표시)
  섹터 대기   정배열 + 내년 델타 플러스, 업종은 아직 Top 10 밖
  델타 경고   정배열이지만 내년 델타 마이너스 (주도주 조건 미달)
  실적 미확인 컨센서스가 없어 델타를 계산할 수 없음

탈락 신호 (관심 종목, leader_watch.json) — 원자료(PDF)에 있는 기준만 쓴다 (2026-12-22 사용자 지시)
  1 공세종말점 접근  내년 실적 델타 음(-)전환, 또는 정배열 후 2년(104주) 경과
  2 경고            4주선 < 13주선 (4-13주 데드크로스)
  3 확정            4주선 < 26주선 (4-26주 데드크로스) → 주도주 탈락

자료
  종목·업종·시총  네이버 증권 업종 API (m.stock.naver.com/api/stocks/industry)
  주봉          네이버 차트 (fchart.stock.naver.com/sise.nhn, timeframe=week)
  연간 컨센서스   FnGuide(WiseReport navercomp) 연간 재무 — 2년 앞까지. 실패하면 네이버(1년 앞까지)
업종 순위는 원자료의 한스델타 자체 분류(HDIC/FICS)가 아니라 네이버 79개 업종의 52주 수익률 중앙값 순위로 근사한다.
네이버 업종은 넓어서 보안주가 소프트웨어·IT서비스·통신장비·상업서비스로 흩어진다 → 네이버 테마(약 260개, 예: 보안주(정보))의
52주 수익률 중앙값 순위도 매겨, 업종 또는 테마 중 하나가 Top 10 이면 섹터 조건을 채운 것으로 본다 (2026-12-22 사용자 지적).

실행: python leader_screen.py [--no-send] [--no-publish] [--limit 200]
  금요일 장 마감 뒤 돌려야 마지막 주봉이 완성된다(leader-screen.yml 이 평일 16:20 KST 에 돌리고 텔레그램은 금요일만).
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "leader_screen"
WATCH_FILE = ROOT / "leader_watch.json"
STATE_FILE = OUT_DIR / "state.json"
CONS_FILE = OUT_DIR / "cons.json"        # 연간 컨센서스 캐시 {code: {"t": "YYYY-MM-DD", "op": {연도: 억원}, "src": ...}}
CONS_PC_FILE = OUT_DIR / "cons_pc.json"  # 회사 PC 실행기(leader-cons.yml)가 leader-cons 브랜치에 올린 캐시
JSON_FILE = OUT_DIR / "latest.json"      # 홈페이지(market-dashboard /leader/)가 읽는 전체 결과
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36"
API = "https://m.stock.naver.com/api"
CHART = "https://fchart.stock.naver.com/sise.nhn?symbol={}&timeframe=week&count=120&requestType=0"
WISE = "https://navercomp.wisereport.co.kr/v2/company/"

MIN_CAP = 500           # 억원. 이보다 작은 종목은 뺀다 (2026-12-22 1000→500: 한국전자인증 등 중소형 보안주 포함)
MAX_NEW_WEEKS = 4       # 정배열 완성 뒤 이 주수 안이면 '새 정배열'
CAND_WEEKS = 52         # 원자료: 주도주의 공세는 정배열 형성 이후 1년 차에 가속 → 후보는 정배열 1년 안
MIN_THEME_STOCKS = 5    # 테마 순위를 매길 최소 종목 수
TOP_SECTOR = 10         # 업종 순위 기준
MIN_SECTOR_STOCKS = 4   # 업종 순위를 매길 최소 종목 수 (시총 기준 통과 종목)
RANK_MIN_CAP = 1000     # 억원. 업종 순위는 예전처럼 시총 1,000억 이상으로만 매긴다 (소형주가 섞여 순위가 흔들리지 않게)
MAX_LIST = 12           # 등급별로 메시지에 싣는 최대 종목 수
TG_LIMIT = 3900
CONS_FRESH_DAYS = 3     # 후보·관심 종목 컨센서스는 이 날수보다 오래되면 다시 받는다
CONS_STALE_DAYS = 7     # 나머지 종목은 이 날수보다 오래된 것부터 CONS_BUDGET개씩 (한 주면 전 종목이 한 번씩 돈다)
CONS_BUDGET = 300
SERIES_WEEKS = 60       # 홈페이지 차트용 주봉 수 (전 종목, 종가만)
MAS = (4, 13, 26, 52)


def now() -> datetime:
    return datetime.now(KST)


# ── 받기 ─────────────────────────────────────────────────────────────

def _get(url: str, headers: dict | None = None, opener=None, tries: int = 3, timeout: float = 20) -> bytes:
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with (opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)) as r:
                return r.read()
        except Exception as e:  # 네트워크가 잠깐 끊기는 일이 있다
            last = e
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def naver(path: str) -> dict:
    return json.loads(_get(API + path, {"Referer": "https://m.stock.naver.com/"}).decode("utf-8", "replace"))


def num(v) -> float | None:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def universe(min_cap: float = MIN_CAP) -> list[dict]:
    """네이버 79개 업종의 구성종목 중 시총 min_cap(억원) 이상 보통주. 업종 이름을 붙인다."""
    out: dict[str, dict] = {}
    for g in naver("/stocks/industry?page=1&pageSize=100").get("groups", []):
        page = 1
        while True:
            d = naver(f"/stocks/industry/{g['no']}?page={page}&pageSize=100")
            stocks = d.get("stocks") or []
            for s in stocks:
                cap = num(s.get("marketValue")) or 0
                if s.get("stockEndType") != "stock" or cap < min_cap:
                    continue
                out.setdefault(s["itemCode"], {"code": s["itemCode"], "name": s["stockName"], "sector": g["name"],
                                               "cap": cap, "mkt": "KQ" if str(s.get("sosok")) == "1" else "KS"})
            if len(stocks) < 100:
                break
            page += 1
    return sorted(out.values(), key=lambda x: -x["cap"])


def themes() -> dict[str, list[str]]:
    """네이버 테마 {종목코드: [테마 이름, ...]}. 실패하면 빈 dict (테마 순위 없이 업종 순위만 쓴다)."""
    out: dict[str, list[str]] = {}
    try:
        groups, page = [], 1
        while True:
            g = naver(f"/stocks/theme?page={page}&pageSize=100").get("groups") or []
            groups += g
            if len(g) < 100:
                break
            page += 1

        def members(g: dict) -> tuple[str, list[str]]:
            codes, p = [], 1
            while True:
                s = naver(f"/stocks/theme/{g['no']}?page={p}&pageSize=100").get("stocks") or []
                codes += [x["itemCode"] for x in s if x.get("stockEndType") == "stock"]
                if len(s) < 100:
                    return g["name"], codes
                p += 1

        with ThreadPoolExecutor(6) as ex:
            for name, codes in ex.map(members, groups):
                for c in codes:
                    out.setdefault(c, []).append(name)
    except Exception as e:
        print("  테마 받기 실패:", type(e).__name__, e, flush=True)
    return out


def theme_ranks(rows: list[dict]) -> dict[str, dict]:
    """테마별 52주 수익률 중앙값 순위. rows 에 r['themes'] 가 있어야 한다."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        for th in r.get("themes") or []:
            by.setdefault(th, []).append(r)
    stats = [{"theme": s, "n": len(v), "med": statistics.median(x["sig"]["ret52"] for x in v),
              "bull": sum(x["sig"]["bull"] for x in v)} for s, v in by.items() if len(v) >= MIN_THEME_STOCKS]
    stats.sort(key=lambda x: -x["med"])
    for i, s in enumerate(stats, 1):
        s["rank"] = i
    return {s["theme"]: s for s in stats}


def best_theme(r: dict, tr: dict[str, dict]) -> dict | None:
    v = [tr[t] for t in r.get("themes") or [] if t in tr]
    return min(v, key=lambda x: x["rank"]) if v else None


INDEX = {"KS": "KOSPI", "KQ": "KOSDAQ"}
RS_WEEKS = (4, 13)      # 참고 정보: 시장 대비 상대강도 기간 (판정에는 쓰지 않는다)


def market_of(code: str) -> str:
    """유니버스 밖 관심 종목의 시장(KS/KQ). 모르면 KS."""
    try:
        t = naver(f"/stock/{code}/basic")
        return "KQ" if (t.get("stockExchangeType") or {}).get("code") == "KQ" else "KS"
    except Exception:
        return "KS"


def rel_strength(d: list[str], c: list[float], idx: dict[str, float], k: int) -> float | None:
    """최근 k주 종목 수익률 − 같은 기간 지수 수익률 (%p). 참고 정보로만 쓴다(사용자 요청 2026-12-23)."""
    if len(c) <= k or d[-1] not in idx or d[-1 - k] not in idx or not c[-1 - k]:
        return None
    return ((c[-1] / c[-1 - k]) - (idx[d[-1]] / idx[d[-1 - k]])) * 100


def weekly(code: str) -> tuple[list[str], list[float]]:
    t = _get(CHART.format(code)).decode("euc-kr", "replace")
    rows = [r.split("|") for r in re.findall(r'data="([^"]+)"', t)]
    rows = [r for r in rows if len(r) >= 5 and num(r[4])]
    return [r[0] for r in rows], [float(r[4]) for r in rows]


def consensus_wise(code: str) -> dict[int, float]:
    """FnGuide(WiseReport) 연간 '영업이익(발표기준)' {연도: 억원}. 추정치(E) 포함."""
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    main = f"{WISE}c1010001.aspx?cmp_cd={code}"
    page = _get(main, opener=op, tries=2, timeout=12).decode("utf-8", "replace")
    enc = re.search(r"encparam: '([^']*)'", page)
    sid = re.search(r"id: '([^']*)'", page)
    if not enc:
        return {}
    url = (f"{WISE}ajax/cF1001.aspx?cmp_cd={code}&fin_typ=0&freq_typ=Y"
           f"&encparam={enc.group(1)}&id={sid.group(1) if sid else ''}")
    t = _get(url, {"Referer": main}, opener=op, tries=2, timeout=12).decode("utf-8", "replace")
    years = [int(y) for y in re.findall(r"(20\d\d)/12", t)]
    row = re.search(r"영업이익\(발표기준\).*?</tr>", t, re.S)
    if not years or not row:
        return {}
    vals = [num(re.sub(r"<[^>]+>|&nbsp;", "", c).strip()) for c in re.findall(r"<td[^>]*>(.*?)</td>", row.group(0), re.S)]
    return {y: v for y, v in zip(years, vals) if v is not None}


def consensus_naver(code: str) -> dict[int, float]:
    """네이버 연간 재무의 영업이익 {연도: 억원} (컨센서스는 1년 앞까지)."""
    fi = naver(f"/stock/{code}/finance/annual").get("financeInfo") or {}
    for row in fi.get("rowList") or []:
        if row.get("title") == "영업이익":
            return {int(k[:4]): v for k, c in (row.get("columns") or {}).items()
                    if (v := num((c or {}).get("value"))) is not None}
    return {}


# GitHub 서버(해외 데이터센터 IP)에서는 WiseReport 가 응답하지 않는다(2026-12-22 확인: 전부 시간 초과).
# 연속 WISE_MAX_FAIL 번 실패하면 이번 실행에서는 더 묻지 않고 캐시(cons.json)를 쓴다 → 회사 PC 실행기(leader-cons.yml)가 채운다.
WISE_MAX_FAIL = 3
_WISE = {"fail": 0, "off": False}
_WISE_LOCK = threading.Lock()


def wise_off() -> bool:
    return _WISE["off"]


def consensus(code: str) -> tuple[dict[int, float], str]:
    if not _WISE["off"]:
        try:
            d = consensus_wise(code)
            with _WISE_LOCK:
                _WISE["fail"] = 0
            if d:
                return d, "FnGuide"
        except Exception as e:
            print("  WiseReport 실패:", code, type(e).__name__, e, flush=True)
            with _WISE_LOCK:
                _WISE["fail"] += 1
                if _WISE["fail"] >= WISE_MAX_FAIL and not _WISE["off"]:
                    _WISE["off"] = True
                    print(f"  WiseReport {WISE_MAX_FAIL}번 연속 실패 → 이번 실행은 캐시만 씁니다", flush=True)
    try:
        return consensus_naver(code), "네이버"
    except Exception as e:
        print("  네이버 재무 실패:", code, type(e).__name__, e, flush=True)
        return {}, ""


# ── 계산 ─────────────────────────────────────────────────────────────

def growth(op: dict[int, float], y: int) -> float | None:
    """y년 영업이익 증가율(%). 전년이 0 이하(적자)면 계산하지 않는다."""
    a, b = op.get(y - 1), op.get(y)
    if a is None or b is None or a <= 0:
        return None
    return (b / a - 1) * 100


def delta(op: dict[int, float], y: int) -> float | None:
    g1, g0 = growth(op, y), growth(op, y - 1)
    return None if g1 is None or g0 is None else g1 - g0


def turn(op: dict[int, float], y: int) -> bool:
    """y년 흑자 전환(전년 적자 → 올해 흑자)."""
    a, b = op.get(y - 1), op.get(y)
    return a is not None and b is not None and a <= 0 < b


def signals(dates: list[str], close: list[float]) -> dict | None:
    """마지막 주봉 기준 이동평균·정배열·데드크로스 상태. 주봉이 61개 미만이면 None."""
    n = len(close)
    if n < max(MAS) + 9:
        return None

    def ma(k: int, i: int) -> float:
        return sum(close[i - k + 1:i + 1]) / k

    def state(i: int) -> dict:
        m = {k: ma(k, i) for k in MAS}
        return {"m": m, "bull": m[4] > m[13] > m[26] > m[52]}

    cur, prev = state(n - 1), state(n - 2)
    start = None
    if cur["bull"]:
        i = n - 1
        while i - 1 >= max(MAS) - 1 and state(i - 1)["bull"]:
            i -= 1
        start = i
    m = cur["m"]
    pm = prev["m"]
    return {
        "date": dates[-1], "close": close[-1], "m4": m[4], "m13": m[13], "m26": m[26], "m52": m[52],
        "bull": cur["bull"], "bull_start": dates[start] if start is not None else None,
        "bull_weeks": (n - 1 - start + 1) if start is not None else 0,
        "new_bull": cur["bull"] and not prev["bull"],
        "broke": prev["bull"] and not cur["bull"],
        "below4": close[-1] < m[4], "dc413": m[4] < m[13], "dc426": m[4] < m[26],
        "new_below4": close[-1] < m[4] and close[-2] >= pm[4],
        "new_dc413": m[4] < m[13] and pm[4] >= pm[13],
        "new_dc426": m[4] < m[26] and pm[4] >= pm[26],
        "ret52": (close[-1] / close[-53] - 1) * 100,
        "ret13": (close[-1] / close[-14] - 1) * 100,
        "stretch": m[4] / m[13],
        "high52": max(close[-52:]),
    }


def sector_ranks(rows: list[dict]) -> dict[str, dict]:
    """업종별 52주 수익률 중앙값 순위(1위가 가장 강함)와 정배열 비율."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("sig"):
            by.setdefault(r["sector"], []).append(r)
    stats = [{"sector": s, "n": len(v), "med": statistics.median(x["sig"]["ret52"] for x in v),
              "bull": sum(x["sig"]["bull"] for x in v)} for s, v in by.items() if len(v) >= MIN_SECTOR_STOCKS]
    stats.sort(key=lambda x: -x["med"])
    for i, s in enumerate(stats, 1):
        s["rank"] = i
    return {s["sector"]: s for s in stats}


def grade(r: dict, year: int) -> str:
    """후보 등급. year = 올해. '내년' 델타 = year+1 의 델타."""
    d = r.get("d_next")
    ranks = [x.get("rank") for x in (r.get("srank"), r.get("trank")) if x]
    if d is None:
        return "실적 미확인"
    if d < 0:
        return "델타 경고"
    if any(k is not None and k <= TOP_SECTOR for k in ranks):
        return "후보"
    return "섹터 대기"


def stage(sig: dict, d_next: float | None) -> tuple[int, str]:
    """탈락 신호 단계와 한 줄 설명. 원자료(PDF) 기준만: 델타 음전환·정배열 2년 → 4-13주 DC 경고 → 4-26주 DC 확정."""
    if sig["dc426"]:
        return 3, "확정: 4-26주 데드크로스 → 주도주 탈락"
    if sig["dc413"]:
        return 2, "경고: 4-13주 데드크로스"
    why = []
    if d_next is not None and d_next < 0:
        why.append("내년 실적 델타 음전환")
    if sig["bull_weeks"] >= 104:
        why.append(f"정배열 {sig['bull_weeks']}주(2년) 경과")
    if why:
        return 1, "공세종말점 접근: " + " · ".join(why)
    if not sig.get("bull", True):
        return -1, "탈락 신호 없음 · 정배열 전이라 아직 주도주 조건 미충족"
    return -1, "정상: 탈락 신호 없음"


# ── 실행 ─────────────────────────────────────────────────────────────

def load_watch() -> list[dict]:
    try:
        return json.loads(WATCH_FILE.read_text(encoding="utf-8")).get("stocks", [])
    except (OSError, ValueError):
        return []


def load_cons() -> dict:
    """컨센서스 캐시. cons.json(지난 실행) + cons_pc.json(회사 PC 실행기가 채운 것)을 합쳐 더 새 것을 쓴다.
    같은 날이면 FnGuide(2년 앞) 를 네이버(1년 앞)보다 앞세운다."""
    out: dict = {}
    for f in (CONS_FILE, CONS_PC_FILE):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for code, c in d.items():
            o = out.get(code)
            if not o or (c.get("t", ""), c.get("src") == "FnGuide") > (o.get("t", ""), o.get("src") == "FnGuide"):
                out[code] = c
    return out


def save_cons(cache: dict) -> None:
    OUT_DIR.mkdir(exist_ok=True)
    CONS_FILE.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")


def fetch_cons(rows: list[dict], cache: dict, today) -> int:
    """rows 의 컨센서스를 받아 cache 에 넣는다. 받은 개수를 돌려준다.
    WiseReport 가 막힌 뒤에는 캐시에 이미 있는 종목은 건드리지 않는다(네이버 1년치로 FnGuide 2년치를 덮지 않게)."""
    n = [0]

    def one(r: dict) -> None:
        code = r["code"]
        if wise_off() and code in cache:
            return
        op, src = consensus(code)
        old = cache.get(code) or {}
        if src == "네이버" and old.get("src") == "FnGuide":
            return
        if op or code not in cache:
            cache[code] = {"t": today.isoformat(), "op": {str(k): v for k, v in op.items()}, "src": src}
            n[0] += 1
        time.sleep(0.3)

    with ThreadPoolExecutor(3) as ex:
        list(ex.map(one, rows))
    return n[0]


def cons_only(budget: int) -> int:
    """컨센서스 캐시만 채운다 (회사 PC 실행기용, leader-cons.yml). 대상은 지난 결과(latest.json)의 종목, 없으면 업종 API."""
    today = now().date()
    cache = load_cons()
    try:
        j = json.loads(JSON_FILE.read_text(encoding="utf-8"))
        rows = [{"code": r["c"], "cap": r.get("cap", 0), "hot": r.get("fresh")} for r in j["rows"]]
        rows += [{"code": r["c"], "cap": 0, "hot": True} for r in j.get("short", [])]
    except (OSError, ValueError, KeyError):
        rows = [{"code": u["code"], "cap": u["cap"], "hot": False} for u in universe()]
    have = {r["code"] for r in rows}
    for w in load_watch():
        if w["code"] in have:
            next(r for r in rows if r["code"] == w["code"])["hot"] = True
        else:
            rows.append({"code": w["code"], "cap": 0, "hot": True})

    def age(code: str) -> int:
        try:
            return (today - datetime.strptime(cache[code]["t"], "%Y-%m-%d").date()).days
        except (KeyError, ValueError):
            return 9999

    hot = [r for r in rows if r["hot"] and age(r["code"]) >= 1]
    rest = sorted((r for r in rows if not r["hot"] and age(r["code"]) >= CONS_FRESH_DAYS),
                  key=lambda r: (-age(r["code"]), -r["cap"]))[:max(0, budget - len(hot))]
    t0 = time.time()
    print(f"컨센서스만: {len(hot)}+{len(rest)}개 (캐시 {len(cache)}개)", flush=True)
    n = fetch_cons(hot + rest, cache, today)
    CONS_PC_FILE.parent.mkdir(exist_ok=True)
    CONS_PC_FILE.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    print(f"끝: {n}개 갱신, 캐시 {len(cache)}개 ({time.time() - t0:.0f}초)", flush=True)
    if wise_off():
        print("WiseReport 에 닿지 않습니다 (해외 IP?)", file=sys.stderr)
        return 1
    return 0


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def scan(limit: int | None = None) -> dict:
    t0 = time.time()
    uni = universe()
    watch = load_watch()
    have = {u["code"] for u in uni}
    for w in watch:  # 관심 종목은 시총 기준과 상관없이 넣는다
        if w["code"] not in have:
            uni.append({"code": w["code"], "name": w.get("name", w["code"]), "sector": w.get("sector", "기타"), "cap": 0,
                        "mkt": market_of(w["code"])})
    if limit:
        keep = {w["code"] for w in watch}
        uni = [u for i, u in enumerate(uni) if i < limit or u["code"] in keep]
    print(f"종목 {len(uni)}개 주봉 받는 중...", flush=True)
    idx: dict[str, dict[str, float]] = {}
    for mk, sym in INDEX.items():
        try:
            idx[mk] = dict(zip(*weekly(sym)))
        except Exception as e:
            print("  지수 주봉 실패:", sym, type(e).__name__, e, flush=True)
            idx[mk] = {}

    def work(u: dict) -> dict:
        try:
            d, c = weekly(u["code"])
            u["sig"] = signals(d, c)
            u["_d"], u["_c"] = d[-SERIES_WEEKS:], c[-SERIES_WEEKS:]
            for k in RS_WEEKS:
                u[f"rs{k}"] = rel_strength(d, c, idx.get(u.get("mkt", "KS"), {}), k)
            if u["sig"] is None and len(c) >= 5:   # 상장 1년 미만: 52주선을 못 그린다
                u["short"] = {"weeks": len(c), "close": c[-1],
                              "m4": sum(c[-4:]) / 4, "m13": sum(c[-13:]) / 13 if len(c) >= 13 else None,
                              }
        except Exception as e:
            print("  주봉 실패:", u["code"], u["name"], type(e).__name__, e, flush=True)
            u["sig"] = None
        return u

    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(work, uni))
    short = {r["code"]: r for r in rows if r.get("short")}
    rows = [r for r in rows if r.get("sig")]
    ranks = sector_ranks([r for r in rows if r["cap"] >= RANK_MIN_CAP])
    th = themes()
    for r in rows:
        r["srank"] = ranks.get(r["sector"])
        r["themes"] = th.get(r["code"], [])
    tranks = theme_ranks([r for r in rows if r["cap"] >= MIN_CAP])
    for r in rows:
        r["trank"] = best_theme(r, tranks)
    print(f"테마 {len(tranks)}개 순위 (종목 {MIN_THEME_STOCKS}개 이상)", flush=True)

    year = now().year
    today = now().date()
    wcodes = {w["code"] for w in watch}
    cache = load_cons()

    def age(code: str) -> int:
        try:
            return (today - datetime.strptime(cache[code]["t"], "%Y-%m-%d").date()).days
        except (KeyError, ValueError):
            return 9999

    must = [r for r in rows if ((r["sig"]["bull"] and r["sig"]["bull_weeks"] <= CAND_WEEKS) or r["code"] in wcodes)
            and age(r["code"]) >= CONS_FRESH_DAYS]
    mset = {r["code"] for r in must}
    rest = sorted((r for r in rows if r["code"] not in mset and age(r["code"]) >= CONS_STALE_DAYS),
                  key=lambda r: (-age(r["code"]), -r["cap"]))[:0 if limit else CONS_BUDGET]
    print(f"컨센서스 {len(must)}+{len(rest)}개 받는 중 (캐시 {len(cache)}개)...", flush=True)

    fetch_cons(must + rest, cache, today)
    for r in rows:
        c = cache.get(r["code"]) or {}
        op = {int(k): v for k, v in (c.get("op") or {}).items()}
        r["op"], r["src"], r["cons_t"] = op, c.get("src", ""), c.get("t")
        r["d_cur"], r["d_next"] = delta(op, year), delta(op, year + 1)
        r["g_cur"], r["g_next"] = growth(op, year), growth(op, year + 1)
        r["turn_next"] = turn(op, year + 1)
    save_cons(cache)
    print(f"끝 ({time.time() - t0:.0f}초)", flush=True)
    return {"rows": rows, "ranks": ranks, "tranks": tranks, "watch": watch, "year": year, "short": short}


def pct(v: float | None, p: bool = False) -> str:
    if v is None:
        return "-"
    return f"{v:+.0f}%{'p' if p else ''}"


def line(r: dict, year: int) -> str:
    s, sr, tr = r["sig"], r.get("srank") or {}, r.get("trank") or {}
    rank = f"{r['sector']} {sr['rank']}위" if sr else f"{r['sector']} 순위 없음"
    if tr:
        rank += f" · 테마 {tr['theme']} {tr['rank']}위"
    new = "🆕 " if s["bull_weeks"] <= MAX_NEW_WEEKS else ""
    d = pct(r.get("d_next"), True) if r.get("d_next") is not None else ("흑자 전환" if r.get("turn_next") else "-")
    warn = f" · 과열({s['stretch']:.2f}배)" if s["stretch"] >= 1.5 else ""
    return (f"- {new}{r['name']}({r['code']}) {s['close']:,.0f}원 · 정배열 {s['bull_weeks']}주 · "
            f"{year + 1}E 델타 {d} · {rank} · 52주 {pct(s['ret52'])}{warn}")


def rs_text(r: dict) -> str:
    """' · 코스닥 대비 4주 +12%p / 13주 +30%p' (참고 정보, 판정에는 안 씀)."""
    v = [(k, r.get(f"rs{k}")) for k in RS_WEEKS]
    if all(x is None for _, x in v):
        return ""
    mk = "코스닥" if r.get("mkt") == "KQ" else "코스피"
    return f" · {mk} 대비 " + " / ".join(f"{k}주 {pct(x, True)}" for k, x in v if x is not None)


def compose(res: dict, prev: dict) -> tuple[str, dict]:
    rows, ranks, year = res["rows"], res["ranks"], res["year"]
    last = max(r["sig"]["date"] for r in rows)
    partial = is_partial(last)
    L = [f"📈 주간 주도주 점검 ({last[:4]}.{last[4:6]}.{last[6:]} 주봉)", ""]
    if partial:
        L += ["※ 마지막 주봉이 아직 완성되지 않았습니다(금요일 장 마감 전 실행).", ""]

    # 1) 업종 순위
    top = sorted(ranks.values(), key=lambda x: x["rank"])[:TOP_SECTOR]
    same = prev.get("date") and datetime.strptime(prev["date"], "%Y%m%d").isocalendar()[:2] == \
        datetime.strptime(last, "%Y%m%d").isocalendar()[:2]
    prev_rank = (prev.get("prev_ranks", {}) if same else prev.get("ranks", {})) or {}
    L.append(f"■ 업종 52주 수익률 Top {TOP_SECTOR} (네이버 업종 중앙값, 근사)")
    for s in top:
        p = prev_rank.get(s["sector"])
        mv = "신규" if p is None or p > TOP_SECTOR else ("−" if p == s["rank"] else f"{p}→")
        L.append(f"{s['rank']:>2}. {s['sector']} {s['med']:+.0f}% · 정배열 {s['bull']}/{s['n']} ({mv})")
    L.append("")
    ttop = sorted((res.get("tranks") or {}).values(), key=lambda x: x["rank"])[:TOP_SECTOR]
    if ttop:
        L.append(f"■ 테마 52주 수익률 Top {TOP_SECTOR} (네이버 테마 중앙값, 종목 {MIN_THEME_STOCKS}개 이상)")
        L += [f"{s['rank']:>2}. {s['theme']} {s['med']:+.0f}% · 정배열 {s['bull']}/{s['n']}" for s in ttop]
        L.append("")

    # 2) 정배열 1년 안 후보 (원자료 기준 구간). 최근 4주 안에 정배열이 된 종목은 🆕
    fresh = [r for r in rows if r["sig"]["bull"] and r["sig"]["bull_weeks"] <= CAND_WEEKS and r["cap"] >= MIN_CAP]
    groups: dict[str, list[dict]] = {}
    for r in fresh:
        groups.setdefault(grade(r, year), []).append(r)
    order = [("후보", "정배열 + 내년 델타 플러스 + 업종·테마 Top 10"),
             ("섹터 대기", "정배열 + 내년 델타 플러스, 업종·테마 Top 10 밖"),
             ("델타 경고", "정배열이지만 내년 증가율이 꺾임"),
             ("실적 미확인", "컨센서스 없음")]
    L.append(f"■ 정배열 1년 안 (시총 {MIN_CAP:,}억 이상, {len(fresh)}종목, 🆕 = 최근 {MAX_NEW_WEEKS}주 새 정배열)")
    for g, why in order:
        v = groups.get(g, [])
        if not v:
            continue
        key = (lambda r: (-(r.get("d_next") or -999), -r["cap"])) if g != "실적 미확인" else (lambda r: -r["cap"])
        v.sort(key=key)
        L.append(f"[{g}] {why} · {len(v)}종목")
        L += [line(r, year) for r in v[:MAX_LIST]]
        if len(v) > MAX_LIST:
            L.append(f"  … 외 {len(v) - MAX_LIST}종목")
    if not fresh:
        L.append("- 없음")
    L.append("")

    # 3) 관심 종목 탈락 신호
    by = {r["code"]: r for r in rows}
    if res["watch"]:
        L.append("■ 관심 종목 탈락 신호 (원자료 기준)")
        for w in res["watch"]:
            r = by.get(w["code"])
            if not r:
                sh = (res.get("short") or {}).get(w["code"])
                if sh:
                    x = sh["short"]
                    m13 = f" / 13주 {x['m13']:,.0f}" if x["m13"] else ""
                    L.append(f"⚪ {w.get('name', w['code'])} {x['close']:,.0f}원 · "
                             f"상장 {x['weeks']}주라 정배열(52주선) 판정 불가")
                    L.append(f"   4주 {x['m4']:,.0f}{m13}" + rs_text(sh))
                else:
                    L.append(f"- {w.get('name', w['code'])}: 주봉을 받지 못했습니다")
                continue
            s = r["sig"]
            lv, msg = stage(s, r.get("d_next"))
            new = [x for x, k in (("4-13 DC", "new_dc413"), ("4-26 DC", "new_dc426"),
                                  ("정배열 붕괴", "broke"), ("정배열 완성", "new_bull")) if s[k]]
            mark = {3: "🔴", 2: "🟠", 1: "🟡", -1: "🟢"}[lv]
            L.append(f"{mark} {r['name']} {s['close']:,.0f}원 · {msg}")
            bull = f"정배열 {s['bull_weeks']}주" if s["bull"] else "정배열 아님"
            L.append(f"   {bull} · 4주 {s['m4']:,.0f} / 13주 {s['m13']:,.0f} / 26주 {s['m26']:,.0f} · "
                     f"{year + 1}E 델타 {pct(r.get('d_next'), True)} · 52주 종가 고점 대비 {pct((s['close'] / s['high52'] - 1) * 100)}"
                     + (f" · 이번 주: {', '.join(new)}" if new else ""))
            if rs_text(r):
                L.append("   " + rs_text(r).lstrip(" ·"))
        L.append("")

    L.append("규칙: 후보 = 정배열 + 내년 델타 플러스 + 업종 또는 테마 Top 10 (정배열 후 1년 이내). "
             "탈락 = 델타 음전환·정배열 2년(공세종말점 접근) → 4-13주 DC(경고) → 4-26주 DC(확정). 모두 원자료 기준.")
    L.append(f"출처: 네이버 증권 주봉·업종, FnGuide 컨센서스({now():%Y-%m-%d %H:%M} 조회). "
             "판정 틀: 한규범 「주도주 사이클로 읽는 2027년 투자전략」. 업종 순위는 네이버 업종으로 근사. "
             "규칙으로 고른 자동 점검이며 매수·매도 권유가 아닙니다.")
    # 지난주 순위: 같은 주를 다시 돌리면(평일 매일 실행) 지난번 '지난주' 값을 그대로 쓴다
    same_week = prev.get("date") and datetime.strptime(prev["date"], "%Y%m%d").isocalendar()[:2] == \
        datetime.strptime(last, "%Y%m%d").isocalendar()[:2]
    state = {"date": last, "ranks": {s["sector"]: s["rank"] for s in ranks.values()},
             "prev_ranks": prev.get("prev_ranks", {}) if same_week else prev.get("ranks", {}),
             "bull": sorted(r["code"] for r in rows if r["sig"]["bull"])}
    return "\n".join(L), state


def send_telegram(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 없습니다")
    chunks, cur = [], ""
    for ln in text.splitlines():  # 4096자 제한
        if len(cur) + len(ln) + 1 > TG_LIMIT:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    chunks.append(cur)
    for c in chunks:
        data = urllib.parse.urlencode({"chat_id": chat, "text": c, "disable_web_page_preview": "true"}).encode()
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30) as r:
            if not json.loads(r.read().decode()).get("ok"):
                raise RuntimeError("텔레그램 전송 실패")


def is_partial(last: str) -> bool:
    """마지막 주봉이 아직 진행 중인가 (금요일 장 마감 전)."""
    n = now()
    return datetime.strptime(last, "%Y%m%d").weekday() < 4 or (n.strftime("%Y%m%d") == last and n.hour < 16)


def export(res: dict, state: dict) -> dict:
    """홈페이지(market-dashboard /leader/)가 읽는 결과. 숫자는 짧게 반올림한다."""
    rows, year = res["rows"], res["year"]
    def rnd(v, k=1):
        return None if v is None else round(v, k)

    out_rows = []
    wk = max((r["_d"] for r in rows), key=lambda d: (d[-1], len(d)))   # 기준 주 날짜(가장 최근·가장 긴 것)
    for r in rows:
        s = r["sig"]
        lv, msg = stage(s, r.get("d_next"))
        fresh = s["bull"] and s["bull_weeks"] <= CAND_WEEKS
        out_rows.append({
            "c": r["code"], "n": r["name"], "s": r["sector"], "cap": round(r["cap"]), "px": s["close"],
            "bull": s["bull"], "bw": s["bull_weeks"], "bs": s["bull_start"],
            "m4": round(s["m4"]), "m13": round(s["m13"]), "m26": round(s["m26"]), "m52": round(s["m52"]),
            "r52": rnd(s["ret52"]), "r13": rnd(s["ret13"]), "rs4": rnd(r.get("rs4")), "rs13": rnd(r.get("rs13")),
            "mk": r.get("mkt", "KS"), "hi": s["high52"], "st": rnd(s["stretch"], 2),
            "x13": s["dc413"], "x26": s["dc426"],
            "new": [k for k, f in (("4-13 DC", "new_dc413"), ("4-26 DC", "new_dc426"),
                                   ("정배열 붕괴", "broke"), ("정배열 완성", "new_bull")) if s[f]],
            "dn": rnd(r.get("d_next")), "dc": rnd(r.get("d_cur")), "gn": rnd(r.get("g_next")), "gc": rnd(r.get("g_cur")),
            "tn": r.get("turn_next", False), "src": r.get("src", ""), "ct": r.get("cons_t"),
            "op": {str(k): v for k, v in sorted((r.get("op") or {}).items()) if year - 2 <= k <= year + 2},
            "gr": grade(r, year) if s["bull"] else None, "fresh": fresh,
            "lv": lv, "msg": msg, "rk": (r.get("srank") or {}).get("rank"),
            "tk": (r.get("trank") or {}).get("rank"), "tn2": (r.get("trank") or {}).get("theme"),
            "nw": s["bull"] and s["bull_weeks"] <= MAX_NEW_WEEKS,
            "d1": r["_d"][-1], "cl": [round(v) for v in r["_c"]],
        })
    short = [{"c": c, "n": r["name"], "s": r.get("sector", ""), "d1": r["_d"][-1], "cl": [round(v) for v in r["_c"]],
              "rs4": rnd(r.get("rs4")), "rs13": rnd(r.get("rs13")), "mk": r.get("mkt", "KS"),
              **{k: (round(v) if isinstance(v, float) else v) for k, v in r["short"].items()}}
             for c, r in (res.get("short") or {}).items()]
    return {
        "made": now().strftime("%Y-%m-%d %H:%M"), "date": state["date"], "partial": is_partial(state["date"]), "year": year,
        "rule": {"min_cap": MIN_CAP, "new_weeks": MAX_NEW_WEEKS, "cand_weeks": CAND_WEEKS, "top": TOP_SECTOR,
                 "min_sector": MIN_SECTOR_STOCKS, "min_theme": MIN_THEME_STOCKS},
        "tranks": sorted(({"s": s["theme"], "n": s["n"], "med": round(s["med"], 1), "bull": s["bull"], "rank": s["rank"]}
                          for s in (res.get("tranks") or {}).values()), key=lambda x: x["rank"]),
        "ranks": sorted(({"s": s["sector"], "n": s["n"], "med": round(s["med"], 1), "bull": s["bull"], "rank": s["rank"],
                          "prev": (state.get("prev_ranks") or {}).get(s["sector"])} for s in res["ranks"].values()),
                        key=lambda x: x["rank"]),
        "wk": wk, "watch": res["watch"], "short": short, "rows": out_rows,
    }


def save(text: str, state: dict) -> list[Path]:
    OUT_DIR.mkdir(exist_ok=True)
    day = f"{state['date'][:4]}-{state['date'][4:6]}-{state['date'][6:]}"
    md = f"# 주간 주도주 점검 {day}\n\n```\n{text}\n```\n"
    paths = [OUT_DIR / "latest.md", OUT_DIR / f"{day}.md", STATE_FILE]
    paths[0].write_text(md, encoding="utf-8")
    paths[1].write_text(md, encoding="utf-8")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=0), encoding="utf-8")
    return paths


def git(*a: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=120, check=check)


def publish(day: str) -> str:
    if not git("remote", check=False).stdout.strip():
        return "건너뜀: origin 없음"
    git("add", "leader_screen")
    if not git("diff", "--cached", "--name-only").stdout.strip():
        return "변경 없음"
    git("commit", "-m", f"주간 주도주 점검 {day}")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    git("pull", "--rebase", "origin", branch, check=False)
    git("push", "-u", "origin", branch)
    return "GitHub 업로드 완료"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-send", action="store_true", help="텔레그램을 보내지 않는다")
    ap.add_argument("--no-publish", action="store_true", help="결과를 커밋·푸시하지 않는다")
    ap.add_argument("--limit", type=int, help="시총 상위 N종목만 (시험용)")
    ap.add_argument("--cons-only", action="store_true", help="컨센서스 캐시(cons_pc.json)만 채운다 (회사 PC 실행기)")
    ap.add_argument("--cons-budget", type=int, default=2000, help="--cons-only 한 번에 받을 최대 종목 수")
    a = ap.parse_args()
    if a.cons_only:
        return cons_only(a.cons_budget)
    res = scan(a.limit)
    if not res["rows"]:
        print("주봉을 하나도 받지 못했습니다", file=sys.stderr)
        return 1
    text, state = compose(res, load_state())
    print(text)
    save(text, state)
    JSON_FILE.write_text(json.dumps(export(res, state), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    if not a.no_send:
        send_telegram(text)
        print("텔레그램 전송 완료")
    if not a.no_publish:
        print(publish(state["date"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
