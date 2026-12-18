"""장중 실시간 수급 (GitHub Actions용 예비): 회사 PC가 꺼져 있어도 사이트가 실시간 수급을 보여 주게 한다.

평일 08:00~16:05(KST) 1분마다 리포트 화면이 쓰는 API 응답을 모아 flow-live 브랜치의 snapshot.json을 갱신한다.
- 서버는 리포트 전용 모드(REPORT_ONLY)로 잠깐 켠다 (report.py와 같은 방식).
- 회사 PC가 최근 3분 안에 올린 스냅샷이 있으면 PC 것이 더 정확하므로(선물 분 단위 기록 포함) 건너뛴다.
- PC가 올린 futures_flow.json은 그대로 둔다.
- 오늘 장 데이터가 아직 없으면(개장 전·휴장일) 올리지 않는다 → 사이트는 전일 장마감을 그대로 보여 준다.
- 리포트 전용 서버는 투자자별 선물 순매수를 분 단위로 기록하지 않으므로, 여기서 1분마다 당일 누적값을 쌓아
  /api/futures 의 flows 로 넣는다 (교차차트의 외국인 빨간 선). 작업이 이어 뛸 때는 flow-live에 올라간 기록을 이어 받는다.
- 외국인 코스피·코스닥 현물 누적은 다음 증권 1분 기록(daum_spot)으로 장 시작부터 채운다 (교차차트 코스피·코스닥).
- 15:46 이후 한 번, 그날 기록을 main의 archive/날짜/futures_flow.json 으로 저장한다 (장마감 페이지 교차차트용, PC가 이미
  올렸으면 건너뜀).
한 번 실행은 최대 5시간 40분 (Actions 작업 시간 제한). 끝나면 워크플로가 다음 실행을 바로 띄워 하루 종일 이어 달린다
(장 시간이 아니면 기다리기만 한다 - 공개 저장소라 Actions 사용 시간 제한 없음).
"""

from __future__ import annotations
import tls_trust  # noqa: F401  (회사 PC 보안 장비 인증서: 윈도 인증서 저장소 사용)

import json
import re
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from market_issues import market_issues
import sector_alert

ROOT = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8000"
KST = timezone(timedelta(hours=9))
BRANCH = "flow-live"
KEYS = ("/api/status", "/api/market", "/api/macro", "/api/indices/intraday", "/api/themes", "/api/futures?minutes=1", "/api/top-value")
START, END = "08:00", "16:05"
MAX_RUN = timedelta(hours=13)  # 2026-11-25: 5시간 40분 뒤 이어달리기 시점(14:10)에 새 작업이 시작을 못 해 수집이 끊겼다 → 장 시간(08:00~16:05) 전체를 한 작업이 맡게 늘림
SESSION = ("0845", "1545")  # 선물 정규장 - 이 시간의 투자자별 누적 순매수를 분 단위로 쌓는다
FLOW_KEYS = ("외국인", "기관계", "개인", "외국인·코스피", "외국인·코스닥")  # 뒤의 둘은 현물(교차차트 코스피·코스닥)


def now() -> datetime:
    return datetime.now(KST)


def git(*args: str, inp: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, input=inp, capture_output=True, timeout=120)


def free_port(port: int = 8000) -> None:
    """윈도 PC 에서 작업을 취소하면(재시작) 그 작업이 띄운 리포트 서버가 안 죽고 남아, 새 작업이 새 서버를 못 띄우고
    옛 서버(옛 코드·옛 환경)에 접속하게 된다(2026-11-12: 인증서 수정 전 서버가 남아 강세 테마·거래대금이 계속 비었다).
    시작할 때 8000 포트를 잡고 있는 python 프로세스를 정리한다. 윈도에서만, python.exe 만 끈다."""
    if sys.platform != "win32":
        return
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=20).stdout
        pids = set()
        for ln in out.splitlines():
            c = ln.split()
            if len(c) >= 5 and c[1] == f"127.0.0.1:{port}" and c[2].endswith(":0") and c[-1].isdigit():
                pids.add(int(c[-1]))
        for pid in pids - {os.getpid()}:
            name = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=20).stdout
            if "python" in name.lower():
                subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True, timeout=20)
                print(f"  8000 포트의 옛 서버(PID {pid})를 정리함", flush=True)
        if pids:
            time.sleep(2)
    except Exception as e:
        print("  옛 서버 정리 실패:", type(e).__name__, e, flush=True)


def start_server() -> subprocess.Popen:
    free_port(8000)
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"],
                            cwd=ROOT, env={**os.environ, "REPORT_ONLY": "1"})
    for _ in range(40):
        try:
            if httpx.get(f"{URL}/api/status", timeout=3).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(1)
    proc.terminate()
    raise RuntimeError("서버를 시작하지 못했습니다.")


def snapshot(timeout: float = 60) -> dict:
    out = {}
    for k in KEYS:
        try:
            r = httpx.get(URL + k, timeout=timeout)
            if r.status_code == 200:
                out[k] = r.json()
        except httpx.HTTPError as e:
            print("  실패", k, type(e).__name__)
    return out


# ---- KB증권 Open API 접속 이상 알림 (2026-10 KB 공지: 해외 IP 접속 차단 예정 → 이 작업은 미국 GitHub 서버에서 돈다) ----
KB_ALERT_MIN = 5            # 장중(09:00~15:30)에 이만큼(분) 이어서 KB 시장 데이터를 못 받으면 텔레그램으로 한 번 알린다
KB_ALERT = {"since": None, "sent": "", "why": ""}


def telegram(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("  텔레그램 설정 없음:", text[:60], flush=True)
        return
    try:
        httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat, "text": text}, timeout=20)
    except httpx.HTTPError as e:
        print("  텔레그램 실패:", type(e).__name__, e, flush=True)


def kb_why() -> str:
    """KB 서버가 왜 못 주는지 한 줄 (리포트 서버가 받은 KB 오류 문구)."""
    try:
        r = httpx.get(URL + "/api/market", timeout=15)
        return f"HTTP {r.status_code} {r.text[:200]}"
    except httpx.HTTPError as e:
        return f"{type(e).__name__} {e}"[:200]


