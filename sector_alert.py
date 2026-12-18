"""섹터 급변동 알림 (장중, 늘 떠 있는 실시간 수급 작업 live_snapshot.py 가 1분마다 부른다).

네이버 증권 업종 등락률(약 80개 업종)을 읽어 갑자기 크게 움직이는 업종을 찾고,
텔레그램으로 알린다. 알림이 먼저, 이유는 뒤에 (2026-12-14 사용자 요청: 급변동이 생기면 알림부터 주고 이유를 찾아라).
업종 하나에 텔레그램은 한 통만 (2026-12-17 사용자 요청: 시황 알림이 중복돼 너무 많다 → 섹터 급변동은 한 통으로).
  1단계 알림: 감지하자마자 업종 등락률·많이 움직인 종목만 담아 바로 보낸다 (알림 소리는 이때 한 번).
  2단계 이유: 주도주의 기사·공시와 시장 전체 흐름을 묶어 '왜 움직이는지'를 같은 메시지에 고쳐 써 넣는다 (editMessageText).
  이유를 못 찾으면 RECHECK(10분·20분) 뒤 다시 찾아, 찾으면 같은 메시지에 덧붙인다 (기사는 주가보다 늦게 나오는 일이 많다).
  직접 보내기가 막히면(회사 PC 보안 장비) 고쳐 쓸 수 없으므로, 이유까지 찾은 뒤 알림+이유를 한 통으로 GitHub 서버가 대신 보낸다
  (이때는 알림이 10초쯤 늦고, 10·20분 뒤 다시 찾기는 하지 않는다).
AI 해설 없이 규칙만 쓴다.

잡는 기준 (09:05~15:20, 종목 수 MIN_STOCKS 이상인 업종):
  · 급변: 약 5분 사이 업종 등락률이 JUMP_PP(%p) 넘게 바뀌고, 지금 등락률이 JUMP_MIN(%) 이상
  · 강세·약세: 하루 등락률이 LEVEL(%) 이상이고, 같은 방향 종목이 BREADTH 이상이며, 시장(코스피·코스닥 평균)보다 EXCESS(%p) 이상 더 움직임
같은 업종은 그날 한 번만 보낸다 (2026-12-14 사용자 요청). 보낸 기록은 STATE 파일(실행기 홈 폴더)에 남겨 작업이 이어 뛰어도 다시 안 보낸다.

이유 찾기:
  · 주도주: 같은 방향으로 3% 이상 움직인 종목 중 거래대금 상위 5개
  · 주도주 종목 뉴스·공시 (직전 거래일 15:30 이후, 시황 기사·가격제한폭 공시는 뺌)
  · 네이버 주요뉴스 중 업종·주도주를 다룬 기사
  · 여러 주도주 기사에 함께 나온 낱말(공통 재료)
  · 시장 전체 등락과 같은 방향으로 크게 움직인 다른 업종 → '시장 전체 흐름'인지 '업종만의 재료'인지 판단

  python sector_alert.py          # 지금 기준으로 감지·설명만 출력 (보내지 않고, 보낸 기록도 안 남김)
  python sector_alert.py --send   # 감지되면 텔레그램 발송 (live_snapshot.py 와 같은 동작을 한 번)
  python sector_alert.py --explain 생물공학   # 기준과 상관없이 그 업종의 이유만 출력
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36",
      "Referer": "https://m.stock.naver.com/"}
API = "https://m.stock.naver.com/api"

START, END = "09:05", "15:20"
MIN_STOCKS = 8        # 종목이 이보다 적은 업종은 한두 종목에 끌려가므로 뺀다
JUMP_PP, JUMP_MIN = 1.5, 2.0
LEVEL, BREADTH, EXCESS = 4.0, 0.7, 2.0
MAX_PER_TICK = 3      # 한 번에 여러 업종이 걸리면 큰 순으로 이만큼만 (나머지는 다음 분에)
LEADER_MIN_CHG = 3.0
STATE = Path(os.environ.get("SECTOR_ALERT_STATE") or Path.home() / ".kb-market-report" / "sector_alert.json")

WRAP = re.compile(r"코스피|코스닥|증시|개장|마감|출발|시황|장 초반|장중|지수|외국인|기관")
NOISE_DISC = re.compile(r"가격제한폭|투자주의|투자경고|투자위험|단기과열|공매도|주가급변|조회공시 요구")
# 업종 이름만으로는 기사에서 찾기 어려운 경우의 낱말 (네이버 업종 이름 → 기사 낱말)
SECTOR_WORDS = {
    "생물공학": "바이오|신약|임상|기술이전|기술수출|항체|ADC|비만",
    "제약": "제약|바이오|신약|임상|기술이전|기술수출|비만",
    "생명과학도구및서비스": "바이오|CDMO|CMO|임상",
    "건강관리장비와용품": "의료기기|미용기기|임플란트",
    "건강관리기술": "디지털헬스|의료 AI|원격의료",
    "창업투자": "창투|벤처투자|VC|비상장|IPO|상장",
    "소프트웨어": "소프트웨어|보안주|사이버보안|클라우드|SaaS",   # AI 는 반도체 기사까지 걸려 뺐다
    "반도체와반도체장비": "반도체|HBM|D램|낸드|파운드리",
    "전기제품": "2차전지|이차전지|배터리|양극재|리튬|ESS",
    "조선": "조선|LNG선|선박|수주",
    "우주항공과국방": "방산|우주|위성|미사일",
    "방송과엔터테인먼트": "엔터|K팝|콘텐츠|드라마|공연|중국",
    "화장품": "화장품|K뷰티|뷰티",
    "은행": "은행|금리|밸류업|배당",
    "증권": "증권|거래대금|밸류업",
    "해운사": "해운|운임|컨테이너",
    "항공사": "항공|유가|여객",
    "전기유틸리티": "한전|전기요금|원전|전력",
    "건설": "건설|부동산|주택|재건",
}


def now() -> datetime:
    return datetime.now(KST)


def get(path: str, timeout: int = 15):
    url = path if path.startswith("http") else API + path
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def num(v) -> float:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def clean(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", str(s or ""))).strip()


# ---------------------------------------------------------------- 자료 받기
def fetch_sectors() -> list[dict]:
    d = get("/stocks/industry?page=1&pageSize=100")
    return [{"no": g["no"], "name": g["name"], "total": int(g.get("totalCount") or 0), "rate": num(g.get("changeRate")),
             "rise": int(g.get("riseCount") or 0), "fall": int(g.get("fallCount") or 0)} for g in d.get("groups", [])]


def fetch_market() -> dict:
    out = {}
    for code in ("KOSPI", "KOSDAQ"):
        d = get(f"/index/{code}/basic")
        out[code] = {"price": d.get("closePrice"), "rate": num(d.get("fluctuationsRatio")), "status": d.get("marketStatus")}
    out["avg"] = (out["KOSPI"]["rate"] + out["KOSDAQ"]["rate"]) / 2
    out["open"] = out["KOSPI"]["status"] == "OPEN"
    return out


def fetch_stocks(no: int) -> list[dict]:
    d = get(f"/stocks/industry/{no}?page=1&pageSize=100")
    return [{"code": s["itemCode"], "name": s["stockName"], "chg": num(s.get("fluctuationsRatio")),
             "tv": num(s.get("accumulatedTradingValue"))} for s in d.get("stocks", [])]   # tv: 백만원


def since_cutoff(t: datetime) -> datetime:
    """직전 거래일(주말 건너뜀) 15:30. 월요일 아침이면 금요일 장 마감 뒤 기사·공시부터 본다."""
    d = t - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.replace(hour=15, minute=30, second=0, microsecond=0)


def stock_news(code: str, cutoff: datetime) -> list[dict]:
    out = []
    try:
        data = get(f"/news/stock/{code}?pageSize=10&page=1")
    except Exception:
        return out
    for g in data if isinstance(data, list) else []:
        for it in g.get("items", []):
            dt = str(it.get("datetime") or "")
            if dt < cutoff.strftime("%Y%m%d%H%M"):
                continue
            out.append({"t": clean(it.get("titleFull") or it.get("title")), "o": it.get("officeName") or "",
                        "dt": dt, "b": clean(it.get("body"))[:200]})
    out.sort(key=lambda a: a["dt"], reverse=True)
    return out


def stock_disclosures(code: str, cutoff: datetime) -> list[dict]:
    try:
        rows = get(f"/stock/{code}/disclosure?pageSize=10&page=1") or []
    except Exception:
        return []
    out = []
    for r in rows:
        dt = str(r.get("datetime") or "")
        if dt < cutoff.strftime("%Y-%m-%dT%H:%M") or r.get("author") == "KOSCOM" or NOISE_DISC.search(r.get("title") or ""):
            continue
        out.append({"t": clean(r.get("title")), "dt": dt})
    return out


def main_news(cutoff: datetime) -> list[dict]:
    rows = []
    for page in (1, 2):
        try:
            data = get(f"/news/list?category=mainnews&pageSize=20&page={page}")
        except Exception:
            break
        for it in data if isinstance(data, list) else []:
            dt = str(it.get("dt") or "")
            if dt[:12] < cutoff.strftime("%Y%m%d%H%M"):
                continue
            rows.append({"t": clean(it.get("tit")), "b": clean(it.get("subcontent")), "o": it.get("ohnm") or "", "dt": dt[:12]})
    return rows


# ---------------------------------------------------------------- 감지
def breadth(s: dict) -> float:
    if not s["total"]:
        return 0.0
    return (s["rise"] if s["rate"] >= 0 else s["fall"]) / s["total"]


def detect(sectors: list[dict], history: list[tuple[datetime, dict]], mkt_avg: float, sent: set[str],
           t: datetime) -> list[dict]:
    """급변동 업종 (큰 순). history: [(시각, {업종: 등락률})] 최근 기록, 오래된 것부터."""
    past = None   # 4~7분 전 기록 중 5분 전에 가장 가까운 것
    for ts, rates in history:
        age = (t - ts).total_seconds() / 60
        if 4 <= age <= 7 and (past is None or abs(age - 5) < abs(past[0] - 5)):
            past = (age, rates)
    hits = []
    for s in sectors:
        if s["total"] < MIN_STOCKS or s["name"] in sent:
            continue
        r, b = s["rate"], breadth(s)
        why = []
        if past and s["name"] in past[1]:
            d = r - past[1][s["name"]]
            if abs(d) >= JUMP_PP and abs(r) >= JUMP_MIN and (d > 0) == (r > 0):
                why.append(f"{past[0]:.0f}분 사이 {d:+.2f}%p")
        if abs(r) >= LEVEL and b >= BREADTH and abs(r - mkt_avg) >= EXCESS:
            why.append(f"시장보다 {r - mkt_avg:+.2f}%p")
        if why:
            hits.append({**s, "breadth": b, "trigger": " · ".join(why), "score": abs(r - mkt_avg) + (2 if "분 사이" in why[0] else 0)})
    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits[:MAX_PER_TICK]


# ---------------------------------------------------------------- 이유 찾기
def pick_leaders(stocks: list[dict], up: bool, n: int = 5) -> list[dict]:
    same = [s for s in stocks if (s["chg"] > 0 if up else s["chg"] < 0)]
    strong = [s for s in same if abs(s["chg"]) >= LEADER_MIN_CHG]
    lead = sorted(strong, key=lambda s: s["tv"], reverse=True)[:n]
    if len(lead) < 3:   # 3% 넘게 움직인 종목이 적으면 등락률 큰 순으로 채운다
        for s in sorted(same, key=lambda s: abs(s["chg"]), reverse=True):
            if s not in lead:
                lead.append(s)
            if len(lead) >= 3:
                break
    return lead


def _tokens(text: str) -> set[str]:
    try:
        from market_issues import _tokens as tk   # 조사·불용어 처리를 같이 쓴다
        return tk(text)
    except Exception:
        return {w for w in re.findall(r"[가-힣]{2,}|[A-Za-z][A-Za-z0-9]+", text)}


def common_words(per_stock: dict[str, list[str]], names: list[str], sector: str) -> list[str]:
    """서로 다른 두 종목의, 서로 다른 기사 제목에 함께 나온 낱말 (종목 이름·업종 이름은 뺀다).
    한 기사가 여러 종목에 걸리면 그 기사 하나로는 세지 않는다 (같은 기사는 shared_articles 로 따로 보여 준다)."""
    stocks_of, titles_of = {}, {}
    for name, titles in per_stock.items():
        for t in titles:
            for w in _tokens(t):
                stocks_of.setdefault(w, set()).add(name)
                titles_of.setdefault(w, set()).add(t)
    cnt = Counter({w: len(v) for w, v in stocks_of.items() if len(titles_of[w]) >= 2})
    skip = set(names) | {sector} | set(re.findall(r"[가-힣]{2,}", sector))
    return [w for w, c in cnt.most_common() if c >= 2 and w not in skip and not (w.isascii() and len(w) < 3)
            and not any(w in n or n in w for n in names)][:3]


def explain(sector: dict, sectors: list[dict], mkt: dict, t: datetime) -> dict:
    up = sector["rate"] >= 0
    cutoff = since_cutoff(t)
    stocks = fetch_stocks(sector["no"])
    leaders = pick_leaders(stocks, up)
    names = [s["name"] for s in leaders]
    items, per_stock, wrap = [], {}, []
    for s in leaders:
        news = stock_news(s["code"], cutoff)
        own = [a for a in news if not WRAP.search(a["t"]) or s["name"] in a["t"]]
        own.sort(key=lambda a: s["name"] not in a["t"])   # 제목에 그 종목 이름이 나온 기사를 앞으로 (묶음 기사 [바이오스냅] 등은 뒤로)
        wrap += [a for a in news if a not in own and a["dt"] >= t.strftime("%Y%m%d0000")]
        disc = stock_disclosures(s["code"], cutoff)
        per_stock[s["name"]] = [a["t"] for a in own[:4]]
        for d in disc[:1]:
            items.append({"who": s["name"], "t": "[공시] " + d["t"], "src": "DART·네이버", "dt": d["dt"][11:16]})
        for a in own[:1]:
            same = next((it for it in items if it["t"] == a["t"]), None)
            if same:   # 같은 기사가 여러 주도주에 걸림 → 한 줄로 묶는다 (업종 공통 재료일 가능성이 크다)
                same["who"] += "·" + s["name"]
                continue
            hm = a["dt"][8:10] + ":" + a["dt"][10:12]
            day = "" if a["dt"][:8] == t.strftime("%Y%m%d") else f"{int(a['dt'][4:6])}/{int(a['dt'][6:8])} "
            items.append({"who": s["name"], "t": a["t"], "src": a["o"], "dt": day + hm})
    # 네이버 주요뉴스에서 업종·주도주를 다룬 기사
    pat = "|".join([re.escape(n) for n in names] + [re.escape(sector["name"])]
                   + ([SECTOR_WORDS[sector["name"]]] if sector["name"] in SECTOR_WORDS else []))
    main, mwrap = [], []
    for a in main_news(cutoff):   # 제목만 본다 (본문까지 보면 시황 기사가 거의 다 걸린다)
        if re.search(pat, a["t"]) and not (WRAP.search(a["t"]) and not re.search("|".join(map(re.escape, names)) or "$^", a["t"])):
            main.append(a)
        elif WRAP.search(a["t"]) and a["dt"][:8] == t.strftime("%Y%m%d"):
            mwrap.append(a)
    words = common_words(per_stock, names, sector["name"])
    peers = [s["name"] for s in sorted(sectors, key=lambda s: abs(s["rate"]), reverse=True)
             if s["name"] != sector["name"] and s["total"] >= MIN_STOCKS and abs(s["rate"]) >= 3 and (s["rate"] > 0) == up][:4]
    market_wide = (mkt["avg"] > 0) == up and abs(mkt["avg"]) >= 1.5
    specific = (bool(words) or bool(main) or any("·" in it["who"] for it in items)
                or sum(1 for n in names if per_stock.get(n)) >= 2)
    move = "반등" if up else "급락"
    if market_wide and specific:
        verdict = f"시장 전체 {move}에 업종 재료가 겹친 흐름"
    elif market_wide:
        verdict = f"업종만의 뚜렷한 재료는 아직 안 보임 → 시장 전체 {move}을 따라간 움직임"
    elif specific:
        verdict = "시장과 따로 움직임 → 업종 재료 영향"
    else:
        verdict = "뚜렷한 기사·공시를 아직 못 찾음 (수급·테마 순환 가능성)"
    seen, market_heads = set(), []
    for a in sorted(mwrap + [{"t": w["t"], "o": w["o"], "dt": w["dt"]} for w in wrap], key=lambda a: a["dt"], reverse=True):
        if a["t"] not in seen:
            seen.add(a["t"])
            market_heads.append(a)
    return {"sector": sector, "leaders": leaders, "items": items, "main": main[:3], "words": words, "peers": peers,
            "market_wide": market_wide, "specific": specific, "verdict": verdict, "market_heads": market_heads[:2]}


QUICK_TAIL = "→ 이유 찾는 중, 찾으면 이 메시지에 덧붙입니다."


def quick_message(h: dict, mkt: dict, t: datetime, movers: list[dict]) -> str:
    """1단계: 감지하자마자 보내는 짧은 알림 (이유는 아직)."""
    up = h["rate"] >= 0
    cnt = f"{h['rise']}상승/{h['fall']}하락" if up else f"{h['fall']}하락/{h['rise']}상승"
    lines = [f"🚨 [섹터 급변동] {h['name']} {'급등' if up else '급락'} ({t:%H:%M})",
             f"- {h['name']} {h['rate']:+.2f}% ({h['total']}종목 중 {cnt}) · {h['trigger']}",
             f"- 코스피 {mkt['KOSPI']['rate']:+.2f}%, 코스닥 {mkt['KOSDAQ']['rate']:+.2f}%"]
    if movers:
        lines.append("- 많이 움직인 종목: " + ", ".join(f"{m['name']} {m['chg']:+.1f}%" for m in movers))
    lines.append(QUICK_TAIL)
    return "\n".join(lines)


def message(e: dict, mkt: dict, t: datetime, note: str = "", at: datetime | None = None) -> str:
    """2단계: 알림 + 이유 한 통 (1단계 알림을 이 글로 고쳐 쓴다). t 는 1단계 알림 시각,
    at 은 시세를 읽은 시각(기본 t), note 는 제목 아래 한 줄 (예: 이유를 덧붙인 시각)."""
    s = e["sector"]
    up = s["rate"] >= 0
    cnt = f"{s['rise']}상승/{s['fall']}하락" if up else f"{s['fall']}하락/{s['rise']}상승"
    lines = [f"🚨 [섹터 급변동] {s['name']} {'급등' if up else '급락'} ({t:%H:%M})"]
    if note:
        lines.append(note)
    lines += ["",
             "■ 시세 (네이버 업종 등락률)",
             f"- {s['name']} {s['rate']:+.2f}% ({s['total']}종목 중 {cnt}) · {s['trigger']}",
             f"- 코스피 {mkt['KOSPI']['price']} ({mkt['KOSPI']['rate']:+.2f}%), 코스닥 {mkt['KOSDAQ']['price']} ({mkt['KOSDAQ']['rate']:+.2f}%)"]
    if e["leaders"]:
        lines.append("- 주도주(거래대금순): " + ", ".join(f"{l['name']} {l['chg']:+.1f}%" for l in e["leaders"]))
    lines += ["", "■ 시장 전체 흐름"]
    if e["market_wide"]:
        lines.append(f"- 코스피·코스닥 평균 {mkt['avg']:+.2f}%로 시장 전체가 같은 방향")
    else:
        lines.append(f"- 코스피·코스닥 평균 {mkt['avg']:+.2f}% → 시장과 따로 움직임")
    if e["peers"]:
        lines.append("- 같이 움직인 업종: " + ", ".join(e["peers"]))
    for a in e["market_heads"]:
        lines.append(f"- {a['t']} ({a['o']})")
    lines += ["", "■ 업종 재료 (직전 거래일 장 마감 뒤 기사·공시)"]
    if e["items"] or e["main"]:
        for a in e["main"]:
            lines.append(f"- [주요뉴스] {a['t']} ({a['o']} {a['dt'][8:10]}:{a['dt'][10:12]})")
        for it in e["items"]:
            lines.append(f"- {it['who']}: {it['t']} ({it['src']} {it['dt']})")
    else:
        lines.append("- 주도주 관련 새 기사·공시 없음")
    if e["words"]:
        lines.append("- 여러 주도주 기사에 함께 나온 낱말: " + ", ".join(e["words"]))
    lines += ["", "■ 판단", e["verdict"]]
    if e.get("retry"):
        lines.append(e["retry"])
    lines += ["",
              f"출처: 네이버 증권 업종·종목 시세({(at or t):%H:%M}), 종목 뉴스·공시. 규칙으로 고른 자동 알림이며, 투자 판단의 책임은 본인에게 있습니다."]
    return "\n".join(lines)


# ---------------------------------------------------------------- 보내기·기록
def _api(method: str, params: dict) -> dict | None:
    """텔레그램 Bot API 직접 호출. 성공하면 result, 실패하면 None."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return None
    data = urllib.parse.urlencode({"chat_id": chat, "disable_web_page_preview": "true", **params}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8"))
        return body.get("result") if body.get("ok") else None
    except urllib.error.HTTPError as e:
        why = e.read().decode("utf-8", "replace")[:200]
        if "message is not modified" in why:   # 고쳐 쓸 글이 그대로면 이미 된 것
            return {"ok": True}
        print(f"  텔레그램 {method} 거절:", e.code, why, flush=True)
        return None
    except Exception as e:   # 회사 PC 보안 장비가 텔레그램을 막을 때가 있다
        print(f"  텔레그램 {method} 실패:", type(e).__name__, str(e)[:120], flush=True)
        return None


def post(text: str, relay: bool = True) -> int | None:
    """새 메시지를 보내고 message_id 를 돌려준다. 직접 보내기가 막히면 relay=True 일 때 GitHub 서버가 대신 보낸다
    (그 메시지는 id 가 없어 고쳐 쓸 수 없으므로 None)."""
    r = _api("sendMessage", {"text": text})
    if isinstance(r, dict) and r.get("message_id"):
        return r["message_id"]
    if relay:
        _relay(text)
    return None


def edit(msg_id: int, text: str) -> bool:
    """보낸 메시지를 고쳐 쓴다 (알림 소리 없음). 실패하면 False."""
    r = _api("editMessageText", {"message_id": msg_id, "text": text})
    return r is not None


def _relay(text: str) -> bool:
    """직접 보내기가 막혔을 때 GitHub 서버(telegram-send.yml)가 대신 보낸다."""
    try:
        g = subprocess.run(["gh", "workflow", "run", "telegram-send.yml", "--ref", "main", "-f", "text=" + text],
                           cwd=ROOT, capture_output=True, timeout=60)
        print("  텔레그램 대신 보내기 요청:", g.returncode, g.stderr.decode(errors="replace")[-200:], flush=True)
        return g.returncode == 0
    except Exception as e:
        print("  텔레그램 대신 보내기 요청 실패:", type(e).__name__, e, flush=True)
        return False


def load_state(today: str) -> set[str]:
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        return set(d.get("sent", [])) if d.get("date") == today else set()
    except (OSError, ValueError):
        return set()


def save_state(today: str, sent: set[str]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"date": today, "sent": sorted(sent)}, ensure_ascii=False), encoding="utf-8")


