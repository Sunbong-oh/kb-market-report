"""네이버 블로그 글 재료 만들기 — 캡처·GIF·본문 문구.

회사 PC(한국 IP)의 Playwright 로 'Brian's 투자노트'(https://sunbong-oh.github.io/market-dashboard/)를
모바일 폭(450px)으로 캡처하고, 외국인 선물 교차차트는 GIF 로 만든 뒤, 글에 넣을 문구·링크를 정리한다.

원천
  오전(08:30): daily/{날짜}/embed.html (헤드라인·Put/Call·12지표), daily/{날짜}/newhighs.html,
              briefing_notes/{날짜}.txt, (FOMC 기간이면) rates/, /strong/ 의 미국 강세종목
  오후(16:45): close/{날짜}/ (지수·수급·테마·거래대금·일정), 외국인 선물 GIF, /strong/ 의 한국 강세종목
  뉴스 링크  : 네이버 증권 주요뉴스(m.stock.naver.com) — 실제 기사 URL 만, 13자리 이상 연속 숫자 URL 은 뺀다

이 모듈은 화면을 만들지 않는다. 재료(dict)를 돌려주고, 글쓰기는 naver_blog_editor.py 가 한다.
필요한 패키지: playwright (회사 PC에 이미 있음), Pillow(GIF 용 — 없으면 한 번 설치를 시도하고, 그래도 없으면
정적 교차차트로 대체한다).
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
SITE = "https://sunbong-oh.github.io/market-dashboard"
RAW = "https://raw.githubusercontent.com/Sunbong-oh/market-dashboard/main"
NAVER_NEWS = "https://m.stock.naver.com/api/news/list"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
      "Referer": "https://m.stock.naver.com/"}
WEEKDAY = ["월", "화", "수", "목", "금", "토", "일"]

# 글에 넣는 캡처 폭. 네이버 블로그 모바일 화면(430~480px)에서 글자가 크게 보이는 폭.
SHOT_WIDTH = 450
MAX_SHOT_H = 1900          # 이보다 긴 캡처는 여러 장으로 나눈다(폰에서 읽기 좋게)
RED, BLUE = "#e03131", "#1c7ed6"   # 국내 증시 기준: 매수·상승 빨강 / 매도·하락 파랑


# ------------------------------------------------------------------ http
def get(url: str, timeout: int = 30) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            return r.read()
    except Exception as exc:
        print(f"  못 받음: {url} ({type(exc).__name__})", file=sys.stderr)
        return None


def get_text(url: str) -> str | None:
    raw = get(url)
    return raw.decode("utf-8", "replace") if raw else None


def get_json(url: str):
    raw = get(url)
    try:
        return json.loads(raw.decode("utf-8")) if raw else None
    except Exception:
        return None


def weekday_ko(date: datetime) -> str:
    return WEEKDAY[date.weekday()]


# ------------------------------------------------------------------ 자료 확인
def am_ready(date: datetime) -> bool:
    """오늘자 오전 데일리(미국장) 페이지가 있으면 True. 미국 휴장일이면 404 다."""
    for name in ("embed.html", "index.html"):
        html = get_text(f"{SITE}/daily/{date:%Y-%m-%d}/{name}")
        if html and "미국 데일리 마켓" in html:
            return True
    return False


def pm_ready(date: datetime) -> bool:
    """오늘자 장마감 리포트 페이지가 있으면 True. 국내 휴장일이거나 아직 안 올라왔으면 404 다."""
    html = get_text(f"{SITE}/close/{date:%Y-%m-%d}/")
    return bool(html) and 'id="investors"' in html


def briefing_note(date: datetime) -> str:
    raw = get_text(f"{RAW}/briefing_notes/{date:%Y-%m-%d}.txt")
    return re.sub(r"\s+", " ", raw or "").strip()


def strong_items() -> list[dict]:
    """전일 강세종목 리포트 목록 (us_strong/index.json). region 이 없으면 미국시장."""
    items = get_json(f"{RAW}/us_strong/index.json") or []
    return [it for it in items if it.get("file") and it.get("date")]


def pick_strong(items: list[dict], date: datetime, market: str) -> tuple[str, list[dict]]:
    """(날짜, 종목들). market='us' 는 region 없는 미국장, 'kr' 은 한국시장.

    오전에는 미국장 리포트가 '전날 밤' 것이므로 최근 4일 안에서 가장 최근 날짜를 쓴다(주말·휴일 감안).
    오후에는 오늘 날짜 리포트만 쓴다 (없으면 그 글에는 빠진다 — 예전에도 그러했다).
    """
    if market == "kr":
        rows = [it for it in items if "한국" in str(it.get("region") or "")]
        day = f"{date:%Y-%m-%d}"
        return day, [it for it in rows if str(it["date"]) == day]
    rows = [it for it in items if not it.get("region")]
    limit = (date - timedelta(days=4)).strftime("%Y-%m-%d")
    recent = [it for it in rows if limit <= str(it["date"]) <= f"{date:%Y-%m-%d}"]
    if not recent:
        return "", []
    day = max(str(it["date"]) for it in recent)
    return day, [it for it in recent if str(it["date"]) == day]


# ------------------------------------------------------------------ 뉴스
AM_NEWS_KEYS = ("미국", "나스닥", "뉴욕", "S&P", "다우", "연준", "FOMC", "금리", "국제유가", "브렌트",
                "WTI", "엔비디아", "브로드컴", "마이크론", "반도체", "비트코인", "달러", "월가", "AI")
PM_NEWS_KEYS = ("코스피", "코스닥", "증시", "외국인", "기관", "수급", "환율", "국고채", "사이드카",
                "공매도", "삼성전자", "SK하이닉스", "반도체", "상한가", "거래대금", "매수", "매도")
BAD_URL = re.compile(r"\d{13,}")          # 네이버 에디터가 카드번호로 보고 막는 13자리 이상 연속 숫자


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[가-힣]{2,}|[A-Za-z]{3,}", text)}


def naver_main_news(hours: int = 14, pages: int = 2) -> list[dict]:
    since = (datetime.now(KST) - timedelta(hours=hours)).strftime("%Y%m%d%H%M%S")
    rows, seen = [], set()
    for page in range(1, pages + 1):
        data = get_json(f"{NAVER_NEWS}?category=mainnews&page={page}&pageSize=20")
        for it in data if isinstance(data, list) else []:
            title = re.sub(r"<[^>]+>", "", str(it.get("tit") or "")).strip()
            dt = str(it.get("dt") or "")
            key = (it.get("oid"), it.get("aid"))
            if not title or dt < since or key in seen:
                continue
            seen.add(key)
            rows.append({"title": title, "dt": dt, "press": str(it.get("ohnm") or "").strip(),
                         "url": f"https://n.news.naver.com/mnews/article/{it.get('oid')}/{it.get('aid')}"})
    return rows


def pick_news(mode: str, limit: int = 3, hours: int = 14) -> list[dict]:
    keys = AM_NEWS_KEYS if mode == "am" else PM_NEWS_KEYS
    rows = sorted(naver_main_news(hours=hours), key=lambda r: r["dt"], reverse=True)
    out: list[dict] = []
    for row in rows:
        if BAD_URL.search(row["url"]) or not any(k in row["title"] for k in keys):
            continue
        toks = _tokens(row["title"])
        if any(len(toks & _tokens(o["title"])) / max(1, min(len(toks), len(_tokens(o["title"])))) >= 0.5 for o in out):
            continue  # 같은 이야기
        out.append(row)
        if len(out) >= limit:
            break
    return out


def link_label(row: dict, width: int = 46) -> str:
    title = row["title"].strip()
    if len(title) > width:
        title = title[:width].rstrip(" ,·-") + "…"
    return f"{title} ({row['press']})" if row["press"] else title


# ------------------------------------------------------------------ 캡처 도우미
CLIP_JS = """([sels, pad]) => {
  const rects = [];
  sels.forEach(s => {
    const selfOnly = s.startsWith('!');   // '!셀렉터' 는 감싼 section 까지 올라가지 않고 그 요소만
    const el = document.querySelector(selfOnly ? s.slice(1) : s);
    if (!el) return;
    const box = (selfOnly ? el : (el.closest('section') || el)).getBoundingClientRect();
    if (box.height > 0 && box.width > 0) rects.push(box);   // 숨긴 요소(높이 0)는 빼야 좌표가 안 망가진다
  });
  if (!rects.length) return null;
  const docH = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
  const top = Math.min(...rects.map(r => r.top)) + window.scrollY - pad;
  const bottom = Math.max(...rects.map(r => r.bottom)) + window.scrollY + pad;
  const y = Math.max(0, Math.round(top));
  const w = Math.ceil(document.documentElement.clientWidth);
  // 페이지 밖으로 넘치는 clip 은 screenshot 이 실패한다 → 페이지 안으로 자른다
  const height = Math.max(40, Math.min(Math.round(bottom - top), docH - y));
  return {x: 0, y: y, width: w, height: height};
}"""

HIDE = {
    "am": ("nav", ".tools", "footer", ".demo-banner"),
    "pm": ("nav", "footer", ".tools", ".trade-only", "#breadth", ".box.fut", "#cross", "#futbox",
           "#fut-chart", ".map-btn", "details.more"),
}


def _hide(page, mode: str) -> None:
    css = ", ".join(HIDE.get(mode, ())) + "{display:none!important}"
    try:
        page.add_style_tag(content=css)
    except Exception:
        pass


def _clip(page, selectors: list[str], pad: int = 8) -> dict | None:
    try:
        return page.evaluate(CLIP_JS, [selectors, pad])
    except Exception as exc:
        print(f"  캡처 위치 계산 실패 {selectors}: {type(exc).__name__}", file=sys.stderr)
        return None


def _shot(page, path: Path, selectors: list[str], pad: int = 8, split: bool = True) -> list[Path]:
    """selectors 가 가리키는 카드들을 한 장으로. 너무 길면 여러 장으로 나눈다(split=False 면 나누지 않는다)."""
    box = _clip(page, selectors, pad)
    if not box:
        print(f"  캡처할 화면 없음: {selectors}", file=sys.stderr)
        return []
    h = box["height"]
    if not split or h <= MAX_SHOT_H:
        page.screenshot(path=str(path), clip=box, full_page=True, type="png")
        return [path]
    n = math.ceil(h / MAX_SHOT_H)
    step = h / n
    out = []
    for i in range(n):
        chunk = dict(box, y=int(box["y"] + i * step), height=int(min(step + 2, h - i * step)))
        p = path.with_name(f"{path.stem}-{i + 1}{path.suffix}")
        page.screenshot(path=str(p), clip=chunk, full_page=True, type="png")
        out.append(p)
    return out


def _wait(page, selector: str, timeout: int = 30_000) -> bool:
    try:
        page.wait_for_selector(selector, timeout=timeout, state="attached")
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ 오전 캡처
def _capture_am(page, date: datetime, out: Path) -> tuple[list[Path], dict]:
    meta: dict = {}
    day = f"{date:%Y-%m-%d}"
    page.goto(f"{SITE}/daily/{day}/embed.html", wait_until="load", timeout=60_000)
    if not _wait(page, ".hl-row", 25_000):
        page.goto(f"{SITE}/daily/{day}/", wait_until="load", timeout=60_000)
        _wait(page, ".hl-row", 25_000)
    try:
        page.wait_for_load_state("networkidle", timeout=20_000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    _hide(page, "am")
    meta.update(page.evaluate("""() => {
      const t = s => { const e = document.querySelector(s); return e ? (e.innerText || '').trim() : ''; };
      return { headline: t('.hl-row .headline'),
               chips: [...document.querySelectorAll('.hl-row .ixs .ix')].map(e => e.innerText.replace(/\\s+/g, ' ').trim()),
               putcall: t('.hl-row .pcb').replace(/\\s+/g, ' '),
               sub: t('header.top .sub') };
    }""") or {})
    shots: list[Path] = []
    shots += _shot(page, out / "am-headline.png", [".hl-row"])
    # 주요 지표 12종은 나누지 않고 한 장으로 (선봉님 지시: 홈페이지에 보이는 그대로 하나로)
    shots += (_shot(page, out / "am-indicators.png", ["!.grid.g3"], split=False)
               or _shot(page, out / "am-indicators.png", ["!.grid"], split=False))
    if not shots:  # 카드 구조가 바뀐 날: 본문 전체를 한 장으로
        shots += _shot(page, out / "am-all.png", ["#why", "!.grid"])

    # 52주 신고가 (모바일에서 읽기 좋게 나눠서)
    page.goto(f"{SITE}/daily/{day}/newhighs.html", wait_until="load", timeout=60_000)
    if _wait(page, '[data-photo="1"], .hd', 20_000):
        try:
            page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        _hide(page, "am")
        shots += _shot(page, out / "am-newhighs.png", ['[data-photo="1"]'], pad=4)
        meta["newhighs"] = True
    return shots, meta


def _capture_fomc(page, date: datetime, out: Path) -> list[Path]:
    """FOMC 금리 확률 카드 — 회의가 코앞일 때만(rates/ 페이지). 없으면 빈 목록."""
    page.goto(f"{SITE}/rates/", wait_until="load", timeout=60_000)
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    found = page.evaluate("""() => {
      const h2 = [...document.querySelectorAll('h2')].find(h => /FOMC/.test(h.textContent));
      if (!h2) return null;
      const sec = h2.closest('section') || h2.parentElement;
      const txt = (sec.innerText || '').slice(0, 600);
      const m = txt.match(/(\\d{1,2})\\s*월\\s*(\\d{1,2})\\s*일/);
      return m ? {month: +m[1], day: +m[2], text: txt.slice(0, 120)} : {month: 0, day: 0, text: txt.slice(0, 120)};
    }""")
    if not found:
        return []
    m, d = int(found.get("month") or 0), int(found.get("day") or 0)
    if not m or not d:
        return []
    try:
        meeting = date.replace(month=m, day=d)
    except ValueError:
        return []
    if abs((meeting.date() - date.date()).days) > 3:  # FOMC 기간이 아니면 넣지 않는다
        print(f"  FOMC 카드 생략: 회의일 {meeting:%m/%d}, 오늘 {date:%m/%d}")
        return []
    page.evaluate("""() => {
      const h2 = [...document.querySelectorAll('h2')].find(h => /FOMC/.test(h.textContent));
      if (h2) (h2.closest('section') || h2.parentElement).scrollIntoView();
    }""")
    page.wait_for_timeout(400)
    sel = page.evaluate("""() => {
      const h2 = [...document.querySelectorAll('h2')].find(h => /FOMC/.test(h.textContent));
      if (!h2) return null;
      const sec = h2.closest('section') || h2.parentElement;
      if (!sec.id) sec.id = 'fomc-shot';
      return '#' + sec.id;
    }""")
    return _shot(page, out / "am-fomc.png", [sel or "#fomc-shot"]) if sel else []


def _capture_strong(page, day: str, market: str, out: Path, name: str) -> list[Path]:
    """ /strong/ 의 그 날짜 블록에서 우리 시장(미국/한국) 카드만 한 장으로."""
    if not day:
        return []
    page.goto(f"{SITE}/strong/", wait_until="load", timeout=60_000)
    if not _wait(page, ".st-day", 25_000):
        return []
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(600)
    _hide(page, "am")
    info = page.evaluate("""([day, market]) => {
      const days = [...document.querySelectorAll('.st-day')];
      const head = days.find(d => (d.innerText || '').includes(day));
      if (!head) return {found: false};
      const cards = [];
      let el = head.nextElementSibling;
      while (el && !el.classList.contains('st-day')) {
        if (el.matches('a.st')) {
          const txt = el.innerText || '';
          const kr = /한국시장/.test(txt);
          const us = /미국시장/.test(txt) || (!kr && !/중국시장|일본시장|홍콩시장/.test(txt)
                                            && !el.classList.contains('rg'));
          if ((market === 'kr' && kr) || (market === 'us' && us)) cards.push(el);
        }
        el = el.nextElementSibling;
      }
      if (!cards.length) return {found: false};
      const r1 = head.getBoundingClientRect();
      const top = r1.top + window.scrollY - 6;
      const bottom = Math.max(...cards.map(c => c.getBoundingClientRect().bottom + window.scrollY)) + 6;
      return {found: true, box: {x: 0, y: Math.max(0, Math.round(top)),
              width: Math.ceil(document.documentElement.clientWidth), height: Math.round(bottom - top)},
              count: cards.length,
              cards: cards.map(c => ({href: c.getAttribute('href') || '', title: (c.innerText || '').split('\\n')[0]}))};
    }""", [day, market])
    if not info or not info.get("found"):
        return []
    box = info["box"]
    paths: list[Path] = []
    if box["height"] <= MAX_SHOT_H:
        page.screenshot(path=str(out / name), clip=box, full_page=True, type="png")
        paths = [out / name]
    else:
        n = math.ceil(box["height"] / MAX_SHOT_H)
        step = box["height"] / n
        for i in range(n):
            p = out / name.replace(".png", f"-{i + 1}.png")
            page.screenshot(path=str(p), clip=dict(box, y=int(box["y"] + i * step),
                                                   height=int(min(step + 2, box["height"] - i * step))),
                            full_page=True, type="png")
            paths.append(p)
    return paths


# ------------------------------------------------------------------ 오후 캡처
def _capture_pm(page, date: datetime, out: Path) -> tuple[list[Path], dict]:
    meta: dict = {}
    page.goto(f"{SITE}/close/{date:%Y-%m-%d}/", wait_until="load", timeout=90_000)
    _wait(page, "#investors", 40_000)
    # 수급 막대·테마·거래대금이 그려질 때까지
    for sel in ("#investors .bar-row, #investors .empty", "#themes .theme-row, #themes .empty",
                "#topvalue .tv-row, #topvalue .empty"):
        _wait(page, sel, 25_000)
    try:
        page.wait_for_load_state("networkidle", timeout=25_000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    # 정적 교차차트는 GIF 를 못 만들 때만 쓴다 → 숨기기 전에 미리 담아 둔다
    cross = _shot(page, out / "pm-cross.png", ["!.box.fut"], pad=6)
    _hide(page, "pm")
    meta.update(page.evaluate("""() => {
      const t = s => { const e = document.querySelector(s); return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim() : ''; };
      return { title: t('#report-title'), one: t('.site-extra .box.prev .one') || t('.box.prev .one'),
               snapshot: t('#snapshot-banner') };
    }""") or {})
    shots: list[Path] = []
    shots += _shot(page, out / "pm-index.png", ["#report-title", "#indices", "#usdkrw"], pad=10)
    shots += _shot(page, out / "pm-flow.png", ["#investors"], pad=10)
    shots += _shot(page, out / "pm-theme.png", ["#themes-card"], pad=10)
    shots += _shot(page, out / "pm-value.png",
                   ["#topvalue-card", ".site-extra .box.prev", "!.site-extra > .box:last-child"], pad=10)
    if not shots:
        shots += _shot(page, out / "pm-all.png", ["main.grid"], pad=10)
    meta["cross"] = [str(p) for p in cross]
    return shots, meta


# ------------------------------------------------------------------ 외국인 선물 GIF
def _gif_series(data: dict) -> tuple[list[str], list[float], list[float]]:
    """(시각, KOSPI200 선물 종가, 외국인 선물 누적). 마지막 점은 15:45 확정 수급으로 맞춘다."""
    bars = {b["t"]: b.get("c") for b in data.get("bars") or [] if b.get("c") is not None}
    flows = {f["t"]: f["외국인"] for f in data.get("flows") or []
             if f.get("외국인") is not None and f.get("t")}
    times = sorted(t for t in bars if "0845" <= t <= "1545" and t in flows)
    if len(times) < 5:
        return [], [], []
    fut = [bars[t] for t in times]
    flo = [flows[t] for t in times]
    fin = (data.get("market_flows") or {}).get("외국인")
    if fin is not None:  # 마감 뒤 매매동향 최종값과 그림을 일치시킨다
        if times[-1] == "1545":
            flo[-1] = fin
        else:
            times.append("1545")
            fut.append(bars.get("1545", fut[-1]))
            flo.append(fin)
    return times, fut, flo


def build_futures_gif(date: datetime, out: Path, snapshot: dict) -> Path | None:
    """close/{날짜}/ 의 window.__SNAPSHOT__ 로 450×360 GIF 를 만든다 (15:45 확정치 포함)."""
    fut_data = (snapshot or {}).get("/api/futures?minutes=1") or {}
    market = (snapshot or {}).get("/api/market") or {}
    if not fut_data:
        return None
    flows_final = {r.get("name"): r.get("futures") for r in market.get("investors") or []
                   if r.get("futures") is not None}
    data = dict(fut_data)
    data["market_flows"] = flows_final
    times, fut, flo = _gif_series(data)
    if not fut:
        print("  선물 분봉 기록이 없어 GIF 를 건너뜁니다", file=sys.stderr)
        return None
    fut_info = fut_data.get("futures") or market.get("futures") or {}
    price, change = fut_info.get("price"), fut_info.get("change")
    prev = (price - change) if (price is not None and change is not None) else fut[0]
    n = len(fut)
    idx = list(range(4, n, 10))                       # 10분 간격
    if not idx or idx[-1] != n - 1:
        idx.append(n - 1)                              # 마지막은 15:45 확정치
    if len(idx) > 40:
        keep = [idx[int(round(k * (len(idx) - 1) / 39))] for k in range(40)]
        idx = sorted(set(keep) | {n - 1})
    tick = []
    for target in ("0900", "1000", "1100", "1200", "1300", "1400", "1530"):
        for k, t in enumerate(times):
            if t >= target:
                tick.append({"i": k, "l": f"{target[:2]}:{target[2:]}"})
                break
    payload = {"fut": [round(v, 2) for v in fut], "flow": [round(v) for v in flo],
               "prev": round(prev, 2), "tick": tick,
               "time": [f"{t[:2]}:{t[2:]}" for t in times], "day": f"{date:%m/%d}"}
    return _render_gif(payload, idx, out / f"futures-{date:%Y-%m-%d}.gif")


def _gif_font(size: int, bold: bool = False):
    """한글 폰트. 회사 PC(윈도)는 맑은 고딕, 없으면 흔한 폰트를 차례로 쓴다."""
    from PIL import ImageFont

    global _FONT_CACHE
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    names = (["malgunbd.ttf", "malgun.ttf"] if bold else ["malgun.ttf", "malgunbd.ttf"]) + \
            ["NotoSansCJKkr-Regular.ttf", "NotoSansCJKkr-Regular.otf", "NotoSansKR-Regular.otf",
             "NanumGothic.ttf", "NanumGothicBold.ttf", "gulim.ttc", "arial.ttf"]
    roots = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
             Path("/usr/share/fonts/truetype/nanum"), Path("/usr/share/fonts/pickle-hwp"),
             Path("/usr/share/fonts/truetype/noto"), Path("/usr/share/fonts/opentype/noto")]
    font = None
    for root in roots:
        for name in names:
            p = root / name
            if p.exists():
                try:
                    font = ImageFont.truetype(str(p), size)
                    break
                except Exception:
                    continue
        if font:
            break
    if font is None:
        try:
            font = ImageFont.truetype("NotoSansCJKkr-Regular.otf", size)
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


_FONT_CACHE: dict = {}


def _nice_ticks(lo: float, hi: float, k: int = 4) -> list[float]:
    raw = (hi - lo) / max(1, k)
    if raw <= 0:
        return [lo, hi]
    mag = 10 ** math.floor(math.log10(raw))
    step = next((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), raw)
    start = math.ceil(lo / step) * step
    out, v = [], start
    while v <= hi + 1e-9:
        out.append(round(v, 6))
        v += step
    return out


def _draw_gif_frame(payload: dict, upto: int):
    """한 프레임(450×360). 외국인 선물 누적(빨강, 오른쪽 축)과 KOSPI200 선물(파랑, 왼쪽 축)."""
    from PIL import Image, ImageDraw

    W, H, L, R, T, B = SHOT_WIDTH, 360, 64, 392, 52, 296
    fut, flow, prev = payload["fut"], payload["flow"], payload["prev"]
    n = len(fut)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    fmin, fmax = min(fut), max(fut)
    fp = (fmax - fmin) * 0.12 or 1
    qmin, qmax = min(flow), max(flow)
    qp = max((qmax - qmin) * 0.14, 300)
    lo, hi = fmin - fp, fmax + fp
    lo2, hi2 = qmin - qp, qmax + qp
    yf = lambda v: B - (B - T) * (v - lo) / (hi - lo)          # noqa: E731
    yq = lambda v: B - (B - T) * (v - lo2) / (hi2 - lo2)       # noqa: E731
    x = lambda k: L + (R - L) * k / max(1, n - 1)              # noqa: E731
    gray, dim = (134, 142, 150), (173, 181, 189)

    d.rectangle([L, T, R, B], fill=(251, 252, 253), outline=(227, 230, 236))
    d.text((12, 12), f"외국인 선물 × K200선물 ({payload['day']})", font=_gif_font(14, True), fill=(28, 35, 48))
    d.text((W - 12, 12), payload["time"][upto], font=_gif_font(14, True), fill=(247, 103, 7), anchor="ra")

    cf, cq = fut[upto], flow[upto]
    pct = (cf - prev) / prev * 100 if prev else 0.0
    c_col = RED if pct > 0 else BLUE if pct < 0 else gray
    q_col = RED if cq > 0 else BLUE if cq < 0 else gray
    d.text((14, 36), "●", font=_gif_font(9), fill=RED)
    d.text((28, 34), f"외국인 {_signed(cq)}억", font=_gif_font(12, True), fill=q_col)
    d.text((150, 36), "●", font=_gif_font(9), fill=BLUE)
    d.text((164, 34), f"K200선물 {cf:,.2f} ({pct:+.2f}%)", font=_gif_font(12, True), fill=c_col)

    for k, t in enumerate(payload["tick"]):
        X = x(t["i"])
        d.line([X, T, X, B], fill=(241, 243, 245))
        d.text((X, B + 8), t["l"], font=_gif_font(10), fill=gray, anchor="ma")
    for v in _nice_ticks(lo, hi):
        Y = yf(v)
        p = (v - prev) / prev * 100 if prev else 0
        col = RED if p > 0.02 else BLUE if p < -0.02 else gray
        d.text((L - 4, Y), f"{v:,.0f} ({p:+.1f}%)", font=_gif_font(8), fill=col, anchor="rm")
    for v in _nice_ticks(lo2, hi2):
        d.text((R + 5, yq(v)), _signed(v), font=_gif_font(9), fill=RED, anchor="lm")
    if lo2 < 0 < hi2:  # 0선
        for xx in range(L, R, 6):
            d.line([xx, yq(0), min(xx + 3, R), yq(0)], fill=dim)

    pts_f = [(x(k), yf(fut[k])) for k in range(upto + 1)]
    pts_q = [(x(k), yq(flow[k])) for k in range(upto + 1)]
    if len(pts_q) > 1:
        d.line(pts_q, fill=RED, width=2, joint="curve")
    if len(pts_f) > 1:
        d.line(pts_f, fill=BLUE, width=2, joint="curve")
    d.ellipse([pts_q[-1][0] - 3, pts_q[-1][1] - 3, pts_q[-1][0] + 3, pts_q[-1][1] + 3], fill=RED)
    d.ellipse([pts_f[-1][0] - 3, pts_f[-1][1] - 3, pts_f[-1][0] + 3, pts_f[-1][1] + 3], fill=BLUE)

    d.text((L, H - 16), "━ 외국인 선물 순매수 누적(우, 억원) · ━ KOSPI200 선물(좌)",
           font=_gif_font(9), fill=gray)
    d.text((W - 12, H - 16), "주간장 기준 · 야간장 미포함", font=_gif_font(9), fill=dim, anchor="ra")
    return img


def _signed(v) -> str:
    v = round(v)
    return ("+" if v > 0 else "-" if v < 0 else "") + f"{abs(v):,}"


def _render_gif(payload: dict, frames: list[int], path: Path) -> Path | None:
    try:
        from PIL import Image
    except ImportError:
        # 회사 PC 에 Pillow 가 없으면 한 번만 설치해 본다 (requirements.txt 에 있어 다음 장중 실행에서도 깔린다)
        print("  Pillow 가 없어 설치를 시도합니다", file=sys.stderr)
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                            "pillow"], timeout=240, check=False)
        except Exception:
            pass
        try:
            from PIL import Image
        except ImportError:
            print("  Pillow 설치 실패 — GIF 없이 진행합니다", file=sys.stderr)
            return None
    images = []
    for i in frames:
        im = _draw_gif_frame(payload, i)
        images.append(im.quantize(colors=128, method=Image.MEDIANCUT, dither=Image.NONE))
    durations = [90] * (len(images) - 1) + [2500]
    path.parent.mkdir(parents=True, exist_ok=True)
    images[0].save(path, save_all=True, append_images=images[1:], duration=durations, loop=0,
                   optimize=True, disposal=2)
    return path if path.exists() else None


# ------------------------------------------------------------------ 글 구성
def _first_sentence(text: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s", text)
    out = parts[0] if parts else text
    return out[:limit].strip()


def build_plan(mode: str, date: datetime, out_dir: Path, headless: bool = True, pw=None) -> dict | None:
    """글 하나를 만들 재료를 준비한다. 휴장일·자료 없음이면 None (그때는 발행하지 않는다).

    pw 를 주면 그 Playwright 인스턴스를 쓴다(한 프로세스에서 두 번 띄우지 않게).
    """
    import naver_blog_browser as bb
    from playwright.sync_api import sync_playwright

    label = "오전 데일리" if mode == "am" else "장마감 체크"
    title = f"{date:%Y.%m.%d} {label}"
    print(f"[재료] {title}")

    # 브라우저를 띄우기 전에 자료부터 확인한다 (휴장일이면 여기서 끝)
    if mode == "am" and not am_ready(date):
        print("  오늘자 오전 데일리 자료가 없습니다 (미국 휴장일이거나 아직 안 올라옴) → 발행하지 않습니다")
        return None
    if mode == "pm" and not pm_ready(date):
        print("  오늘자 장마감 리포트가 없습니다 (국내 휴장일이거나 아직 안 올라옴) → 발행하지 않습니다")
        return None

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    own_pw = pw is None
    if own_pw:
        pw = sync_playwright().start()

    shots: list[Path] = []
    meta: dict = {}
    gif: Path | None = None
    browser = bb.launch(pw, headless=headless)
    try:
        ctx = browser.new_context(viewport={"width": SHOT_WIDTH, "height": 1000},
                                  device_scale_factor=2, color_scheme="light",
                                  locale="ko-KR", timezone_id="Asia/Seoul")
        page = ctx.new_page()
        if mode == "am":
            shots, meta = _capture_am(page, date, out_dir)
            if shots:
                shots += _capture_fomc(page, date, out_dir)
                day, items = pick_strong(strong_items(), date, "us")
                if items:
                    shots += _capture_strong(page, day, "us", out_dir, "am-strong.png")
                    meta["strong_links"] = _strong_links(items)
                    meta["strong_day"] = day
        else:
            shots, meta = _capture_pm(page, date, out_dir)
            snap = page.evaluate("() => window.__SNAPSHOT__ || null") or {}
            meta["snapshot"] = snap
            gif = build_futures_gif(date, out_dir, snap)
            day, items = pick_strong(strong_items(), date, "kr")
            if items:
                shots += _capture_strong(page, day, "kr", out_dir, "pm-strong.png")
                meta["strong_links"] = _strong_links(items)
                meta["strong_day"] = day
            # GIF 가 없으면 정적 교차차트라도 넣는다 (같이 넣지는 않는다 — 예전 지시)
            if not gif:
                shots += [Path(p) for p in meta.get("cross") or [] if Path(p).exists()]
    finally:
        try:
            browser.close()
        except Exception:
            pass
        if own_pw:
            try:
                pw.stop()
            except Exception:
                pass

    if not shots and not gif:
        print("  캡처를 하나도 못 했습니다 → 발행하지 않습니다")
        return None

    blocks = _blocks(mode, date, meta, shots, gif)
    return {"mode": mode, "date": f"{date:%Y-%m-%d}", "title": title, "blocks": blocks,
            "images": [str(p) for p in shots] + ([str(gif)] if gif else []),
            "meta": {k: v for k, v in meta.items() if k not in ("snapshot", "cross")}}


def _strong_links(items: list[dict]) -> list[dict]:
    out = []
    for it in items:
        name = it.get("name") or it.get("ticker") or ""
        pct = it.get("changePct")
        label = f"{name} {pct:+.2f}% 상세 리포트" if isinstance(pct, (int, float)) else f"{name} 상세 리포트"
        out.append({"label": label, "url": f"{SITE}/strong/{it['file']}"})
    return out


def _blocks(mode: str, date: datetime, meta: dict, shots: list[Path], gif: Path | None) -> list[dict]:
    """에디터에 차례로 넣을 블록 목록. 링크 사이에는 빈 줄 한 줄."""
    news = pick_news(mode, limit=3)
    blocks: list[str] = []
    head = "간밤 미국증시 주요 뉴스" if mode == "am" else f"{date:%m/%d} 국내 증시 주요 뉴스"

    if mode == "am":
        notes = briefing_note(date)
        summary = _first_sentence(notes) or (
            f"{meta.get('headline', '')} ({' · '.join(meta.get('chips') or [])})".strip(" ()"))
        if summary:
            blocks.append("text:" + summary)
        if meta.get("putcall"):  # 헤드라인 캡처에 같이 담기지만 한 줄로도 남긴다
            blocks.append("text:" + meta["putcall"])
    else:
        summary = (meta.get("one") or "").strip()
        for prefix in ("▶", "한 줄 요약:", "한 줄 요약"):
            summary = summary[len(prefix):].strip() if summary.startswith(prefix) else summary
        if summary:
            blocks.append("text:" + summary)

    def take(prefix: str) -> list[str]:
        return [f"image:{p}" for p in shots if p.name.startswith(prefix)]

    # 요약 → 헤드라인(Put/Call) → 뉴스 → 지표 → (FOMC) → 신고가 → 강세종목
    if mode == "am":
        blocks += take("am-headline")
        if news:
            blocks += [f"text:■ {head}"] + _news_blocks(news)
        blocks += take("am-indicators") + take("am-fomc") + take("am-newhighs")
        blocks += take("am-strong")
    else:
        if news:
            blocks += [f"text:■ {head}"] + _news_blocks(news)
        blocks += take("pm-index")
        blocks += take("pm-flow")
        # 외국인 선물 교차차트: 정적 차트 대신 GIF 하나만, 투자자별 매매동향 아래에
        blocks += (["gif:" + str(gif)] if gif else []) + take("pm-cross")
        blocks += take("pm-theme") + take("pm-value") + take("pm-strong")

    links = meta.get("strong_links") or []
    if links:
        blocks += [f"text:■ {meta.get('strong_day', '')} 강세종목 리포트"]
        for k, lk in enumerate(links[:5]):
            if k:
                blocks.append("blank")
            blocks.append(f"link:{lk['label']}|{lk['url']}")

    # 각주 — 기준 시각은 화면에 적힌 것을 그대로 쓴다
    if mode == "am":
        when = re.sub(r"\s*기준.*$", "", (meta.get("sub") or "").strip()) or f"{date:%Y-%m-%d} 06:30 KST"
        blocks.append("text:※ " + f"{when} 기준 · 자료: Brian's 투자노트(자동 정리)")
    else:
        when = ((meta.get("snapshot") or {}).get("/api/status") or {}).get("now") or ""
        when = str(when)[:16]
        note = f"{when} 스냅샷 · 15:45 확정 수급" if when else "장 마감 후 자동 작성"
        blocks.append("text:※ " + f"{note} · KB증권 OpenAPI 기준 · 참고용")
    # 맨 아래 홈페이지 링크 — 두 줄로 나눠 한 줄짜리 문단으로 둔다(에디터 링크 선택이 정확해진다)
    blocks += [f"link:▶ Brian's 투자노트 바로가기|{SITE}/", f"link:{SITE}/|{SITE}/"]
    return blocks


def _news_blocks(news: list[dict]) -> list[str]:
    out: list[str] = []
    for k, row in enumerate(news):
        if k:
            out.append("blank")
        out.append(f"link:{link_label(row)}|{row['url']}")
    return out


def cleanup(out_dir: Path, days: int = 7) -> None:
    """일주일 넘은 캡처 폴더를 지운다 (디스크가 계속 쌓이지 않게)."""
    cutoff = datetime.now(KST) - timedelta(days=days)
    try:
        for d in Path(out_dir).iterdir():
            if not d.is_dir():
                continue
            try:
                m = datetime.strptime(d.name, "%Y-%m-%d").replace(tzinfo=KST)
            except ValueError:
                continue
            if m < cutoff:
                for f in sorted(d.rglob("*"), reverse=True):
                    try:
                        f.unlink() if f.is_file() else f.rmdir()
                    except OSError:
                        pass
                try:
                    d.rmdir()
                except OSError:
                    pass
    except OSError:
        pass