def kb_watch(t: datetime, ok: bool, why: str = "") -> None:
    """장중 KB 접속이 KB_ALERT_MIN 분 넘게 끊기면 한 번, 그 뒤 다시 되면 한 번 알린다 (하루 한 번씩)."""
    hm, day = t.strftime("%H:%M"), t.strftime("%Y-%m-%d")
    if ok:
        if KB_ALERT["sent"] == day:
            telegram(f"✅ KB증권 Open API 다시 연결됨 ({day} {hm})\n홈페이지 장중 수급이 다시 갱신됩니다.")
            KB_ALERT["sent"] = day + " 복구"
        KB_ALERT["since"] = None
        return
    if not ("09:00" <= hm <= "15:30"):
        return
    KB_ALERT["since"] = KB_ALERT["since"] or t
    KB_ALERT["why"] = why or KB_ALERT["why"]
    if t - KB_ALERT["since"] >= timedelta(minutes=KB_ALERT_MIN) and not KB_ALERT["sent"].startswith(day):
        KB_ALERT["sent"] = day
        telegram("⚠️ KB증권 Open API 접속 이상\n"
                 f"{KB_ALERT['since']:%H:%M}부터 {KB_ALERT_MIN}분 넘게 KB 시장 데이터를 못 받았습니다.\n홈페이지 장중 수급은 지수·현물 수급만 네이버·다음 값으로 대신 갱신합니다(선물·옵션·프로그램은 멈춤).\n"
                 f"원인 문구: {KB_ALERT['why'] or '알 수 없음'}\n"
                 "KB 해외 IP 차단(GitHub 서버는 미국)이면 회사 PC(국내 IP)에서 받도록 바꿔야 합니다.")
        print(hm, "KB 접속 이상 알림 보냄:", KB_ALERT["why"], flush=True)


def has_today(snap: dict, today: str) -> bool:
    market = snap.get("/api/market") or {}
    kospi = (snap.get("/api/indices/intraday") or {}).get("KGG01P") or {}
    return str(market.get("time", ""))[:8] == today or str(kospi.get("date", "")) == today


_themes_last: dict | None = None  # {date, time, themes} flow-live 의 themes_last.json


def remote_tree() -> tuple[dict | None, list[str]]:
    """flow-live의 현재 snapshot.json과 (snapshot.json 외) 파일 줄들."""
    if git("fetch", "-q", "origin", BRANCH).returncode:
        return None, []
    rows = [ln for ln in git("ls-tree", "FETCH_HEAD").stdout.decode().splitlines() if not ln.endswith("\tsnapshot.json")]
    try:
        snap = json.loads(git("show", "FETCH_HEAD:snapshot.json").stdout.decode("utf-8"))
    except ValueError:
        snap = None
    global _themes_last
    try:  # 마지막으로 실제 등락률이 있던 강세 테마 보관본(없거나 읽기 실패면 이전 값 유지)
        _themes_last = json.loads(git("show", "FETCH_HEAD:themes_last.json").stdout.decode("utf-8")) or _themes_last
    except ValueError:
        pass
    return snap, rows


def pc_active(remote: dict | None, t: datetime) -> bool:
    if not remote or remote.get("source") == "gh" or remote.get("date") != t.strftime("%Y%m%d"):
        return False
    try:
        hh, mm = map(int, str(remote.get("time", "")).split(":"))
    except ValueError:
        return False
    return (t.hour * 60 + t.minute) - (hh * 60 + mm) <= 3


def push(data: str, keep_rows: list[str], extra: dict | None = None) -> None:
    files = {"snapshot.json": data, **(extra or {})}
    rows = "".join(r + "\n" for r in keep_rows if r.split("\t")[-1] not in files)
    for name, body in files.items():
        blob = git("hash-object", "-w", "--stdin", inp=body.encode("utf-8")).stdout.decode().strip()
        rows += f"100644 blob {blob}\t{name}\n"
    tree = git("mktree", inp=rows.encode()).stdout.decode().strip()
    commit = git("commit-tree", tree, "-m", "실시간 수급 (Actions)").stdout.decode().strip()
    res = git("push", "-f", "-q", "origin", f"{commit}:refs/heads/{BRANCH}")
    if res.returncode:
        raise RuntimeError(res.stderr.decode(errors="replace")[:300])


def record_flows(snap: dict, flows: dict, t: datetime) -> None:
    """이번 분의 투자자별 선물 누적 순매수를 flows[HHMM] 에 쌓고, 스냅샷의 /api/futures 에 분 단위 기록으로 넣는다."""
    fut = snap.get("/api/futures?minutes=1")
    if not fut:
        return
    tm = t.strftime("%H%M")
    cur = fut.get("current_flows") or {}
    if SESSION[0] <= tm <= SESSION[1] and any(cur.get(k) is not None for k in FLOW_KEYS):
        flows[tm] = {"t": tm, **{k: cur[k] for k in FLOW_KEYS if cur.get(k) is not None}}
    elif SESSION[1] < tm <= "1605" and flows and any(cur.get(k) is not None for k in FLOW_KEYS):
        # 15:35 동시호가부터 실시간 값이 멈췄다가 장 뒤에 최종값으로 바뀐다 → 15:45 마지막 점을 최신 값으로 계속 갱신
        flows[SESSION[1]] = {"t": SESSION[1], **{k: cur[k] for k in FLOW_KEYS if cur.get(k) is not None}}
    if flows and not fut.get("flows"):
        fut["flows"] = [flows[k] for k in sorted(flows)]
        fut["flow_date"] = t.strftime("%Y%m%d")


DAUM = "https://finance.daum.net/api/investor/{m}/times?page=1&perPage=500"
DAUM_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36",
                "Referer": "https://finance.daum.net/"}


