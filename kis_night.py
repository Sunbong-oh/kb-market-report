"""코스피200 야간선물 시세(한국투자증권 오픈API) → night-live 브랜치 night.json (kis-night.yml).

야간장(18:00~다음 날 06:00 KST) 동안 1분마다 현재가·분 시세·일별 마감을 올린다. 그 밖의 시각에 실행하면 마지막 세션을 한 번 올리고 끝낸다.
market-dashboard 의 dashboard.py(오전 데일리 카드)·us_live.py(홈 실시간)가 읽는다. 조회 전용: 주문·계좌 기능은 쓰지 않는다.
키는 Secret 'KIS'(값 하나에 'KEY=…' 'SECRET=…' 두 줄)로만 받고 출력하지 않는다(저장소가 공개라 로그도 공개).
한 실행은 최대 5시간 30분 → out/relay 를 남기면 워크플로가 다음 실행을 띄운다. 접속이 안 되는 서버가 걸려도(가끔 있음) 같은 방식으로 다시 띄운다.
"""
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://openapi.koreainvestment.com:9443"
QUOTE = "/uapi/domestic-futureoption/v1/quotations/"
MASTER = "https://new.real.download.dws.co.kr/common/master/fo_cme_code.mst.zip"
BRANCH = "night-live"
KST = dt.timezone(dt.timedelta(hours=9))
MAX_RUN = dt.timedelta(hours=5, minutes=30)
OUT = Path(__file__).resolve().parent / "out"


def split_key(raw: str) -> tuple[str, str]:
    """앱키 36자, 앱시크릿 180자. 'KEY=' 같은 이름표는 뗀다(base64 의 '=' 는 끝에만 온다)."""
    toks = [re.sub(r"^[A-Za-z_]+=(?=.{16})", "", t) for t in re.findall(r"[A-Za-z0-9+/=_]{16,}", raw)]
    for t in toks:
        mask(t)
    return next((t for t in toks if len(t) == 36), ""), next((t for t in toks if len(t) > 100), "")


def mask(v: str) -> None:
    if v and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{v}", flush=True)


def http(url: str, headers: dict | None = None, body: dict | None = None) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"content-type": "application/json; charset=utf-8", **(headers or {})})
    return urllib.request.urlopen(req, timeout=15).read()


class Kis:
    def __init__(self, key: str, secret: str):
        self.h = {"appkey": key, "appsecret": secret, "custtype": "P"}
        body = {"grant_type": "client_credentials", "appkey": key, "appsecret": secret}
        for i in range(4):
            try:
                j = json.loads(http(BASE + "/oauth2/tokenP", body=body))
                break
            except urllib.error.HTTPError as e:
                err = re.search(rb'"error_code"\s*:\s*"(\w+)"', e.read() or b"")
                err = err.group(1).decode() if err else ""
                print("토큰 발급 거절 HTTP", e.code, err, flush=True)
                if err != "EGW00133" or i == 3:  # EGW00133 = 1분에 한 번만 발급(이어 띄운 실행이 바로 뜬 경우) → 기다렸다 다시
                    raise
                time.sleep(62)
        mask(j["access_token"])
        self.h["authorization"] = "Bearer " + j["access_token"]

    def get(self, path: str, tr: str, **params) -> dict:
        time.sleep(0.3)  # 초당 호출 제한 여유
        q = urllib.parse.urlencode({"FID_COND_MRKT_DIV_CODE": "CM", **params})  # CM = 야간선물
        j = json.loads(http(f"{BASE}{QUOTE}{path}?{q}", {**self.h, "tr_id": tr}))
        if j.get("rt_cd") != "0":
            raise RuntimeError(f"{tr} {j.get('msg_cd')} {j.get('msg1')}")
        return j