_hist: list[tuple[datetime, dict]] = []
_last = {"min": ""}
# 이유를 못 찾은 업종: 기사는 주가보다 늦게 나오는 일이 많아 RECHECK 분 뒤 다시 찾아 본다
RECHECK = (10, 20)
REASON_END = "15:40"
_pending: list[dict] = []   # {"sector", "alert": 알림 시각, "due": [다시 볼 시각...], "msg": message_id 또는 None, "text": 지금 글}


def movers_of(h: dict) -> list[dict]:
    try:
        st = [x for x in fetch_stocks(h["no"]) if (x["chg"] > 0) == (h["rate"] >= 0)]
    except Exception:
        return []
    return sorted(st, key=lambda x: abs(x["chg"]), reverse=True)[:3]


def deliver(msg_id: int | None, text: str) -> int | None:
    """한 업종 알림 글을 새로 고친다: 보낸 메시지가 있으면 고쳐 쓰고(소리 없음), 고쳐 쓰기가 안 되면 한 통 새로 보낸다."""
    if msg_id and edit(msg_id, text):
        return msg_id
    return post(text)


def recheck(t: datetime, sectors: list[dict], mkt: dict, send: bool) -> None:
    """이유를 못 찾았던 업종을 다시 찾아, 찾으면 같은 메시지에 덧붙인다. 끝까지 못 찾으면 그렇다고 고쳐 적는다."""
    for p in list(_pending):
        if not p["due"] or t < p["due"][0]:
            continue
        p["due"].pop(0)
        cur = next((s for s in sectors if s["name"] == p["sector"]["name"]), None)
        sec = {**p["sector"], **(cur or {})}
        try:
            e = explain(sec, sectors, mkt, t)
        except Exception as ex:
            print(t.strftime("%H:%M"), "  이유 다시 찾기 실패:", sec["name"], type(ex).__name__, ex, flush=True)
            e = None
        if e is not None and e["specific"]:
            out = message(e, mkt, p["alert"], note=f"(이유 {t:%H:%M}에 덧붙임)", at=t)
            _pending.remove(p)
        elif not p["due"]:
            gave_up = f"→ {RECHECK[-1]}분 동안 업종만의 기사·공시를 못 찾았습니다 (지금 {sec['rate']:+.2f}%)."
            if e is not None:
                e["retry"] = gave_up
                out = message(e, mkt, p["alert"], at=t)
            else:
                out = p["text"].replace(RETRY_LINE, gave_up) if RETRY_LINE in p["text"] else p["text"] + "\n" + gave_up
            _pending.remove(p)
        else:
            continue
        print(t.strftime("%H:%M"), "섹터 이유 덧붙이기:", sec["name"], flush=True)
        if send:
            deliver(p["msg"], out)
        else:
            print(out, "\n", flush=True)