def daum_spot(t: datetime) -> dict[str, dict]:
    """다음 증권 '시간대별 투자자 매매동향'(1분 간격 당일 누적, 원)으로 외국인 코스피·코스닥 현물 누적(억원)을
    {HHMM: {"외국인·코스피": …, "외국인·코스닥": …}} 로. KB 값을 1분마다 쌓는 것과 달리 장 시작부터 다 받을 수 있어,
    작업이 늦게 켜지거나 끊겨도 빈칸이 없다. 가끔 섞이는 0(집계 중) 은 뺀다."""
    out: dict[str, dict] = {}
    day = t.strftime("%Y-%m-%d")
    for m, key in (("KOSPI", "외국인·코스피"), ("KOSDAQ", "외국인·코스닥")):
        try:
            rows = httpx.get(DAUM.format(m=m), headers=DAUM_HEADERS, timeout=10).json().get("data") or []
        except (httpx.HTTPError, ValueError):
            continue
        for r in rows:
            v, tm = r.get("foreignStraightPurchasePrice"), str(r.get("time", ""))[:5].replace(":", "")
            if not str(r.get("date", "")).startswith(day) or v is None or len(tm) != 4 or (v == 0 and tm > "0905"):
                continue
            out.setdefault(tm, {})[key] = round(v / 1e8)
        # 한 분만 크게 튀었다가 바로 돌아오는 값(집계 오류)은 뺀다
        ts = sorted(k for k in out if key in out[k])
        for i in range(1, len(ts) - 1):
            a, v, c = out[ts[i - 1]].get(key), out[ts[i]][key], out[ts[i + 1]].get(key)
            if a is not None and c is not None and (v - a) * (v - c) > 0 and min(abs(v - a), abs(v - c)) > 4 * max(30, abs(c - a)):
                del out[ts[i]][key]
    return {k: v for k, v in out.items() if v}


def add_spot(snap: dict, flows: dict, spot: dict) -> None:
    """다음 증권 외국인 현물 누적을 분 단위 기록에 덮어 넣는다 (선물 값과 같은 시각 칸에)."""
    fut = snap.get("/api/futures?minutes=1")
    if not fut or not spot:
        return
    keys = {k for v in spot.values() for k in v}
    for r in list(flows.values()) + list(fut.get("flows") or []):  # 다음 증권 값이 기준: 지난번에 넣은 값은 지우고 다시 넣는다
        for k in keys:
            r.pop(k, None)
    for tm, v in spot.items():
        flows.setdefault(tm, {"t": tm}).update(v)
    last = spot[max(spot)]
    fut.setdefault("current_flows", {}).update(last)
    rows = {r["t"]: r for r in fut.get("flows") or [] if r.get("t")}
    for tm, v in spot.items():
        rows.setdefault(tm, {"t": tm}).update(v)
    fut["flows"] = [rows[k] for k in sorted(rows)]
    fut.setdefault("flow_date", now().strftime("%Y%m%d"))


def add_opt(snap: dict, flows: dict, t: datetime) -> None:
    """외국인 콜·풋옵션 당일 순매수(억원, KB IVSA0070)를 분 단위 기록에 '외국인·콜'·'외국인·풋' 으로 쌓는다.
    홈의 '합산 추이'(나만 보는 그래프: 외국인 현물+선물+(콜+풋)×10)가 쓴다. 쌓기 시작한 시각부터만 있다."""
    tm = t.strftime("%H%M")
    if not (SESSION[0] <= tm <= SESSION[1]):
        return
    fut = snap.get("/api/futures?minutes=1")
    fx = next((r for r in ((snap.get("/api/market") or {}).get("investors") or []) if r.get("name") == "외국인"), None)
    if not fut or not fx or fx.get("call") is None or fx.get("put") is None:
        return
    v = {"외국인·콜": fx["call"], "외국인·풋": fx["put"]}
    flows.setdefault(tm, {"t": tm}).update(v)
    fut.setdefault("current_flows", {}).update(v)
    rows = {r["t"]: r for r in fut.get("flows") or [] if r.get("t")}
    rows.setdefault(tm, {"t": tm}).update(v)
    fut["flows"] = [rows[k] for k in sorted(rows)]
    fut.setdefault("flow_date", t.strftime("%Y%m%d"))


YF_NQ = "https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?range=2d&interval=1m"  # range=1d 는 미국 동부 자정부터만 줘서 한국 09:00 부터의 흐름이 빠진다(2026-12-18) → 2d 로 받아 오늘(KST) 것만 거른다


def add_nq(snap: dict, t: datetime) -> None:
    """나스닥 선물(CME@NQ) 당일 흐름 - 야후 NQ=F 1분봉에서 오늘(KST) 09:00~지금(최대 15:30)을 /api/indices/intraday 에 넣는다.
    코스피·코스닥 미니차트와 같은 09:00~15:30 고정 축으로 그린다. 기준선(전일 종가) = KB 값 - 전일 대비 (야후 previousClose 와 같다).
    야후가 안 되면 그대로 둔다(직전 스냅샷 값이 이어짐)."""
    today, hm = t.strftime("%Y%m%d"), t.strftime("%H%M")
    try:
        res = httpx.get(YF_NQ, headers=NAVER_HEADERS, timeout=10).json()["chart"]["result"][0]
        pts = []
        for ts, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
            if c is None:
                continue
            k = datetime.fromtimestamp(ts, KST)
            tm = k.strftime("%H%M")
            if k.strftime("%Y%m%d") == today and "0900" <= tm <= min(hm, "1530"):
                pts.append({"t": tm, "c": round(c, 2)})
        pts = list({p["t"]: p for p in pts}.values())  # 같은 분이 두 번 오면 마지막 값 하나만
        cur = next((i for i in ((snap.get("/api/market") or {}).get("indices") or []) if i.get("id") == "CME@NQ"), None)
        if cur and cur.get("value") is not None:
            prev = round(cur["value"] - (cur.get("change") or 0), 2)
        else:
            prev = res["meta"].get("previousClose") or res["meta"].get("chartPreviousClose")
        if len(pts) >= 2 and prev:
            snap.setdefault("/api/indices/intraday", {})["CME@NQ"] = {"date": today, "prev_close": prev, "points": pts}
    except Exception as e:
        print("  나스닥 선물 분봉 못 받음", type(e).__name__, flush=True)


# ---- KB 서버가 꺼졌을 때 대신 쓰는 값 (네이버·다음) ----
# 2026-11-09 08:37~08:57 KB Open API 접속 시간 초과로 홈페이지 장중 수급이 통째로 멈췄다.
# KB 가 /api/market 을 못 주면 직전 스냅샷을 바탕으로 지수(네이버 실시간)·지수 분봉(네이버 차트)·
# 개인/외국인/기관 코스피·코스닥 현물 누적(다음 증권)만 새로 채워 올린다. 선물·옵션·프로그램 칸은 직전 KB 값 그대로.
NAVER_RT = "https://polling.finance.naver.com/api/realtime/domestic/index/{m}"
NAVER_MIN = "https://api.stock.naver.com/chart/domestic/index/{m}/minute?startDateTime={d}0900&endDateTime={d}1530"
FB_INDEX = (("KGG01P", "KOSPI", "KOSPI"), ("QGG01P", "KOSDAQ", "KOSDAQ"))


