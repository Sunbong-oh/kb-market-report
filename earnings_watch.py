"""실적 속보 자동 감시 (늘 떠 있는 실시간 수급 작업 live_snapshot.py 가 10분마다 실행. earnings-watch.yml 은 수동 실행용).

대상: 증시 캘린더(calendar/YYYY-MM.json)의 어제·오늘 실적 중 ★ 핵심 표시 종목 + 주요 반도체 회사.
감지:
- 국내: 네이버 공시 목록에 그날 이후 '실적' 공시가 올라오면
- 해외: 야후 파이낸스 뉴스에 그날 이후 실적 발표 기사(reports/beats/misses/raises…)가 나오면
감지되면 텔레그램(TELEGRAM_CHAT_ID, 내 채팅)으로 한 번 알리고, out/earnings.json 을 만들어
워크플로가 earnings-live 브랜치에 올린다 → 홈페이지가 실시간으로 읽어 '실적 속보' 카드로 보여준다.
수치(예상치)는 컨센서스(나스닥 EPS·네이버 매출/영업이익)와 기사 제목으로 보여주고, 상세 분석은 하지 않는다.

  python earnings_watch.py            # 감지 → out/earnings.json, out/messages.json, out/report_queue.json(요약 보고서 대상)
  python earnings_watch.py --send     # out/messages.json 텔레그램 발송 (브랜치 푸시 성공 뒤)
  python earnings_watch.py --dry 2026-10-14T15:20   # 그 시각 기준으로 감지만 (발송·저장 없음)
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import kr_surge
import market_calendar as mc
import surge_report

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
SITE = "https://sunbong-oh.github.io/market-dashboard/"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
      "Referer": "https://m.stock.naver.com/"}

# 캘린더 이름 → (영문 검색어, 나스닥 심볼). 반도체는 ★가 없어도 감시한다.
FOREIGN = {
    "ASML": ("ASML", "ASML"), "TSMC": ("TSMC", "TSM"), "마이크론": ("Micron", "MU"), "엔비디아": ("Nvidia", "NVDA"),
    "브로드컴": ("Broadcom", "AVGO"), "AMD": ("AMD", "AMD"), "인텔": ("Intel", "INTC"), "퀄컴": ("Qualcomm", "QCOM"),
    "램리서치": ("Lam Research", "LRCX"), "어플라이드머티리얼즈": ("Applied Materials", "AMAT"), "KLA": ("KLA", "KLAC"),
    "텍사스인스트루먼트": ("Texas Instruments", "TXN"), "ARM": ("Arm Holdings", "ARM"), "도쿄일렉트론": ("Tokyo Electron", None),
    "샌디스크": ("Sandisk", "SNDK"), "웨스턴디지털": ("Western Digital", "WDC"), "슈퍼마이크로": ("Super Micro", "SMCI"),
    "테슬라": ("Tesla", "TSLA"), "알파벳": ("Alphabet", "GOOGL"), "구글": ("Alphabet", "GOOGL"), "마이크로소프트": ("Microsoft", "MSFT"),
    "메타": ("Meta", "META"), "애플": ("Apple", "AAPL"), "아마존": ("Amazon", "AMZN"), "넷플릭스": ("Netflix", "NFLX"),
    "오라클": ("Oracle", "ORCL"), "팔란티어": ("Palantir", "PLTR"),
}
# 미국 외 본국 상장 (야후 심볼, 시장 이름) — 실적 후 주가 반응을 함께 본다
HOME = {"ASML": ("ASML.AS", "암스테르담"), "TSMC": ("2330.TW", "대만"), "도쿄일렉트론": ("8035.T", "도쿄")}
DOMESTIC = {"삼성전자": "005930", "SK하이닉스": "000660", "한미반도체": "042700", "삼성전기": "009150", "LG에너지솔루션": "373220",
            "삼성SDI": "006400", "현대차": "005380", "기아": "000270", "NAVER": "035420", "카카오": "035720", "LG전자": "066570",
            "삼성바이오로직스": "207940", "셀트리온": "068270", "POSCO홀딩스": "005490", "DB하이텍": "000990", "리노공업": "058470"}
SEMI = {"ASML", "TSMC", "마이크론", "엔비디아", "브로드컴", "AMD", "인텔", "퀄컴", "램리서치", "어플라이드머티리얼즈", "KLA",
        "텍사스인스트루먼트", "ARM", "도쿄일렉트론", "샌디스크", "웨스턴디지털", "삼성전자", "SK하이닉스", "한미반도체", "DB하이텍", "리노공업"}

PREVIEW = re.compile(r"preview|expect|ahead of|what to watch|to report|will report|set to|due to|options|implied|week ahead|"
                     r"this week|should you|how to play|before (?:its |the )?earnings|on deck|look for|watch for|could|calendar|"
                     r"chatter|rumou?r|\?|\bbefore\b|\btarget\b|stocks? (?:fall|rise|drop|jump)", re.I)  # 10/23 'Intel Stocks Fall 5.74% With a Lower Target Before O…' 오탐
# 실적 기사로 보려면 실적 단어 + 결과 동사가 함께 있어야 한다 ('ASML Raises Sales Forecast', 'ASML reports €11.7 billion net sales')
EARN_WORD = re.compile(r"\b(?:Q[1-4]|quarter(?:ly)?|earnings|results|revenue|sales|profit|EPS|net income|outlook|forecast|guidance)\b", re.I)
RESULT = re.compile(r"\b(?:reports?|reported|posts?|posted|beats?|miss(?:es|ed)?|tops?|topped|raises?|raised|lifts?|lifted|"
                    r"cuts?|lowers?|lowered|surpass\w*|exceed\w*|falls? short|boosts?|hikes?|trims?|slashes)\b", re.I)
NOW = datetime.now(KST)  # run()에서 기준 시각으로 바꾼다 (--dry 재현용: 그 뒤 기사는 안 본다)
KO_PREVIEW = re.compile(r"전망|예상|앞두고|기대|추정|컨센|프리뷰|관전|주목")


def get(url: str, raw: bool = False):
    try:
        b = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15).read().decode("utf-8", "replace")
        return b if raw else json.loads(b)
    except Exception as e:
        print("  조회 실패:", url[:90], type(e).__name__, e, flush=True)
        return None


def name_of(item: str) -> str:
    """'★테슬라(키움 28일)' → '테슬라', '★삼성전자 3Q 잠정실적(…)' → '삼성전자'."""
    return re.split(r"[\s(]", item.lstrip("★").strip(), maxsplit=1)[0]


def targets(now: datetime) -> list[dict]:
    """어제·오늘 캘린더 실적 중 감시 대상. 해외(미국 장후)는 한국 다음 날 새벽에 나오므로 어제 것도 본다."""
    out, today = [], now.date()
    for d in (today - timedelta(days=1), today):
        day = (mc._month(d).get("days") or {}).get(d.isoformat()) or {}
        for field in ("earnings_kr", "earnings_us"):
            for item in day.get(field) or []:
                nm = name_of(item)
                if not (item.startswith("★") or nm in SEMI):
                    continue
                if nm in DOMESTIC or (field == "earnings_kr" and nm not in FOREIGN):
                    if nm not in DOMESTIC:
                        print("  종목코드 모름:", nm)
                        continue
                    out.append({"key": f"{d:%Y%m%d}-{nm}", "day": d.isoformat(), "name": nm, "item": item, "kr": True, "code": DOMESTIC[nm]})
                elif nm in FOREIGN:
                    q, sym = FOREIGN[nm]
                    out.append({"key": f"{d:%Y%m%d}-{nm}", "day": d.isoformat(), "name": nm, "item": item, "kr": False, "q": q, "sym": sym})
                else:
                    print("  영문 이름 모름:", nm)
    # 같은 회사가 이틀 연속 적혀 있으면(예: 확정실적) 둘 다 따로 본다. 감시 기간: 그날 0시 ~ 다음 날 18시
    return [t for t in out if now < datetime.fromisoformat(t["day"]).replace(tzinfo=KST) + timedelta(days=1, hours=18)]


def since(t: dict) -> datetime:
    return datetime.fromisoformat(t["day"]).replace(tzinfo=KST)


def google_ko(query: str, after: datetime, n: int = 3) -> list[dict]:
    b = get("https://news.google.com/rss/search?q=" + urllib.parse.quote(query + " when:2d") + "&hl=ko&gl=KR&ceid=KR:ko", raw=True)
    out = []
    try:
        for it in ET.fromstring(b or "<rss/>").iter("item"):
            title, src = it.findtext("title") or "", it.findtext("source") or ""
            dt = parsedate_to_datetime(it.findtext("pubDate")).astimezone(KST)
            title = re.sub(r"\s+-\s+[^-]+$", "", title).strip()
            if after <= dt <= NOW and not KO_PREVIEW.search(title):
                out.append({"t": title, "u": it.findtext("link") or "", "o": src, "dt": dt.strftime("%m/%d %H:%M")})
    except ET.ParseError:
        pass
    out.sort(key=lambda a: a["dt"], reverse=True)
    return out[:n]


def detect_foreign(t: dict) -> dict | None:
    after = since(t)
    key = t["q"].split()[0].lower()
    hits, seen = [], set()
    news = []
    for q in (t["sym"] or t["q"], t["q"] + " earnings"):  # 심볼 검색만으로는 보도자료가 빠질 때가 있다
        j = get("https://query2.finance.yahoo.com/v1/finance/search?q=" + urllib.parse.quote(q) + "&newsCount=20&quotesCount=0") or {}
        news += [n for n in j.get("news") or [] if n.get("uuid") not in seen and not seen.add(n.get("uuid"))]
    for n in news:
        title = n.get("title") or ""
        dt = datetime.fromtimestamp(n.get("providerPublishTime") or 0, KST)
        if not after <= dt <= NOW or key not in title.lower() or PREVIEW.search(title) or not (RESULT.search(title) and EARN_WORD.search(title)):
            continue
        hits.append({"t": title, "u": n.get("link") or "", "o": n.get("publisher") or "", "dt": dt.strftime("%m/%d %H:%M")})
    ko = google_ko(f"{t['name']} 실적", after, 6)
    # 한국 기사로도 감지: 회사명 + 분기/실적 + 매출·영업이익·가이던스 + 숫자
    ko_hits = [a for a in ko if t["name"].lower() in a["t"].lower()
               and re.search(r"(?:분기|실적).{0,25}(?:매출|영업이익|순이익|EPS|가이던스|전망치)", a["t"]) and re.search(r"\d", a["t"])]
    if not hits and len(ko_hits) < 2:
        return None
    hits.sort(key=lambda a: a["dt"])
    cons = []
    if t["sym"]:
        for d in (t["day"], (date.fromisoformat(t["day"]) + timedelta(days=1)).isoformat()):
            rows = ((get(f"https://api.nasdaq.com/api/calendar/earnings?date={d}") or {}).get("data") or {}).get("rows") or []
            r = next((x for x in rows if x.get("symbol") == t["sym"]), None)
            if r:
                if r.get("epsForecast"):
                    cons.append(f"EPS 컨센서스 {r['epsForecast']} ({r.get('noOfEsts') or '?'}명, 나스닥)")
                if r.get("eps"):
                    cons.append(f"EPS 발표 {r['eps']}" + (f" (서프라이즈 {float(r['surprise']):+.1f}%)" if r.get("surprise") else ""))
                break
    first = min([a["dt"] for a in hits] + [a["dt"] for a in ko_hits])
    return {"first": first, "en": hits[-3:][::-1], "ko": ko[:3], "cons": cons}


def naver_consensus(code: str) -> list[str]:
    j = get(f"https://m.stock.naver.com/api/stock/{code}/finance/quarter") or {}
    info = j.get("financeInfo") or {}
    col = next((c for c in info.get("trTitleList") or [] if c.get("isConsensus") == "Y"), None)
    if not col:
        return []
    out = []
    for row in info.get("rowList") or []:
        if row.get("title") in ("매출액", "영업이익"):
            v = ((row.get("columns") or {}).get(col["key"]) or {}).get("value") or ""
            try:
                eok = float(v.replace(",", ""))
                out.append(f"{row['title']} {eok / 10000:,.1f}조" if eok >= 10000 else f"{row['title']} {eok:,.0f}억")
            except ValueError:
                pass
    return [f"{col['title'].rstrip('.')} 컨센서스(네이버): " + " · ".join(out)] if out else []


def detect_domestic(t: dict) -> dict | None:
    after = since(t)
    rows = get(f"https://m.stock.naver.com/api/stock/{t['code']}/disclosure?pageSize=10&page=1") or []
    hits = [r for r in rows if "실적" in (r.get("title") or "")
            and after <= datetime.fromisoformat(r["datetime"]).replace(tzinfo=KST) <= NOW]
    disc = None
    if hits:
        r = hits[-1]
        disc = {"t": r["title"], "u": f"https://m.stock.naver.com/domestic/stock/{t['code']}/disclosure",
                "o": "공시", "dt": datetime.fromisoformat(r["datetime"]).strftime("%m/%d %H:%M")}
    news = []
    for blk in get(f"https://m.stock.naver.com/api/news/stock/{t['code']}?pageSize=20&page=1") or []:
        for a in blk.get("items") or []:
            dt = datetime.strptime(a["datetime"], "%Y%m%d%H%M").replace(tzinfo=KST)
            title = html.unescape(a.get("titleFull") or a.get("title") or "")
            if after <= dt <= NOW and re.search(r"실적|영업이익|영업익|매출", title) and not KO_PREVIEW.search(title):
                news.append({"t": title, "u": a.get("mobileNewsUrl") or "", "o": a.get("officeName") or "", "dt": dt.strftime("%m/%d %H:%M")})
    news.sort(key=lambda a: a["dt"], reverse=True)
    # 확정실적처럼 공시 제목에 '실적'이 없을 때: 그날 실적 발표 기사가 2건 이상이면 발표로 본다
    done = [a for a in news if re.search(r"(?:영업이익|영업익|매출|순이익).{0,12}\d[\d.,]*\s*(?:조|억)", a["t"])]
    if not disc and len(done) < 2:
        return None
    first = disc["dt"] if disc else min(a["dt"] for a in done)
    return {"first": first, "en": [disc] if disc else [], "ko": news[:3], "cons": naver_consensus(t["code"])}


LATE_DETECT = timedelta(hours=3)  # 발표 후 이보다 늦게 감지되면 텔레그램은 보내지 않는다
LATE_REACT = timedelta(hours=2)   # 첫 정규장 마감 후 이보다 늦게 확인되면 주가 반응 알림은 보내지 않는다
CUR = {"USD": "$", "EUR": "€", "TWD": "NT$", "JPY": "¥", "KRW": ""}


def fmt_px(v: float, cur: str | None) -> str:
    sign = CUR.get(cur or "", "")
    return f"{sign}{v:,.0f}" + ("원" if cur == "KRW" else "") if v >= 1000 and cur in ("KRW", "JPY", "TWD") else f"{sign}{v:,.2f}"


def yahoo_reaction(sym: str, label: str, since: datetime) -> dict | None:
    """야후 차트(5일·5분, 장전·시간외 포함)로 '발표 전 종가 대비' 등락과 지금 세션, 발표 후 첫 정규장 종가 등락."""
    j = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=5m&includePrePost=true") or {}
    try:
        r = j["chart"]["result"][0]
    except (KeyError, IndexError, TypeError):
        return None
    closes = r["indicators"]["quote"][0].get("close") or []
    pts = [(t, c) for t, c in zip(r.get("timestamp") or [], closes) if c is not None]
    tp = r["meta"].get("tradingPeriods") or {}
    reg = tp.get("regular") if isinstance(tp, dict) else tp
    periods = sorted((p[0]["start"], p[0]["end"]) for p in reg or [] if p)
    if not pts or not periods:
        return None
    s_ts, n_ts = since.timestamp(), NOW.timestamp()
    pts = [(t, c) for t, c in pts if t <= n_ts]
    if not pts:
        return None

    def close_of(p):
        v = [c for t, c in pts if p[0] <= t <= p[1]]
        return v[-1] if v else None
    if any(p[0] <= s_ts < p[1] for p in periods):  # 정규장 중 발표 → 발표 시점 가격 기준
        v = [c for t, c in pts if t <= s_ts]
        ref, ref_l = (v[-1] if v else None), "발표 시점"
    else:
        done = [p for p in periods if p[1] <= s_ts]
        ref, ref_l = (close_of(done[-1]) if done else None), "발표 전 종가"
    t, price = pts[-1]
    when = datetime.fromtimestamp(t, KST).strftime("%m/%d %H:%M")
    cur = r["meta"].get("currency")
    if t < s_ts:  # 발표 뒤 아직 거래가 없음 (예: ASML 14시 발표 → 미국 장전 거래는 17시부터)
        return {"l": label, "s": "발표 후 거래 전", "t": when, "p": fmt_px(price, cur), "c": None, "ref": ref_l, "d1": None}
    i = max((k for k, p in enumerate(periods) if p[0] <= t), default=None)
    if i is not None and t < periods[i][1]:
        sess = "정규장"
    elif "." in sym:
        sess = "종가"
    elif i is not None and t - periods[i][1] <= 4 * 3600 + 600:
        sess = "애프터마켓"
    else:
        sess = "프리마켓"
    d1p = next((p for p in periods if p[0] >= s_ts and p[1] <= n_ts), None)  # 발표 후 첫 정규장 (끝난 것)
    d1 = close_of(d1p) if d1p else None
    pct = lambda v: round((v / ref - 1) * 100, 2) if ref and v else None
    d1t = datetime.fromtimestamp(d1p[1], KST).isoformat() if d1p else None
    return {"l": label, "s": sess, "t": when, "p": fmt_px(price, cur), "c": pct(price), "ref": ref_l, "d1": pct(d1), "d1t": d1t}


def naver_reaction(code: str, label: str, since: datetime) -> dict | None:
    j = get(f"https://m.stock.naver.com/api/stock/{code}/basic") or {}
    try:
        price, chg = float(j["closePrice"].replace(",", "")), float(j["fluctuationsRatio"])
    except (KeyError, ValueError, AttributeError):
        return None
    open_ = j.get("marketStatus") == "OPEN"
    # 장 마감(15:30) 뒤 발표면 오늘 등락은 발표 전 → 다음 거래일부터 반응
    d1_day = since.date() if since.strftime("%H%M") < "1530" else since.date() + timedelta(days=1)
    while d1_day.weekday() >= 5:
        d1_day += timedelta(days=1)
    if NOW.date() < d1_day:
        return {"l": label, "s": "발표 후 정규장 전", "t": NOW.strftime("%m/%d %H:%M"), "p": f"{price:,.0f}원", "c": None, "ref": "전일 종가", "d1": None}
    d1 = chg if NOW.date() == d1_day and not open_ and NOW.strftime("%H%M") >= "1535" else None
    d1t = datetime.combine(d1_day, datetime.min.time()).replace(hour=15, minute=30, tzinfo=KST).isoformat() if d1 is not None else None
    return {"l": label, "s": "장중" if open_ else "종가", "t": NOW.strftime("%m/%d %H:%M"), "p": f"{price:,.0f}원", "c": chg, "ref": "전일 종가",
            "d1": d1, "d1t": d1t}


def reactions(it: dict) -> list[dict]:
    since = datetime.fromisoformat(it["first_iso"])
    if it.get("kr"):
        r = naver_reaction(it["code"], it["name"], since)
        return [r] if r else []
    out = []
    if it.get("sym"):
        out.append(yahoo_reaction(it["sym"], f"{it['name']}(미국 {it['sym']})", since))
    if it["name"] in HOME:
        hs, market = HOME[it["name"]]
        out.append(yahoo_reaction(hs, f"{it['name']}({market})", since))
    return [r for r in out if r]


def px_line(r: dict) -> str:
    s = f"{r['l']} {r['s']}({r.get('t', '')}) {r['p']}"
    if r.get("c") is not None:
        s += f" ({r['ref']} 대비 {r['c']:+.2f}%)"
    if r.get("d1") is not None:
        s += f" · 발표 후 첫 정규장 {r['d1']:+.2f}%"
    return s


def message(t: dict, res: dict) -> str:
    lines = [f"📊 실적 발표 · {t['name']}", f"(캘린더: {t['item'].lstrip('★')} · {t['day'][5:].replace('-', '/')})", ""]
    lines += [f"▶ {c}" for c in res["cons"]]
    lines += [f"📈 {px_line(r)}" for r in res.get("px") or []]
    if res["cons"] or res.get("px"):
        lines.append("")
    for a in res["en"] + res["ko"]:
        lines.append(f"• {a['t']} ({a['o']} {a['dt']})")
    lines += ["", f"홈페이지: {SITE}"]
    return "\n".join(lines)


def merge_px(old: list | None, new: list) -> list:
    """새로 받은 주가로 바꾸되, 한 번 잡은 '발표 후 첫 정규장' 등락은 유지한다 (날이 지나면 다시 못 구하므로)."""
    if not new:
        return old or []
    prev = {r["l"]: r for r in old or []}
    for r in new:
        if r.get("d1") is None and prev.get(r["l"], {}).get("d1") is not None:
            r["d1"], r["d1t"] = prev[r["l"]]["d1"], prev[r["l"]].get("d1t")
    return new


# ---------- 국내 영업이익 급증 (DART 잠정실적 공시) ----------
SURGE_FROM, SURGE_TO = "0730", "1900"  # 공시가 올라오는 시간대에만 본다


KR_DONE: dict[str, list[str]] = {}  # 날짜 → 그날 잠정실적 공시를 낸 회사 이름 (급증 여부와 상관없이)
KR_PRELIM: dict[str, dict] = {}  # 접수번호 → 잠정실적 숫자(억원). 홈페이지 재무제표 공부 › 분기 실적이 바로 쓴다
PSEEN: set[str] = set()  # 잠정실적 숫자를 이미 읽어 본 접수번호 (earnings.json kr_pseen 으로 이어 받는다)
PRELIM_DAYS = 120


def surge_scan(now: datetime, seen: set[str]) -> list[dict]:
    """오늘(이른 아침이면 어제까지) 잠정실적 공시 중 전분기 대비 영업이익이 급증한 종목.
    한 번 본 공시는 seen 에 넣어 다시 본문을 받지 않는다 (10분마다 도는 작업이라 공시 수만큼만 읽는다)."""
    if now.weekday() >= 5 or not (SURGE_FROM <= now.strftime("%H%M") <= SURGE_TO):
        return []
    days = [now.strftime("%Y%m%d")]
    if now.strftime("%H%M") < "1000":  # 어제 장 마감 뒤 올라온 공시도 한 번 더 본다
        days.append((now - timedelta(days=1)).strftime("%Y%m%d"))
    out = []
    for day in days:
        try:
            allrows = kr_surge.list_day(day)
        except Exception as e:
            print("  공시 목록 실패:", day, type(e).__name__, e, flush=True)
            continue
        KR_DONE[f"{day[:4]}-{day[4:6]}-{day[6:]}"] = sorted({r["corp"] for r in allrows if r.get("corp")})
        for r in allrows:
            if r["rcp"] in seen and r["rcp"] in PSEEN:
                continue
            new = r["rcp"] not in seen
            seen.add(r["rcp"])
            PSEEN.add(r["rcp"])
            try:
                n = kr_surge.numbers(r["rcp"])
                pr = kr_surge.prelim(r, day, n) if n else None
                if pr:
                    pr["code"] = kr_surge.code_of(r["corp"])
                    KR_PRELIM[r["rcp"]] = pr
                s = kr_surge.check(r, day, n=n) if new and n else None
            except Exception as e:
                print("  공시 본문 실패:", r["corp"], type(e).__name__, e, flush=True)
                continue
            if s:
                out.append(s)
                print("  영업이익 급증:", s["name"], s["code"], " / ".join(kr_surge.summary(s)), flush=True)
    return one_per_code(out)


def one_per_code(rows: list[dict]) -> list[dict]:
    """같은 회사가 같은 실적을 '연결'과 '별도'로 두 번 공시하면(예: 안랩) 연결 하나만 남긴다."""
    best: dict[str, dict] = {}
    for s in rows:
        b = best.get(s["code"])
        if not b or ("연결" in s["title"] and "연결" not in b["title"]):
            best[s["code"]] = s
    return list(best.values())


def prelim_lines(p: dict, code: str) -> list[str]:
    """실적 속보 카드(캘린더 ★ 국내 종목)에 넣을 실제 발표 숫자: 컨센서스 대비 · 전분기 · 전년 동기."""
    eo = lambda v: "-" if v is None else (f"{v / 10000:,.1f}조" if abs(v) >= 10000 else f"{v:,.0f}억")
    pct = lambda a, b: f"{(a / b - 1) * 100:+.1f}%" if a is not None and b and b > 0 else None
    cons = kr_surge.consensus(code, p["q"]) or {}
    out = []
    for lab, k in (("영업이익", "op"), ("매출", "sales")):
        now, prev, yoy = (p.get(k) or [None, None, None])[:3]
        if now is None:
            continue
        c = kr_surge.vs_cons(now, cons.get(k))
        line = f"{lab} {eo(now)}" + (f" · 컨센서스 {eo(cons[k])} 대비 {c[0]}" + (f" [{c[1]}]" if k == "op" else "") if c else "")
        line += " (" + " · ".join(x for x in (f"전분기 대비 {pct(now, prev)}" if pct(now, prev) else "",
                                             f"전년 동기 대비 {pct(now, yoy)}" if pct(now, yoy) else "") if x) + ")"
        out.append(line.replace(" ()", ""))
    if out:
        src = f"컨센서스 {kr_surge.CONS_SRC}" if cons else "컨센 없음"
        out.append(f"{p['q']} 잠정실적({'연결' if p.get('consol') else '별도'}) · DART {p['day'][5:].replace('-', '/')} 공시 · {src}")
    return out


SHOCK = "[어닝 쇼크]"  # 이 판정이 붙은 '영업이익 급증' 종목은 카드·알림을 내지 않는다


def tg_tag(line: str) -> str:
    """텔레그램은 글자색을 못 쓰므로 컨센 판정 앞에 색 동그라미: 서프라이즈 🔴 · 쇼크 🔵 · 부합은 그대로."""
    return line.replace("[어닝 서프라이즈]", "🔴[어닝 서프라이즈]").replace("[어닝 쇼크]", "🔵[어닝 쇼크]")


def surge_message(it: dict) -> str:
    title = "🚀 국내 실적 급증" if it.get("head", "영업이익 급증") == "영업이익 급증" else "🎯 국내 어닝 서프라이즈"
    lines = [f"{title} · {it['name']}({it['code']})", it["item"], ""]
    lines += [f"▶ {tg_tag(c)}" for c in it["cons"]]
    lines += [f"📈 {px_line(r)}" for r in it.get("px") or []]
    lines += [""] + [f"• {a['t']} ({a['o']} {a['dt']})" for a in it["news"]]
    if it.get("report"):
        lines += ["", f"📑 실시간 작성된 종목 보고서 (5~10분 뒤 열림) <-- 터치!!: {it['report']}"]
    return "\n".join(lines + ["", f"홈페이지: {SITE}"])


def previous() -> dict:
    r = subprocess.run(["git", "show", "origin/earnings-live:earnings.json"], cwd=ROOT, capture_output=True)
    try:
        return json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 else {}
    except ValueError:
        return {}


# ---- 전략 검증: '영업이익 급증' 알림이 간 시각에 사서 5분 뒤 팔았다면? (홈페이지 /lab/ 에 쓴다) ----
# 메시지 시각(알림을 보낸 감시 시각) 다음 1분봉 시가에 사고, 그 5분 뒤 1분봉 시가에 판다.
# 장 시작 전 메시지는 09:00 시가에 사서 09:05 시가에 판 것으로 보고, 15:20 이후 메시지는 매매하지 않는다.
# 네이버 1분봉은 2주쯤 지나면 받을 수 없어서, 알림이 갈 때마다 여기서 계산해 earnings.json 의 strategy 에 쌓는다.
STRAT_KEEP = timedelta(days=400)
STRATEGY_ON = False  # 2026-10-27 사용자 요청으로 멈춤 (돌파매매 전략으로 바꿀 예정). 다시 켜면 True
MINUTE_URL = "https://api.stock.naver.com/chart/domestic/item/{code}/minute?startDateTime={a}&endDateTime={b}"


def _bar_at(bars: list[dict], hhmm: str) -> dict | None:
    """hhmm 이후(같은 분 포함) 첫 1분봉 (거래가 없던 분은 건너뛴다)."""
    for b in bars:
        if str(b.get("localDateTime", ""))[8:12] >= hhmm and b.get("openPrice"):
            return b
    return None


def strategy_trade(e: dict) -> dict | None:
    """매수·매도 가격과 수익률. 아직 계산할 수 없으면 None, 매매하지 않는 경우는 skip 을 담아 돌려준다."""
    sent = datetime.fromisoformat(e["sent"])
    hm = sent.strftime("%H%M")
    if hm >= "1520":
        return {"skip": "장 마감 무렵·뒤 알림이라 매매 안 함"}
    buy = sent + timedelta(minutes=1) if hm >= "0900" else sent.replace(hour=9, minute=0)
    if hm < "0900":
        e["note"] = "장 시작 전 알림 → 09:00 시가 매수"
    sell = buy + timedelta(minutes=5)
    if NOW < sell + timedelta(minutes=2):
        return None
    day = buy.strftime("%Y%m%d")
    bars = get(MINUTE_URL.format(code=e["code"], a=day + buy.strftime("%H%M"), b=day + (sell + timedelta(minutes=10)).strftime("%H%M"))) or []
    b, s = _bar_at(bars, buy.strftime("%H%M")), _bar_at(bars, sell.strftime("%H%M"))
    if not b or not s:
        return {"skip": "그 시각 체결 없음(분봉 없음)"} if NOW - sent > timedelta(hours=2) else None
    bp, sp = float(b["openPrice"]), float(s["openPrice"])
    return {"buy": bp, "sell": sp, "buy_t": str(b["localDateTime"])[8:12], "sell_t": str(s["localDateTime"])[8:12],
            "ret": round((sp / bp - 1) * 100, 2)}


# 이 기록을 만들기 전(10/22~23)에 나간 알림: 1분봉이 남아 있는 동안(11월 초까지) 한 번 계산해 넣는다
STRAT_SEED = [
    ("KR-20261022800044", "삼성E&A", "028050", "2026-10-22T08:18+09:00", "2026-10-22T08:20+09:00", "영업이익 5,006억 · 전분기 2,731억 대비 +83.3%"),
    ("KR-20261022800200", "LG디스플레이", "034220", "2026-10-22T13:22+09:00", "2026-10-22T13:30+09:00", "영업이익 2,506억 (전분기 적자 → 흑자전환)"),
    ("KR-20261023800177", "부광약품", "003000", "2026-10-23T09:18+09:00", "2026-10-23T09:20+09:00", "영업이익 22억 · 전분기 14억 대비 +53.3%"),
    ("KR-20261023900330", "한솔아이원스", "114810", "2026-10-23T11:17+09:00", "2026-10-23T11:20+09:00", "영업이익 124억 · 전분기 66억 대비 +88.7%"),
]


def strategy_update(old: list, items: dict, now: datetime) -> list:
    """국내 '영업이익 급증' 알림마다 매매 결과를 붙여 쌓는다 (최근 400일). 멈춤(STRATEGY_ON=False)이면 쌓인 기록을 그대로 둔다."""
    if not STRATEGY_ON:
        return old or []
    ev = {e["key"]: e for e in old or []}
    for key, name, code, disclosed, sent, head in STRAT_SEED:
        ev.setdefault(key, {"key": key, "name": name, "code": code, "disclosed": disclosed, "sent": sent, "head": head})
    for it in items.values():
        if not (it.get("surge") and it.get("kr") and it.get("code") and it.get("detected") and it.get("first_iso")):
            continue
        sent = datetime.strptime(it["detected"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        first = datetime.fromisoformat(it["first_iso"])
        if sent - first > LATE_DETECT or it["key"] in ev:  # 늦게 감지돼 알림이 나가지 않은 것은 뺀다
            continue
        ev[it["key"]] = {"key": it["key"], "name": it["name"], "code": it["code"], "disclosed": first.isoformat(timespec="minutes"),
                         "sent": sent.isoformat(timespec="minutes"), "head": " · ".join((it.get("cons") or [])[:1])}
    for e in ev.values():
        if "ret" in e or "skip" in e or now - datetime.fromisoformat(e["sent"]) > timedelta(days=14):
            continue
        try:
            r = strategy_trade(e)
        except Exception as x:
            print("  전략 검증 계산 실패:", e["name"], type(x).__name__, x, flush=True)
            r = None
        if r:
            e.update(r)
            print("  전략 검증:", e["name"], r, flush=True)
    keep = [e for e in ev.values() if now - datetime.fromisoformat(e["sent"]) <= STRAT_KEEP]
    return sorted(keep, key=lambda e: e["sent"], reverse=True)


QUICK_URL = "https://raw.githubusercontent.com/Sunbong-oh/market-dashboard/earnings-quick/earnings.json"
_quick: dict = {}


def quick_announced(t: dict, now: datetime) -> bool:
    """홈페이지(market-dashboard) ⚡ 실적 발표 감지(SEC 공시)가 이미 텔레그램으로 알린 미국 회사인가.
    2026-12-18 사용자 요청(같은 실적 알림이 여러 통 온다): 그랬으면 여기서는 텔레그램을 보내지 않고 홈페이지만 갱신한다.
    목록을 못 읽으면 False (보내는 쪽으로)."""
    if t["kr"] or not t.get("sym"):
        return False
    if "items" not in _quick:
        try:
            with urllib.request.urlopen(urllib.request.Request(QUICK_URL, headers=UA), timeout=15) as r:
                _quick["items"] = json.loads(r.read().decode("utf-8")).get("items") or []
        except Exception as e:
            print("  ⚡ 실적 감지 목록 읽기 실패:", type(e).__name__, flush=True)
            _quick["items"] = []
    for i in _quick["items"]:
        try:
            at = datetime.fromisoformat(i["first_iso"])
        except (KeyError, TypeError, ValueError):
            continue
        if i.get("sym") == t["sym"] and timedelta(0) <= now - at <= timedelta(hours=36):
            return True
    return False


def run(now: datetime, dry: bool = False) -> None:
    global NOW
    NOW = now
    _quick.clear()
    old = {} if dry else previous()
    items = {i["key"]: i for i in old.get("items") or []
             if now - datetime.fromisoformat(i["day"]).replace(tzinfo=KST) < timedelta(days=3)}
    msgs = []
    for t in targets(now):
        print("감시:", t["key"], flush=True)
        res = detect_domestic(t) if t["kr"] else detect_foreign(t)
        if not res:
            continue
        prev = items.get(t["key"]) or {}
        first_iso = prev.get("first_iso") or datetime.strptime(f"{t['day'][:4]}/{res['first']}", "%Y/%m/%d %H:%M").replace(tzinfo=KST).isoformat()
        it = dict(prev)
        it.update({"key": t["key"], "day": t["day"], "name": t["name"], "item": t["item"].lstrip("★"),
                   "detected": prev.get("detected") or now.strftime("%Y-%m-%d %H:%M"), "first": prev.get("first") or res["first"], "first_iso": first_iso,
                   "kr": t["kr"], "code": t.get("code"), "sym": t.get("sym"),
                   "cons": res["cons"], "news": (res["en"] + res["ko"])[:6], "sent": True})
        it["px"] = merge_px(prev.get("px"), reactions(it))
        items[t["key"]] = it
        if not prev.get("sent"):
            if quick_announced(t, now):
                print("  ⚡ 실적 감지가 이미 알림 → 텔레그램 생략 (홈페이지만 갱신)", flush=True)
            elif now - datetime.fromisoformat(first_iso) <= LATE_DETECT:
                res["px"] = it["px"]
                msgs.append(message(t, res))
            else:  # 발표 뒤 한참 지나서야 감지됨 → 늦은 알림은 보내지 않는다 (홈페이지만 갱신)
                print("  늦게 감지 → 텔레그램 생략", first_iso, flush=True)
        print("  감지:", res["first"], [a["t"][:50] for a in res["en"]], it["px"], flush=True)
    # 국내 잠정실적 공시 중 전분기 대비 영업이익 급증 종목 (캘린더에 없어도 찾아낸다)
    scanned = set(old.get("kr_seen") or [])
    PSEEN.update(old.get("kr_pseen") or [])
    queue = []  # 카드가 나간 종목 → 요약 보고서 작업(surge-report.yml)으로 넘긴다
    for s in surge_scan(now, scanned):
        key = f"KR-{s['rcp']}"
        if SHOCK in kr_surge.cons_line(s):  # 2026-11-04 사용자 요청: 컨센 대비 어닝 쇼크면 카드·텔레그램·보고서 모두 만들지 않는다
            print("  어닝 쇼크 → 카드 생략:", s["name"], s["code"], kr_surge.cons_line(s), flush=True)
            items.pop(key, None)
            continue
        prev = items.get(key) or {}
        at = s.get("at") or now.isoformat(timespec="minutes")
        first_iso = prev.get("first_iso") or datetime.fromisoformat(at).replace(tzinfo=KST).isoformat()
        day = first_iso[:10]
        it = dict(prev)
        it.update({"key": key, "day": day, "name": s["name"], "code": s["code"], "kr": True, "surge": True,
                   "report": prev.get("report") or surge_report.report_url(s["code"]),  # 실시간 작성 종목 보고서 (홈페이지 카드 링크)
                   "icon": "🚀" if s.get("jump", True) else "🎯", "head": "영업이익 급증" if s.get("jump", True) else "어닝 서프라이즈", "note": "공시", "item": f"{s['period']} 잠정실적",
                   "detected": prev.get("detected") or now.strftime("%Y-%m-%d %H:%M"),
                   "first": prev.get("first") or datetime.fromisoformat(at).strftime("%m/%d %H:%M"), "first_iso": first_iso,
                   "cons": kr_surge.summary(s),
                   "news": [{"t": s["title"], "u": s["url"], "o": "공시", "dt": datetime.fromisoformat(at).strftime("%m/%d %H:%M")}],
                   "sent": True})
        it["px"] = merge_px(prev.get("px"), reactions(it))
        items[key] = it
        if not prev.get("sent"):
            if now - datetime.fromisoformat(first_iso) <= LATE_DETECT:
                msgs.append(surge_message(it))
                queue.append(f"{s['code']}:{s['rcp']}")
            else:
                print("  늦게 감지 → 텔레그램 생략", key, first_iso, flush=True)
    # 같은 회사·같은 날 '급증' 카드가 연결·별도로 두 장이면 연결 하나만 (이미 올라간 것도 정리)
    seen_cd: dict[tuple, str] = {}
    for k in sorted((k for k, v in items.items() if v.get("surge")), key=lambda k: ("연결" not in items[k]["news"][0]["t"], k)):
        cd = (items[k].get("code"), items[k].get("day"))
        if cd in seen_cd:
            print("  같은 실적 중복 카드 삭제:", k, "→", seen_cd[cd], flush=True)
            del items[k]
        else:
            seen_cd[cd] = k
    # 캘린더 ★ 국내 종목 카드: 잠정실적 공시가 나왔으면 실제 숫자(컨센서스 대비·전분기·전년 동기)를 맨 위에
    pre_all = {**(old.get("kr_prelim") or {}), **{p["code"]: p for p in sorted(KR_PRELIM.values(), key=lambda x: (x.get("consol", False), x["rcp"])) if p.get("code")}}
    for it in items.values():
        p = pre_all.get(it.get("code") or "")
        if it.get("kr") and not it.get("surge") and p and p["day"] == it["day"]:  # 감시 중엔 매번 컨센서스로 덮이므로 매번 다시
            lines = prelim_lines(p, it["code"])
            if lines:
                it["cons"] = lines + [c for c in it.get("cons") or [] if "컨센서스(네이버)" not in c]
                it["prelim_rcp"] = p["rcp"]
                print("  잠정실적 숫자 반영:", it["name"], lines[0], flush=True)
    # 컨센서스 대비 줄이 없는 '급증' 카드(이 기능 전에 나간 카드)는 잠정실적 숫자로 한 번 채운다
    for it in items.values():
        p = pre_all.get(it.get("code") or "")
        if it.get("surge") and p and p["day"] == it["day"] and not any("컨센" in c for c in it.get("cons") or []):
            s = {"unit": 1.0, "q": p["q"], "consol": p.get("consol", True), "cns": kr_surge.consensus(it["code"], p["q"]),
                 "op": {"now": (p.get("op") or [None])[0]}, "sales": {"now": (p.get("sales") or [None])[0]}}
            it["cons"] = (it.get("cons") or [])[:1] + [kr_surge.cons_line(s)] + (it.get("cons") or [])[1:]
            print("  컨센서스 대비 채움:", it["name"], it["cons"][1], flush=True)
    for k in [k for k, v in items.items() if v.get("surge") and any(SHOCK in c for c in v.get("cons") or [])]:
        print("  어닝 쇼크 카드 삭제:", items[k]["name"], flush=True)
        del items[k]
    # 감시 기간이 끝난 항목도 사흘 동안 주가 반응을 갱신하고, 발표 후 첫 정규장이 끝나면 한 번 알린다
    seen = {t["key"] for t in targets(now)}
    for it in items.values():
        if it["key"] not in seen and it.get("first_iso"):
            it["px"] = merge_px(it.get("px"), reactions(it))
        main = (it.get("px") or [None])[0]
        if main and main.get("d1") is not None and not it.get("react_sent"):
            it["react_sent"] = True
            d1t = main.get("d1t")
            if not d1t or now - datetime.fromisoformat(d1t) > LATE_REACT:  # 마감 뒤 한참 지남 → 늦은 알림 생략
                print("  주가 반응 늦게 확인 → 텔레그램 생략", it["key"], d1t, flush=True)
                continue
            msgs.append("\n".join([f"📈 실적 후 주가 반응 · {it['name']}", ""] + [px_line(r) for r in it["px"]] + ["", f"홈페이지: {SITE}"]))
    # 이미 읽어 본 공시는 적어 두고(최근 것만) 다음 실행 때 본문을 다시 받지 않는다
    # 날짜별 잠정실적 공시 회사 이름: 홈페이지 '오늘의 증시 캘린더'가 이미 발표한 회사를 뺄 때 쓴다 (최근 35일만)
    kr_done = {k: v for k, v in {**(old.get("kr_done") or {}), **KR_DONE}.items()
               if (now.date() - date.fromisoformat(k)).days <= 35}
    strategy = strategy_update(old.get("strategy") or [], items, now)
    # 잠정실적 숫자: 종목코드마다 가장 최근 공시 하나 (최근 PRELIM_DAYS 일)
    pre = pre_all
    kr_prelim = {k: v for k, v in pre.items() if (now.date() - date.fromisoformat(v["day"])).days <= PRELIM_DAYS}
    data = {"updated": now.strftime("%Y-%m-%d %H:%M"), "items": sorted(items.values(), key=lambda i: i["detected"], reverse=True),
            "kr_seen": sorted(scanned)[-800:], "kr_done": dict(sorted(kr_done.items())), "strategy": strategy, "kr_prelim": kr_prelim,
            "kr_pseen": sorted(PSEEN)[-800:]}
    if dry:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        print("\n---\n".join(msgs))
        return
    OUT.mkdir(exist_ok=True)
    # 내용이 바뀌었을 때만 올린다 (updated 시각만 바뀐 건 무시)
    changed = (data["items"] != (old.get("items") or []) or data["kr_seen"] != (old.get("kr_seen") or [])
               or data["kr_done"] != (old.get("kr_done") or {}) or data["strategy"] != (old.get("strategy") or [])
               or data["kr_prelim"] != (old.get("kr_prelim") or {}) or data["kr_pseen"] != (old.get("kr_pseen") or []))
    if changed:
        (OUT / "earnings.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (OUT / "messages.json").write_text(json.dumps(msgs, ensure_ascii=False), encoding="utf-8")
    (OUT / "report_queue.json").write_text(json.dumps(queue), encoding="utf-8")
    print("변경:", changed, "새 알림:", len(msgs))


def send() -> None:
    msgs = json.loads((OUT / "messages.json").read_text(encoding="utf-8")) if (OUT / "messages.json").exists() else []
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    for m in msgs:
        data = urllib.parse.urlencode({"chat_id": chat, "text": m, "disable_web_page_preview": "true"}).encode()
        try:
            r = urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)
            print("텔레그램:", r.status, flush=True)
            continue
        except Exception as e:  # 회사 PC 는 보안 장비가 텔레그램을 막을 수 있다 (2026-11-16 우양피앤엘 알림이 소리 없이 빠짐)
            print("텔레그램 직접 보내기 실패:", type(e).__name__, str(e)[:160], flush=True)
        # GitHub 서버 워크플로가 대신 보낸다
        try:
            g = subprocess.run(["gh", "workflow", "run", "telegram-send.yml", "--ref", "main", "-f", "text=" + m],
                               capture_output=True, timeout=60)
            print("텔레그램 대신 보내기 요청(telegram-send.yml):", g.returncode, g.stderr.decode(errors="replace")[-200:], flush=True)
        except Exception as e:
            print("텔레그램 대신 보내기 요청 실패:", type(e).__name__, e, flush=True)


if __name__ == "__main__":
    if "--send" in sys.argv:
        send()
    elif "--dry" in sys.argv:
        run(datetime.fromisoformat(sys.argv[sys.argv.index("--dry") + 1]).replace(tzinfo=KST), dry=True)
    else:
        run(datetime.now(KST))