def front() -> str:
    """야간선물 종목 마스터의 첫 선물 = 최근월물."""
    z = zipfile.ZipFile(io.BytesIO(http(MASTER)))
    for ln in z.read(z.namelist()[0]).decode("cp949").splitlines():
        if ln[:1] == "1":
            return ln[1:10].strip()
    raise RuntimeError("종목 마스터에 선물이 없음")


def session_of(now: dt.datetime) -> dt.date:
    """now 가 속한(또는 직전) 야간장이 시작한 날짜."""
    return (now - dt.timedelta(hours=18)).date()


def night_hms(now: dt.datetime, sd: dt.date) -> str:
    """세션 시작일 기준 시각(다음 날 02:30 → 263000, 장이 끝났으면 300000)."""
    s = int((now.replace(tzinfo=None) - dt.datetime.combine(sd, dt.time())).total_seconds())
    return "300000" if s >= 30 * 3600 else f"{s // 3600:02d}{s % 3600 // 60:02d}00"


def minutes(k: Kis, code: str, sd: dt.date, hms: str) -> list[dict]:
    r = k.get("inquire-time-fuopchartprice", "FHKIF03020200", FID_INPUT_ISCD=code, FID_HOUR_CLS_CODE="60", FID_PW_DATA_INCU_YN="Y",
              FID_FAKE_TICK_INCU_YN="N", FID_INPUT_DATE_1=f"{sd:%Y%m%d}", FID_INPUT_HOUR_1=hms)
    return [x for x in r.get("output2") or [] if x.get("stck_bsop_date") and float(x.get("futs_prpr") or 0)]


def add_minutes(book: dict, rows: list[dict]) -> int:
    n = 0
    for x in rows:
        d = book.setdefault(x["stck_bsop_date"], {})
        n += x["stck_cntg_hour"] not in d
        d[x["stck_cntg_hour"]] = float(x["futs_prpr"])
    return n


def snapshot(k: Kis, code: str, now: dt.datetime, book: dict) -> dict:
    """book = {세션 시작일: {HHMMSS(24시 넘게 셈): 가격}} 을 이어 쓰며 올릴 값을 만든다."""
    day = k.get("inquire-daily-fuopchartprice", "FHKIF03020100", FID_INPUT_ISCD=code, FID_PERIOD_DIV_CODE="D",
                FID_INPUT_DATE_1=f"{now - dt.timedelta(days=140):%Y%m%d}", FID_INPUT_DATE_2=f"{now:%Y%m%d}")
    rows = {x["stck_bsop_date"]: float(x["futs_prpr"]) for x in day.get("output2") or [] if x.get("stck_bsop_date") and float(x.get("futs_prpr") or 0)}
    sd = session_of(now)
    add_minutes(book, minutes(k, code, sd, night_hms(now, sd)))
    s = max([*rows, *book])
    sd = dt.datetime.strptime(s, "%Y%m%d").date()
    if min(book.get(s) or ["99"]) > "181000":  # 처음(또는 이어받은 실행): 세션 처음까지 거슬러 채운다(한 번에 102개씩)
        hms = min(book.get(s) or [night_hms(now, sd)])
        for _ in range(10):
            got = [x for x in minutes(k, code, sd, hms) if x["stck_bsop_date"] == s]
            if not got or not add_minutes(book, got):
                break
            hms = min(x["stck_cntg_hour"] for x in got)
            if hms <= "180100":
                break
    q = k.get("inquire-price", "FHMIF10000000", FID_INPUT_ISCD=code)["output1"]
    p, chg = float(q["futs_prpr"]), float(q["futs_prdy_vrss"])
    pts = sorted((book.get(s) or {}).items())
    if not pts:
        raise RuntimeError(f"분 시세 없음 {s}")
    t = pts[-1][0]
    last = dt.datetime.combine(sd, dt.time(), KST) + dt.timedelta(hours=int(t[:2]), minutes=int(t[2:4]))
    rows[s] = p
    return {"time": f"{now:%Y-%m-%d %H:%M}", "src": "한국투자증권 오픈API", "code": code, "date": f"{sd}", "last": f"{last:%Y-%m-%d %H:%M}",
            "p": p, "chg": chg, "pc": round(p - chg, 2), "o": float(q["futs_oprc"]), "h": float(q["futs_hgpr"]), "l": float(q["futs_lwpr"]),
            "vol": int(q["acml_vol"]),
            "pts": [[f"{int(a[:2]) % 24:02d}:{a[2:4]}", v] for a, v in pts],
            "rows": [[f"{d[:4]}-{d[4:6]}-{d[6:]}", c] for d, c in sorted(rows.items())]}