def _f(v) -> float | None:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def fallback_market(remote: dict | None, t: datetime) -> dict:
    """KB 없이 만든 /api/market · /api/indices/intraday (못 받은 칸은 빠진다)."""
    today = t.strftime("%Y%m%d")
    old = ((remote or {}).get("data") or {}) if (remote or {}).get("date") == today else {}
    market = json.loads(json.dumps(old.get("/api/market") or {"indices": [], "investors": []}))
    intraday = json.loads(json.dumps(old.get("/api/indices/intraday") or {}))
    got = False
    for code, name, m in FB_INDEX:
        try:
            d = httpx.get(NAVER_RT.format(m=m), headers=NAVER_HEADERS, timeout=10).json()["datas"][0]
            val, chg, pct = _f(d.get("closePrice")), _f(d.get("compareToPreviousClosePrice")), _f(d.get("fluctuationsRatio"))
            if val is None:
                continue
            if (d.get("compareToPreviousPrice") or {}).get("code") in ("4", "5") and chg and chg > 0:
                chg = -chg
            row = {"id": code, "name": name, "value": val, "change": chg, "change_pct": pct}
            ix = market.setdefault("indices", [])
            for i, r in enumerate(ix):
                if r.get("id") == code:
                    ix[i] = {**r, **row}
                    break
            else:
                ix.append(row)
            got = True
        except Exception as e:
            print("  대체 지수 실패", m, type(e).__name__)
            continue
        try:
            rows = httpx.get(NAVER_MIN.format(m=m, d=today), headers=NAVER_HEADERS, timeout=10).json()
            pts = [{"t": r["localDateTime"][8:12], "c": r["currentPrice"]} for r in rows
                   if str(r.get("localDateTime", "")).startswith(today) and r.get("currentPrice") is not None]
            if pts:
                intraday[code] = {"date": today, "prev_close": round(val - (chg or 0), 2), "points": pts}
        except Exception as e:
            print("  대체 분봉 실패", m, type(e).__name__)
    names = {"개인": "individualStraightPurchasePrice", "외국인": "foreignStraightPurchasePrice",
             "기관계": "institutionStraightPurchasePrice"}
    for m, col in (("KOSPI", "kospi"), ("KOSDAQ", "kosdaq")):
        try:
            rows = httpx.get(DAUM.format(m=m).replace("perPage=500", "perPage=1"), headers=DAUM_HEADERS, timeout=10).json().get("data") or []
        except (httpx.HTTPError, ValueError):
            continue
        if not rows or not str(rows[0].get("date", "")).startswith(t.strftime("%Y-%m-%d")):
            continue
        inv = market.setdefault("investors", [])
        for nm, key in names.items():
            v = rows[0].get(key)
            if v is None:
                continue
            r = next((x for x in inv if x.get("name") == nm), None)
            if r is None:
                r = {"name": nm}
                inv.append(r)
            r[col] = round(v / 1e8)
            got = True
    if not got:
        return {}
    market["time"] = today
    market["fallback"] = f"KB 접속 안 됨 → 지수·현물 수급은 네이버·다음 {t:%H:%M} (선물·옵션은 마지막 KB 값)"
    out = {"/api/market": market}
    if intraday:
        out["/api/indices/intraday"] = intraday
    return out


def seed_flows(remote: dict | None, today: str) -> dict:
    """앞선 작업이 flow-live에 올린 오늘 분 단위 기록을 이어 받는다."""
    if not remote or remote.get("date") != today:
        return {}
    fut = (remote.get("data") or {}).get("/api/futures?minutes=1") or {}
    if fut.get("flow_date") != today:
        return {}
    return {r["t"]: r for r in fut.get("flows") or [] if r.get("t")}


def save_archive(snap: dict, t: datetime) -> bool:
    """장 마감 뒤 한 번: 그날 선물 1분봉 + 분 단위 기록을 main의 archive/날짜/futures_flow.json 으로 (PC가 올렸으면 건너뜀)."""
    fut = snap.get("/api/futures?minutes=1") or {}
    if fut.get("flow_date") != t.strftime("%Y%m%d") or len(fut.get("flows") or []) < 2:
        return False
    rel = f"archive/{t:%Y-%m-%d}/futures_flow.json"
    git("pull", "-q", "--rebase", "origin", "main")
    path = ROOT / rel
    if path.exists():
        print("이미 저장됨:", rel)
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fut, ensure_ascii=False), encoding="utf-8")
    git("add", rel)
    git("commit", "-q", "-m", f"선물 수급 기록 {t:%Y-%m-%d} (Actions)", "--", rel)
    for _ in range(3):
        if git("push", "-q", "origin", "HEAD:main").returncode == 0:
            print("저장:", rel)
            return True
        git("pull", "-q", "--rebase", "origin", "main")
    print("archive 저장 실패")
    return False


NAVER = "https://m.stock.naver.com/api/stocks/industry"
NAVER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36",
                 "Referer": "https://m.stock.naver.com/"}


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").replace("+", ""))
    except (TypeError, ValueError):
        return None


def _pct(s: dict) -> float | None:
    pct = _num(s.get("fluctuationsRatio"))
    if pct is not None and pct > 0 and (s.get("compareToPreviousPrice") or {}).get("name") in ("FALLING", "LOWER_LIMIT"):
        pct = -pct
    return pct


def _market(s: dict) -> str:
    ex = s.get("stockExchangeType") or {}
    code = str(ex.get("code") or ex.get("nameEng") or s.get("stockExchangeName") or s.get("sosok") or "").upper()
    if code in ("KS", "KOSPI", "0", "KOSPI200"):
        return "kospi"
    if code in ("KQ", "KOSDAQ", "1"):
        return "kosdaq"
    return ""


_logged = False


