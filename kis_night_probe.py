"""한국투자증권(KIS) 오픈API 로 코스피200 야간선물 시세가 오는지 확인한다(수동 실행, 조회 전용).

키는 환경변수 KIS_APP_KEY·KIS_APP_SECRET 로만 받고, 키·토큰은 출력하지 않는다. 주문·계좌 기능은 쓰지 않는다.
시장구분 CM = 야간선물, F = 주간 지수선물(비교용). 키가 없으면 서버 접속만 확인한다.
"""
import asyncio
import datetime as dt
import io
import json
import os
import re
import socket
import sys
import time
import zipfile

import requests

BASE = "https://openapi.koreainvestment.com:9443"
WS = "ws://ops.koreainvestment.com:21000"
MASTER = "https://new.real.download.dws.co.kr/common/master/fo_cme_code.mst.zip"
KEY = os.environ.get("KIS_APP_KEY", "").strip()
SECRET = os.environ.get("KIS_APP_SECRET", "").strip()
RAW = os.environ.get("KIS_RAW", "")  # 앱키·앱시크릿을 한 값('KIS')에 같이 넣은 경우
KST = dt.timezone(dt.timedelta(hours=9))


def show(title, x):
    print(f"\n== {title}\n{x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, indent=1)}", flush=True)


def mask(v):
    if v and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{v}", flush=True)


def split_raw():
    """한 값에 섞여 있으면 길이로 나눈다(앱키 36자, 앱시크릿 180자). 조각은 먼저 가리고 길이만 출력한다."""
    global KEY, SECRET
    # 'KEY=…', 'SECRET=…' 처럼 이름표가 붙어 있으면 뗀다(base64 의 '=' 는 끝에만 온다)
    toks = [re.sub(r"^[A-Za-z]+=(?=.{16})", "", t) for t in re.findall(r"[A-Za-z0-9+/=]{16,}", RAW)]
    for t in toks + RAW.split():
        if len(t) >= 6:
            mask(t)
    print("KIS 등록:", bool(RAW), "· 전체 글자 수", len(RAW), "· 조각 길이", [len(t) for t in toks])
    KEY = KEY or next((t for t in toks if len(t) == 36), "")
    SECRET = SECRET or next((t for t in toks if len(t) > 100), "")


def reach():
    for host, port in (("openapi.koreainvestment.com", 9443), ("ops.koreainvestment.com", 21000)):
        t = time.time()
        try:
            socket.create_connection((host, port), 10).close()
            print(f"접속 {host}:{port} 됨 ({(time.time() - t) * 1000:.0f}ms)")
        except OSError as e:
            print(f"접속 {host}:{port} 안 됨 ({type(e).__name__})")


def front():
    """KIS 야간선물 종목 마스터의 첫 줄 = 최근월물."""
    z = zipfile.ZipFile(io.BytesIO(requests.get(MASTER, timeout=30).content))
    for ln in z.read(z.namelist()[0]).decode("cp949").splitlines():
        if ln[0] == "1":
            return ln[1:10].strip(), ln[22:63].strip()
    raise RuntimeError("마스터에 선물이 없음")


def post(path, body):
    """실패하면 오류 코드·설명만 돌려준다."""
    r = requests.post(BASE + path, json=body, timeout=20)
    try:
        j = r.json()
    except ValueError:
        j = {}
    return r.status_code, j


def get(token, path, tr, params):
    time.sleep(0.6)
    r = requests.get(BASE + path, params=params, timeout=20, headers={
        "authorization": f"Bearer {token}", "appkey": KEY, "appsecret": SECRET, "tr_id": tr, "custtype": "P"})
    try:
        return r.json()
    except ValueError:
        return {"http": r.status_code}


async def ws_test(code):
    import websockets
    st, j = post("/oauth2/Approval", {"grant_type": "client_credentials", "appkey": KEY, "secretkey": SECRET})
    ak = j.get("approval_key")
    mask(ak)
    if not ak:
        return f"접속키 발급 실패 HTTP {st} {j.get('error_code', '')} {j.get('error_description', '')}"
    out = []
    async with websockets.connect(WS, ping_interval=None, open_timeout=15) as w:
        await w.send(json.dumps({"header": {"approval_key": ak, "custtype": "P", "tr_type": "1", "content-type": "utf-8"},
                                 "body": {"input": {"tr_id": "H0MFCNT0", "tr_key": code}}}))
        end = time.time() + 20
        while time.time() < end and len(out) < 4:
            try:
                m = await asyncio.wait_for(w.recv(), end - time.time())
            except asyncio.TimeoutError:
                break
            if m[0] in "01":
                out.append(m[:300])
            else:
                j = json.loads(m)
                b = j.get("body") or {}
                if j["header"].get("tr_id") != "PINGPONG":
                    out.append(f"{b.get('msg_cd')} {b.get('msg1')}")
    return out


def main():
    now = dt.datetime.now(KST)
    print("시각(KST)", now.strftime("%Y-%m-%d %H:%M:%S"))
    split_raw()
    reach()
    code, name = front()
    print("최근월물", code, name)
    print("KIS_APP_KEY 등록:", bool(KEY), "· KIS_APP_SECRET 등록:", bool(SECRET))
    st, j = post("/oauth2/tokenP", {"grant_type": "client_credentials", "appkey": KEY or "none", "appsecret": SECRET or "none"})
    token = j.get("access_token")
    mask(token)
    if not token:
        show("토큰 발급 응답", f"HTTP {st} {j.get('error_code', '')} {j.get('error_description', '')}")
        return 0 if not KEY else 1
    print("토큰 발급 성공")
    q = "/uapi/domestic-futureoption/v1/quotations/"
    ok = False
    for m, label in (("CM", "야간"), ("F", "주간")):
        r = get(token, q + "inquire-price", "FHMIF10000000", {"FID_COND_MRKT_DIV_CODE": m, "FID_INPUT_ISCD": code})
        show(f"{label} 현재가 ({m})", {k: r.get(k) for k in ("rt_cd", "msg_cd", "msg1", "output1")})
        ok |= m == "CM" and r.get("rt_cd") == "0"
    r = get(token, q + "inquire-daily-fuopchartprice", "FHKIF03020100", {
        "FID_COND_MRKT_DIV_CODE": "CM", "FID_INPUT_ISCD": code, "FID_PERIOD_DIV_CODE": "D",
        "FID_INPUT_DATE_1": (now - dt.timedelta(days=14)).strftime("%Y%m%d"), "FID_INPUT_DATE_2": now.strftime("%Y%m%d")})
    show("야간 일봉", {"msg": r.get("msg1"), "rows": (r.get("output2") or [])[:6]})
    r = get(token, q + "inquire-time-fuopchartprice", "FHKIF03020200", {
        "FID_COND_MRKT_DIV_CODE": "CM", "FID_INPUT_ISCD": code, "FID_HOUR_CLS_CODE": "60", "FID_PW_DATA_INCU_YN": "Y",
        "FID_FAKE_TICK_INCU_YN": "N", "FID_INPUT_DATE_1": now.strftime("%Y%m%d"), "FID_INPUT_HOUR_1": now.strftime("%H%M%S")})
    rows = r.get("output2") or []
    show("야간 1분봉", {"msg": r.get("msg1"), "개수": len(rows), "최근": rows[:3], "끝": rows[-1:]})
    try:
        show("야간 실시간 체결(H0MFCNT0) 구독", asyncio.run(ws_test(code)))
    except Exception as e:  # noqa: BLE001 - 시험이라 종류만 남긴다
        show("야간 실시간 체결 구독 실패", type(e).__name__)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