def push(data: dict) -> bool:
    """커밋 하나로 덮어쓴다(데이터 전용 브랜치)."""
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print(body[:600])
        return False
    with tempfile.TemporaryDirectory() as d:
        Path(d, "night.json").write_text(body, encoding="utf-8")
        git = lambda *a: subprocess.run(["git", *a], cwd=d, capture_output=True, timeout=60)
        git("init", "-q", "-b", BRANCH)
        git("add", "-A")
        git("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-q", "-m", f"야간선물 {data['time']}")
        r = git("push", "-q", "-f", f"https://x-access-token:{token}@github.com/{repo}", BRANCH)
        if r.returncode:
            print("올리기 실패", r.returncode, flush=True)
        return r.returncode == 0


def relay() -> int:
    OUT.mkdir(exist_ok=True)
    (OUT / "relay").write_text("1")
    print("다음 실행으로 넘김", flush=True)
    return 0


def in_night(now: dt.datetime) -> bool:
    """야간장이 열릴 수 있는 시각(월~금 18:00 ~ 다음 날 06:04)."""
    hm = f"{now:%H%M}"
    return (hm >= "1800" and now.weekday() <= 4) or (hm < "0604" and 1 <= now.weekday() <= 5)


def main() -> int:
    start = now = dt.datetime.now(KST)
    key, secret = split_key(os.environ.get("KIS", ""))
    if not key or not secret:
        print("Secret KIS 에서 앱키·앱시크릿을 찾지 못함")
        return 1
    if now.weekday() <= 4 and "1500" <= f"{now:%H%M}" < "1800" and not os.environ.get("ONCE"):  # 예약이 일찍 뜬 날: 개장까지 기다린다
        wait = (now.replace(hour=18, minute=0, second=20, microsecond=0) - now).total_seconds()
        print(f"18:00 까지 {wait / 60:.0f}분 대기", flush=True)
        time.sleep(wait)
    try:
        k, code = Kis(key, secret), front()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        code_ = getattr(e, "code", "")
        print("접속 실패:", type(e).__name__, code_, flush=True)
        return 1 if code_ else relay()  # HTTP 오류(키 문제)는 다시 해도 같다
    book, fails = {}, 0
    while True:
        now = dt.datetime.now(KST)
        live = in_night(now)
        try:
            d = snapshot(k, code, now, book)
            push(d)
            fails = 0
            print(f"{now:%H:%M}", d["date"], d["p"], d["chg"], "마지막 체결", d["last"], len(d["pts"]), "분", len(d["rows"]), "일", flush=True)
            if live and f"{now:%H%M}" >= "1830" and d["date"] != f"{session_of(now)}":
                print("오늘은 야간장이 열리지 않음 → 끝")
                return 0
        except Exception as e:  # noqa: BLE001 - 한 번 실패로 멈추지 않는다
            fails += 1
            print(f"{now:%H:%M}", "실패:", type(e).__name__, str(e)[:120] if isinstance(e, RuntimeError) else getattr(e, "code", ""), flush=True)
            if fails >= 5:
                return relay()
        if not live or os.environ.get("ONCE"):
            return 0 if not fails else 1
        if now - start >= MAX_RUN:
            return relay()
        time.sleep(max(5, 60 - (dt.datetime.now(KST) - now).total_seconds()))


if __name__ == "__main__":
    sys.exit(main())