def market_map(per_sector: int = 30) -> dict | None:
    """네이버 증권 업종(섹터)별 종목 등락 → 사이트 '맵'(트리맵). 시장별로 업종 안 종목을 시가총액 순으로."""
    global _logged
    try:
        with httpx.Client(headers=NAVER_HEADERS, timeout=10, follow_redirects=True) as http:
            groups = http.get(NAVER, params={"page": 1, "pageSize": 100}).json().get("groups", [])
            out = {"kospi": [], "kosdaq": []}
            for g in groups:
                stocks = []
                for page in range(1, 6):  # 반도체처럼 100종목이 넘는 업종은 여러 쪽 (정렬이 등락순이라 1쪽만 보면 대형주가 빠진다)
                    try:
                        rows = http.get(f"{NAVER}/{g['no']}", params={"page": page, "pageSize": 100}).json().get("stocks", [])
                    except Exception:
                        break
                    stocks += rows
                    if len(rows) < 100:
                        break
                if not stocks:
                    continue
                if stocks and not _logged:
                    print("  맵 종목 필드:", {k: stocks[0][k] for k in list(stocks[0])[:25]}, flush=True)
                    _logged = True
                by = {"kospi": [], "kosdaq": []}
                for st in stocks:
                    mk, pct, cap = _market(st), _pct(st), _num(st.get("marketValue"))
                    if mk and pct is not None:
                        by[mk].append({"n": st.get("stockName"), "p": round(pct, 2), "v": cap or 0})
                for mk, rows in by.items():
                    if not rows:
                        continue
                    rows.sort(key=lambda r: r["v"], reverse=True)
                    tot = sum(r["v"] for r in rows) or 0
                    pct = (sum(r["p"] * r["v"] for r in rows) / tot) if tot else sum(r["p"] for r in rows) / len(rows)
                    out[mk].append({"s": g.get("name"), "p": round(pct, 2), "v": tot, "st": rows[:per_sector]})
            for mk in out:
                out[mk].sort(key=lambda r: r["v"], reverse=True)
            print("  맵:", {k: (len(v), sum(len(x["st"]) for x in v)) for k, v in out.items()}, flush=True)
            return out if out["kospi"] or out["kosdaq"] else None
    except Exception as e:
        print("  맵 실패:", type(e).__name__, e, flush=True)
        return None


def parse_issue_keywords(body: str) -> list[list[str]]:
    """키워드 파일 → 이슈 최대 2개. '---' 줄로 이슈를 나누고, 각 이슈는 키워드 최대 3개 + ('제목:...')."""
    issues = []
    for block in re.split(r"(?m)^\s*-{3,}\s*$", body):
        lines = block.splitlines()
        # '제목: ...' 줄이 있으면 카드에 그 제목을 쓴다 (예: 제목: 창신메모리발 메모리주 급락)
        title = next((ln.split(":", 1)[1].strip() for ln in lines if re.match(r"\s*제목\s*:", ln)), "")
        rest = "\n".join(ln for ln in lines if not re.match(r"\s*제목\s*:", ln))
        kws = [k.strip() for k in re.split(r"[,\n]", rest) if k.strip()][:3]
        if kws:
            issues.append(kws + ([f"제목:{title}"] if title else []))
    return issues[:2]


def issue_keywords(today: str) -> list[list[str]]:
    """사이트(관리자)에서 입력해 main에 올린 오늘의 핵심 이슈 키워드: issue_keywords/YYYYMMDD-HHMM.txt 중 오늘 마지막 파일.
    파일 하나가 그 시점의 전체 지정(최대 2개 이슈). 빈 파일이면 지정 해제."""
    if git("fetch", "-q", "origin", "main:refs/remotes/origin/main").returncode:
        return []
    names = [n for n in git("ls-tree", "--name-only", "origin/main", "issue_keywords/").stdout.decode().split()
             if n.split("/")[-1].startswith(today)]
    if not names:
        return []
    return parse_issue_keywords(git("show", f"origin/main:{sorted(names)[-1]}").stdout.decode("utf-8", "replace"))


def drop_future_points(snap: dict, t: datetime) -> None:
    """KB 지수 분봉에 가끔 아직 오지 않은 시각의 점(전날 같은 시각 값으로 보이는 15:14 등)이 섞여 온다
    → 미니차트가 그 시각까지 늘어나며 선이 튄다. 오늘 자료에서 지금 시각보다 뒤의 점은 버린다."""
    ix = snap.get("/api/indices/intraday") or {}
    today, hm = t.strftime("%Y%m%d"), t.strftime("%H%M")
    for code, d in ix.items():
        pts = d.get("points") or []
        if str(d.get("date")) == today and pts:
            keep = [p for p in pts if str(p.get("t", "")) <= hm]
            if len(keep) != len(pts):
                print("  미래 시각 분봉 제거:", code, len(pts) - len(keep), "개", flush=True)
                d["points"] = keep


def clear_stale_intraday(snap: dict, t: datetime) -> None:
    """KB 국내 지수 분봉은 개장 전은 물론 개장 뒤 한동안(09:09 에도 확인)도 전날 한 장(09:00~15:30, 381개)으로 온다
    → 화면이 어제 차트를 오늘 것처럼 그린다. 오늘 날짜가 아닌데 지금 시각보다 뒤의 점이 있으면 '어제 것'으로 보고 비운다
    (오늘 분봉은 지금 시각 뒤의 점을 가질 수 없다). 기준선은 어제 종가(= 지금 지수 - 전일 대비)로 맞춘다."""
    hm, today = t.strftime("%H%M"), t.strftime("%Y%m%d")
    ix = snap.get("/api/indices/intraday") or {}
    now_ix = {i.get("id"): i for i in ((snap.get("/api/market") or {}).get("indices") or [])}
    for code in ("KGG01P", "QGG01P"):
        d = ix.get(code)
        pts = (d or {}).get("points") or []
        if not pts or str(d.get("date") or "") == today:
            continue
        if max(str(p.get("t", "")) for p in pts) > hm:
            d["points"] = []
            d["date"] = today
            cur = now_ix.get(code) or {}
            if cur.get("value") is not None:
                d["prev_close"] = round(cur["value"] - (cur.get("change") or 0), 2)
            print("  어제 지수 분봉을 비움", code, len(pts), "개", flush=True)
            try:  # KB 가 오늘 분봉을 아직 안 줄 때를 위해 네이버 오늘 분봉으로 채운다 (KB 가 오늘 것을 주면 그때부터 KB 값)
                rows = httpx.get(NAVER_MIN.format(m="KOSPI" if code == "KGG01P" else "KOSDAQ", d=today), headers=NAVER_HEADERS, timeout=10).json()
                d["points"] = [{"t": r["localDateTime"][8:12], "c": r["currentPrice"]} for r in rows
                               if str(r.get("localDateTime", "")).startswith(today) and r.get("currentPrice") is not None
                               and r["localDateTime"][8:12] <= hm]
                print("  네이버 오늘 분봉으로 채움", code, len(d["points"]), "개", flush=True)
            except Exception as e:
                print("  네이버 오늘 분봉 못 받음", code, type(e).__name__, flush=True)