RETRY_LINE = f"→ {RECHECK[0]}분·{RECHECK[-1]}분 뒤 기사·공시를 다시 찾아 보고, 나오면 이 메시지에 덧붙입니다."


def tick(t: datetime | None = None, send: bool = True) -> list[str]:
    """live_snapshot.py 가 1분마다 부른다. 보낸(send=False 면 보냈을) 업종 이름을 돌려준다."""
    t = t or now()
    hm, today = t.strftime("%H:%M"), t.strftime("%Y%m%d")
    _pending[:] = [p for p in _pending if p["alert"].date() == t.date()]
    if t.weekday() >= 5 or not (START <= hm <= REASON_END) or _last["min"] == today + hm:
        return []
    _last["min"] = today + hm
    mkt = fetch_market()
    if not mkt["open"] and hm <= END:   # 휴장일 (15:30 뒤에는 장 마감이라 이유 다시 찾기만 한다)
        return []
    sectors = fetch_sectors()
    _hist[:] = [(ts, r) for ts, r in _hist if (t - ts).total_seconds() < 900 and ts.date() == t.date()]
    sent = load_state(today) if send else set()
    hits = detect(sectors, _hist, mkt["avg"], sent, t) if hm <= END else []
    _hist.append((t, {s["name"]: s["rate"] for s in sectors}))
    # 1단계: 알림부터 (이유 찾기는 기사·공시를 여러 번 받아야 해서 10초 넘게 걸린다)
    msgs: dict[str, int | None] = {}
    quick: dict[str, str] = {}
    for h in hits:
        print(hm, "섹터 급변동:", h["name"], f"{h['rate']:+.2f}%", h["trigger"], flush=True)
        text = quick_message(h, mkt, t, movers_of(h))
        quick[h["name"]] = text
        if not send:
            print(text, "\n", flush=True)
            continue
        sent.add(h["name"])
        save_state(today, sent)   # 먼저 기록: 보내기가 늦게 성공해도 같은 날 두 번 가지 않게
        msgs[h["name"]] = post(text, relay=False)   # 막히면 이유까지 찾은 뒤 한 통으로 대신 보낸다
    # 2단계: 이유 (1단계 메시지를 고쳐 써서 한 통으로)
    for h in hits:
        mid = msgs.get(h["name"])
        try:
            e = explain(h, sectors, mkt, t)
        except Exception as ex:
            print(hm, "  이유 찾기 실패:", h["name"], type(ex).__name__, ex, flush=True)
            e = None
        specific = e is not None and e["specific"]
        if send and not mid:   # 직접 보내기가 막힘 → 알림+이유 한 통을 GitHub 서버가 대신 (고쳐 쓸 수 없어 다시 찾기는 안 함)
            _relay(message(e, mkt, t) if e is not None
                   else quick[h["name"]].replace(QUICK_TAIL, "→ 이유는 기사·공시를 읽지 못해 찾지 못했습니다."))
            continue
        if not specific:
            if e is not None:
                e["retry"] = RETRY_LINE
            text = message(e, mkt, t) if e is not None else quick[h["name"]]
            _pending.append({"sector": h, "alert": t, "due": [t + timedelta(minutes=m) for m in RECHECK],
                             "msg": mid, "text": text})
        if e is None:
            continue
        text = message(e, mkt, t)
        if not send:
            print(text, "\n", flush=True)
        else:
            new = deliver(mid, text)
            if not specific:
                _pending[-1]["msg"] = new
    recheck(t, sectors, mkt, send)
    return [h["name"] for h in hits]


if __name__ == "__main__":
    if "--explain" in sys.argv:
        name = sys.argv[sys.argv.index("--explain") + 1]
        t0, m0, secs = now(), fetch_market(), fetch_sectors()
        sec = next(s for s in secs if s["name"] == name)
        sec = {**sec, "breadth": breadth(sec), "trigger": "수동 확인"}
        print(message(explain(sec, secs, m0, t0), m0, t0))
    else:
        t0 = now()
        if "--send" not in sys.argv and not (START <= t0.strftime("%H:%M") <= END):
            print("장중(09:05~15:20)이 아니라 감지하지 않음. 업종 하나를 보려면 --explain 업종이름")
        got = tick(t0, send="--send" in sys.argv)
        print("걸린 업종:", got or "없음")
