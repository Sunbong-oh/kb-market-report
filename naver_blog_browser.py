"""네이버 블로그 자동 발행이 쓰는 브라우저 실행 도우미.

회사 PC(윈도)에는 Playwright 가 설치돼 있고, 브라우저는 Edge(msedge) 채널을 쓴다
(report.py·fut_chart.py·market_calendar.py 와 같은 방식). Edge 가 없으면 Chrome, 그것도 없으면
Playwright 가 받아 둔 chromium 순서로 내려간다.

두 가지 방식:
  - launch()          : 사이트 캡처용 (세션 없음, 매번 새 브라우저)
  - launch_profile()  : 네이버 로그인 세션을 담은 전용 프로필 (사용자의 평소 Chrome/Edge 프로필과 섞이지 않게
                        별도 user_data_dir 을 쓴다 — 같은 프로필을 두 프로세스가 동시에 열면 잠금 충돌이 난다)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 자동화 티를 줄이는 실행 인자. 로그인을 자동화하지는 않지만, 사람이 한 번 로그인해 둔 세션으로
# 글을 쓰는 화면에서 네이버가 '자동화 환경'으로 보고 막지 않게 최소한만 맞춘다.
LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-popup-blocking",
]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")

# navigator.webdriver 를 지운다 (에디터·발행 화면이 자동화를 이유로 막는 경우가 있다)
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
"""


def _channels() -> list[str | None]:
    """시도할 브라우저 채널 순서. None 은 Playwright 기본 chromium."""
    order = [c.strip() for c in (os.environ.get("NAVER_BLOG_CHANNEL") or "").split(",") if c.strip()]
    return (order + ["msedge", "chrome", None]) if order else ["msedge", "chrome", None]


def launch(pw, headless: bool = True):
    """세션 없는 브라우저 (사이트 캡처용)."""
    last = None
    for channel in _channels():
        try:
            kwargs = {"headless": headless, "args": LAUNCH_ARGS}
            if channel:
                kwargs["channel"] = channel
            browser = pw.chromium.launch(**kwargs)
            browser._naver_channel = channel or "chromium"  # 로그용
            return browser
        except Exception as exc:  # 이 채널이 없으면 다음 채널로
            last = exc
            print(f"  브라우저 실행 실패({channel or 'chromium'}): {type(exc).__name__}", file=sys.stderr)
    raise RuntimeError(f"브라우저를 하나도 실행하지 못했습니다: {str(last)[:300]}")


def launch_profile(pw, profile_dir: Path, headless: bool = True):
    """네이버 로그인 세션을 담은 전용 프로필로 브라우저를 연다 (launch_persistent_context)."""
    profile_dir = Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    last = None
    for channel in _channels():
        try:
            kwargs = {
                "user_data_dir": str(profile_dir),
                "headless": headless,
                "args": LAUNCH_ARGS,
                "viewport": {"width": 1360, "height": 950},
                "locale": "ko-KR",
                "timezone_id": "Asia/Seoul",
                "user_agent": UA,
                "color_scheme": "light",
                "accept_downloads": False,
            }
            if channel:
                kwargs["channel"] = channel
            ctx = pw.chromium.launch_persistent_context(**kwargs)
            ctx.add_init_script(STEALTH_JS)
            ctx.set_default_timeout(20_000)
            ctx._naver_channel = channel or "chromium"
            return ctx
        except Exception as exc:  # 프로필 잠금(이미 열려 있음)도 여기로 온다
            last = exc
            print(f"  프로필 실행 실패({channel or 'chromium'}): {type(exc).__name__}: {str(exc)[:200]}",
                  file=sys.stderr)
    raise RuntimeError(
        f"전용 프로필로 브라우저를 열지 못했습니다: {str(last)[:300]}\n"
        f"  프로필 폴더: {profile_dir}\n"
        f"  다른 창이 이 폴더를 쓰고 있으면 닫고 다시 실행하세요 (평소 쓰는 Chrome/Edge 와는 다른 폴더입니다)."
    )