def clear_stale_bond(snap: dict, t: datetime) -> None:
    """국고채 10년 금리는 채권 시장이 09:00 에 열려야 오늘 값이 생긴다. 날짜가 오늘이 아닌(어제) 값은 비워 '데이터 없음'으로 두고,
    오늘 값이 들어오면 그때 채운다. 날마다 개장 전에 저절로 다시 비워진다(어제 날짜이므로)."""
    macro = snap.get("/api/macro")
    b = (macro or {}).get("treasury_10y")
    if b and str(b.get("date") or "")[:8] != t.strftime("%Y%m%d"):
        macro["treasury_10y"] = None
        print("  국고채 금리가 어제 값이라 비움:", b.get("date"), flush=True)


def keep_previous(snap: dict, remote: dict | None, today: str) -> None:
    """KB 응답이 가끔 비거나 짧게 오면(예: 코스닥 분봉 0개) 화면 차트가 빈다 → 직전 스냅샷 값을 이어 쓴다."""
    if not remote or remote.get("date") != today:
        return
    old = remote.get("data") or {}
    for k, v in old.items():
        if k not in snap:
            snap[k] = v
    new_ix, old_ix = snap.get("/api/indices/intraday") or {}, old.get("/api/indices/intraday") or {}
    for code, prev in old_ix.items():
        cur = new_ix.get(code) or {}
        # 장 시작 전 스냅샷에는 전날 한 장(391개)이 들어 있다 → 날짜가 더 새로우면 점 수가 적어도 오늘 것을 쓴다
        if str(cur.get("date") or "") > str(prev.get("date") or ""):
            continue
        if len(cur.get("points") or []) < len(prev.get("points") or []):
            new_ix[code] = prev
    if new_ix:
        snap["/api/indices/intraday"] = new_ix


NIGHT_KEY = "/api/futures?minutes=1"


def keep_night(snap: dict, remote: dict | None, today: str, hm: str) -> None:
    """야간선물 마감값. KB 선물 시세는 주간 개장(08:45) 전에는 야간장 마지막 가격·야간 누적 거래량을 그대로 주므로(주간 분봉 합계보다 4만 계약쯤 많다),
    08:45 직전 시세를 snap[...]["night"] 에 적어 두고 하루 종일 이어 보낸다(홈 선물 칸 '🌙 야간선물 마감'). 08:45 뒤에 시작한 작업은 직전 스냅샷 값을 이어 받는다."""
    fut = snap.get(NIGHT_KEY)
    if not isinstance(fut, dict):
        return
    f = fut.get("futures") or {}
    if "06:00" <= hm < "08:45" and f.get("price") is not None and f.get("change_pct") is not None:
        fut["night"] = {"price": f["price"], "change": f.get("change"), "change_pct": f["change_pct"], "volume": f.get("volume"), "at": hm}
        return
    if hm >= "08:45" and remote and remote.get("date") == today:
        old = ((remote.get("data") or {}).get(NIGHT_KEY) or {}).get("night")
        if old and "night" not in fut:
            fut["night"] = old


def themes_all_zero(t: dict | None) -> bool:
    """강세 테마가 비었거나 전부 0.00% (개장 전: 네이버 테마 등락률이 모두 0 이라 순서가 아무 의미가 없다)."""
    rows = (t or {}).get("themes") or []
    return not rows or all(not (r.get("change_pct") or 0) for r in rows)


def keep_themes(snap: dict, today: str, hm: str, extra: dict) -> None:
    """① 장중 실제 값이 있는 테마를 5분마다 themes_last.json 에 보관한다(장마감 리포트가 실패해도 다음 날 개장 전에 직전 거래일 테마를 보여 주려고).
    ② 개장 전(~09:30)에 오늘 테마가 전부 0.00% 면 보관본(날짜가 오늘보다 앞)을 stale_day 와 함께 올린다."""
    global _themes_last
    th = snap.get("/api/themes")
    if not themes_all_zero(th):
        if _themes_last is None or _themes_last.get("date") != today or int(hm[-2:]) % 5 == 0:
            _themes_last = {"date": today, "time": hm, "themes": th}
            extra["themes_last.json"] = json.dumps(_themes_last, ensure_ascii=False)
        return
    last = _themes_last
    if hm < "09:30" and last and str(last.get("date")) < today and not themes_all_zero(last.get("themes")):
        snap["/api/themes"] = {**last["themes"], "stale_day": last["date"]}
        print(f"  테마: 오늘은 전부 0.00% 라 직전 거래일({last['date']} {last.get('time')}) 강세 테마를 올림", flush=True)


_kicked: dict = {"day": "", "slots": set()}
CONSENSUS_SLOTS = (("08:40", "09:40"), ("21:00", "22:00"))  # (시작, 이 시각 넘으면 건너뜀)


def kick_consensus(t: datetime) -> None:
    """평일 08:40·21:00에 목표주가 변동 리포트(consensus-report.yml)를 띄운다.
    아침 판은 전날 밤 이후 새로 나온 리포트, 밤 판은 오후 발간분까지 더한 그날 전체.
    이 작업은 이어달리기로 늘 떠 있어서 GitHub 예약(몇 시간씩 늦음)이나 루틴보다 확실하다."""
    hm, d = t.strftime("%H:%M"), t.strftime("%Y-%m-%d")
    if t.weekday() >= 5:
        return
    if _kicked["day"] != d:
        _kicked["day"], _kicked["slots"] = d, set()
    due = [a for a, b in CONSENSUS_SLOTS if a <= hm < b and a not in _kicked["slots"]]
    if not due:
        return
    _kicked["slots"].update(due)
    try:
        r = subprocess.run(["gh", "workflow", "run", "consensus-report.yml", "--ref", "main"], cwd=ROOT,
                           capture_output=True, timeout=60)
        print(hm, "목표주가 리포트 실행 요청:", r.returncode, r.stderr.decode(errors="replace")[-200:], flush=True)
    except Exception as e:
        print(hm, "목표주가 리포트 실행 요청 실패:", type(e).__name__, e, flush=True)


_close: dict = {"day": "", "slots": set()}
CLOSE_SLOTS = (("15:52", "18:30"), ("16:45", "18:30"))  # 장마감 리포트 실행 요청 (두 번째는 첫 번째가 막혔을 때 예비)


def kick_close(t: datetime) -> None:
    """평일 15:52(예비 16:45)에 장마감 리포트(close-report.yml, mode=close)를 띄운다 → 리포트·텔레그램·퇴근길 음성.
    2026-11-06: 15:55 클라우드 루틴 요청이 오지 않고 GitHub 예약도 하나도 돌지 않아 리포트·음성이 통째로 빠졌다.
    이 작업은 이어달리기로 늘 떠 있어서 더 확실하다. 이미 보냈으면(archive/날짜/.close_sent) 워크플로가 알아서 건너뛰고,
    휴장일은 report.py 가 걸러 낸다."""
    hm, d = t.strftime("%H:%M"), t.strftime("%Y-%m-%d")
    if t.weekday() >= 5:
        return
    if _close["day"] != d:
        _close["day"], _close["slots"] = d, set()
    due = [a for a, b in CLOSE_SLOTS if a <= hm < b and a not in _close["slots"]]
    if not due:
        return
    _close["slots"].update(due)
    try:
        r = subprocess.run(["gh", "workflow", "run", "close-report.yml", "--ref", "main", "-f", "mode=close", "-f", "send=true"],
                           cwd=ROOT, capture_output=True, timeout=60)
        print(hm, "장마감 리포트 실행 요청:", r.returncode, r.stderr.decode(errors="replace")[-200:], flush=True)
    except Exception as e:
        print(hm, "장마감 리포트 실행 요청 실패:", type(e).__name__, e, flush=True)


_ew = {"last": ""}


def earnings_tick(t: datetime) -> None:
    """10분마다 실적 속보 감시(earnings_watch.py): earnings-live 브랜치 갱신 → 텔레그램 알림 → 급증 종목 요약 보고서 실행.
    GitHub 예약(10분)이 하루 몇 번밖에 안 돌아 알림이 몇 시간씩 늦었기 때문에 늘 떠 있는 이 작업에서 돌린다."""
    key = t.strftime("%Y%m%d%H") + str(t.minute // 10)
    if _ew["last"] == key:
        return
    _ew["last"] = key
    out = ROOT / "out"
    for n in ("earnings.json", "messages.json", "report_queue.json"):
        (out / n).unlink(missing_ok=True)
    git("fetch", "-q", "origin", "+earnings-live:refs/remotes/origin/earnings-live")
    r = subprocess.run([sys.executable, "earnings_watch.py"], cwd=ROOT, capture_output=True, timeout=300)
    log = (r.stdout + r.stderr).decode(errors="replace").strip().splitlines()
    print(t.strftime("%H:%M"), "실적 감시:", r.returncode, log[-1] if log else "", flush=True)
    if (out / "earnings.json").exists():
        blob = git("hash-object", "-w", "--stdin", inp=(out / "earnings.json").read_bytes()).stdout.decode().strip()
        tree = git("mktree", inp=f"100644 blob {blob}\tearnings.json\n".encode()).stdout.decode().strip()
        commit = git("commit-tree", tree, "-m", f"실적 속보 {t:%Y-%m-%d %H:%M}").stdout.decode().strip()
        res = git("push", "-f", "-q", "origin", f"{commit}:refs/heads/earnings-live")
        if res.returncode:  # 저장 못 했으면 알림도 보내지 않는다 (다음에 다시 감지해 보냄)
            print("  earnings-live 올리기 실패:", res.stderr.decode(errors="replace")[:200], flush=True)
            return
    r = subprocess.run([sys.executable, "earnings_watch.py", "--send"], cwd=ROOT, capture_output=True, timeout=120)
    out_txt = (r.stdout + r.stderr).decode(errors="replace").strip()
    if out_txt:  # 오류(stderr)도 남긴다: 전엔 보내기 실패가 로그에 안 보였다
        print("  ", out_txt[-400:], flush=True)
    kick_surge_report(t, out / "report_queue.json")


def kick_surge_report(t: datetime, queue: Path) -> None:
    """국내 실적 급증 카드가 나간 종목마다 요약 보고서(surge-report.yml)를 띄운다 → 텔레그램 PDF, surge-reports 브랜치."""
    try:
        items = json.loads(queue.read_text(encoding="utf-8")) if queue.exists() else []
    except ValueError:
        items = []
    if not items:
        return
    try:
        r = subprocess.run(["gh", "workflow", "run", "surge-report.yml", "--ref", "main", "-f", "items=" + ",".join(items)],
                           cwd=ROOT, capture_output=True, timeout=60)
        print(t.strftime("%H:%M"), "요약 보고서 실행 요청:", items, r.returncode, r.stderr.decode(errors="replace")[-200:], flush=True)
    except Exception as e:
        print(t.strftime("%H:%M"), "요약 보고서 실행 요청 실패:", type(e).__name__, e, flush=True)


def main() -> None:
    """한 번 실행은 최대 MAX_RUN. 장 시간이 아니면 기다리고, 끝나면 워크플로가 다음 실행을 이어 띄운다(이어달리기).
    그래서 예약 실행이 늦거나 시작 루틴이 실패해도 매일 08:00부터 돈다."""
    began = now()
    proc: subprocess.Popen | None = None
    flows: dict = {}
    last_map: dict | None = None
    last_kws: list[str] | None = None
    day = ""
    misses = 0  # 서버가 /api/market 을 못 준 횟수 (이어지면 서버를 다시 띄운다)
    seeded = archived = False
    try:
        while now() - began < MAX_RUN:
            t = now()
            hm, today = t.strftime("%H:%M"), t.strftime("%Y%m%d")
            kick_consensus(t)
            kick_close(t)
            try:
                earnings_tick(t)
            except Exception as e:
                print(hm, "실적 감시 실패:", type(e).__name__, e, flush=True)
            try:  # 섹터 급변동 알림 (09:05~15:20 1분마다, 같은 업종은 하루 한 번)
                sector_alert.tick(t)
            except Exception as e:
                print(hm, "섹터 급변동 감시 실패:", type(e).__name__, e, flush=True)
            if t.weekday() >= 5 or not (START <= hm <= END):
                if proc:  # 장 끝: 서버를 내렸다가 다음 날 새로 띄운다 (KB 접속 토큰도 새로)
                    proc.terminate()
                    proc = None
                    print(hm, "장 시간 끝 → 다음 장까지 대기")
                time.sleep(60)
                continue
            if today != day:
                day, flows, seeded, archived = today, {}, False, False
            if proc is None or proc.poll() is not None:  # 서버가 꺼졌거나 죽었으면 다시 띄운다
                try:
                    proc = start_server()
                    misses = 0
                except RuntimeError as e:
                    print(hm, "서버 시작 실패, 5분 뒤 다시:", e)
                    kb_watch(t, False, f"리포트 서버 시작 실패: {e}")
                    time.sleep(300)
                    continue
            try:
                snap = snapshot(12 if misses else 60)  # KB 가 안 될 때는 짧게 기다리고 네이버·다음 값으로 넘어간다
                # 서버가 답을 못 주는데 직전 값을 그대로 다시 올리면 시각만 바뀌고 수치는 멈춘 화면이 된다
                # → 올리지 않고(화면의 기준 시각이 멈춰 이상을 알 수 있다) 세 번 이어지면 서버를 다시 띄운다
                fb = False  # 이번 분은 KB 대신 네이버·다음 값
                if "/api/market" not in snap:
                    misses += 1
                    kb_watch(t, False, kb_why())
                    if misses >= 3 and proc:
                        proc.terminate()
                        proc = None
                        print(hm, "서버 다시 띄움", flush=True)
                    remote, keep = remote_tree()
                    alt = fallback_market(remote, t) if START <= hm <= "15:45" else {}  # 08:00부터: KB 가 안 되는 개장 전에도 오늘 날짜 화면으로 바꾼다
                    if not alt:  # 장 밖이거나 대체 자료도 못 받음 → 예전처럼 올리지 않는다
                        print(hm, f"시장 데이터 못 받음({misses}회) → 올리지 않음", flush=True)
                        time.sleep(20)
                        continue
                    snap.update(alt)
                    fb = True
                    print(hm, f"KB 못 받음({misses}회) → 네이버·다음 값으로 대신 올림", flush=True)
                else:
                    misses = 0
                    kb_watch(t, True)
                    remote, keep = remote_tree()
                if not seeded:
                    flows, seeded = seed_flows(remote, today), True
                    print("이어 받은 분 단위 기록:", len(flows))
                extra = {}
                if t.minute % 5 == 0 or last_map is None or not any(r.endswith("\tmap.json") for r in keep):
                    m = market_map()
                    if m:  # 맵은 따로 map.json (용량이 커서 1분마다 받는 snapshot.json과 나눈다)
                        last_map = m
                        extra["map.json"] = json.dumps({"date": today, "time": hm, "data": m}, ensure_ascii=False)
                kws = issue_keywords(today)
                if t.minute % 5 == 0 or kws != last_kws or not any(r.endswith("\tissues.json") for r in keep):
                    if kws != last_kws:
                        print(hm, "핵심 이슈 키워드:", kws or "없음", flush=True)
                    last_kws = kws
                    iss = market_issues(last_map, kws)  # 오늘의 핵심 이슈 (지정 키워드 + 주요뉴스 묶음, 관련 종목 등락)
                    if iss is not None:
                        extra["issues.json"] = json.dumps({"date": today, "time": hm, "data": iss}, ensure_ascii=False)
                drop_future_points(snap, t)
                keep_previous(snap, remote, today)
                drop_future_points(snap, t)  # 직전 스냅샷에서 이어 받은 값에도
                keep_night(snap, remote, today, hm)  # 야간선물 마감(08:45 직전 시세)
                keep_themes(snap, today, hm, extra)  # 강세 테마 보관·개장 전 직전 거래일 테마
                clear_stale_intraday(snap, t)  # 개장 전: 어제 차트를 오늘 것처럼 그리지 않게
                clear_stale_bond(snap, t)  # 어제 날짜 국고채 금리는 오늘 값이 들어올 때까지 비움
                if not fb:  # 대체 값일 때 선물 칸은 직전 KB 값이라 분 단위 기록에 넣지 않는다
                    record_flows(snap, flows, t)
                add_spot(snap, flows, daum_spot(t))
                add_opt(snap, flows, t)  # 외국인 콜·풋옵션 분 단위 기록(합산 추이용)
                add_nq(snap, t)  # 나스닥 선물 미니차트(야후 1분봉)
                if not archived and t.strftime("%H%M") > "1546" and has_today(snap, today):
                    archived = save_archive(snap, t)
                if not has_today(snap, today):
                    if extra and remote:  # 개장 전: 수급(snapshot.json)은 그대로 두고 핵심 이슈·맵만 올린다
                        push(json.dumps(remote, ensure_ascii=False), keep, extra)
                    print(hm, "오늘 장 데이터 없음 (개장 전·휴장) → 수급은 올리지 않음", "· 이슈/맵 갱신" if extra and remote else "")
                elif pc_active(remote, t):
                    print(hm, "회사 PC가 올리는 중 → 건너뜀")
                else:
                    push(json.dumps({"date": today, "time": hm, "source": "gh", "data": snap}, ensure_ascii=False), keep, extra)
                    print(hm, "업로드", len(snap), "개 항목")
            except Exception as e:  # 한 번 실패해도 다음 분에 다시
                print(hm, "실패:", type(e).__name__, e)
            time.sleep(max(5, 60 - now().second))
    finally:
        if proc:
            proc.terminate()

if __name__ == "__main__":
    main()
