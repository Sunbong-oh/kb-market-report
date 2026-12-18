"""회사 PC(한국 IP)에서 네이버 블로그에 오전 데일리 / 장마감 체크를 자동 작성·비공개 발행한다.

`sync_reports_to_pc.py` 끝에서 자동으로 불린다 (평일 08:30 · 16:45 KST, 회사 PC 실행기).
실패해도 리포트 내려받기는 그대로 끝난다 — 이 모듈은 따로 격리해 부른다.

  python naver_blog_auto.py                # 지금 시각으로 오전/오후를 스스로 고른다
  python naver_blog_auto.py --mode pm      # 강제로 장마감 체크
  python naver_blog_auto.py --login        # 회사 PC에서 딱 1번: 네이버 로그인 창을 띄운다
  python naver_blog_auto.py --check-editor # 발행하지 않고 에디터 화면이 잡히는지만 점검
  python naver_blog_auto.py --dry-run      # 캡처만 만들고 발행하지 않는다 (미리보기)
  python naver_blog_auto.py --force        # 오늘 이미 발행했어도 다시 올린다 (시험용)

환경변수
  NAVER_BLOG_ID        블로그 아이디 (기본 brian5302)
  NAVER_BLOG_PROFILE   로그인 세션 프로필 폴더 (기본 문서\\naver_blog_profile)
  NAVER_BLOG_STATE_DIR 상태·캡처 폴더 (기본 C:\\CLAUDE\\1\\blog_post, 없으면 문서\\naver_blog_state)
  NAVER_BLOG_HEADLESS  "0" 이면 창을 띄운다 (기본 1: 창 없이)
  NAVER_BLOG_CHANNEL   브라우저 채널 순서 (기본 msedge,chrome,chromium)
  NAVER_BLOG_AUTO      "0" 이면 sync_reports_to_pc.py 가 이 모듈을 부르지 않는다
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
BLOG_ID = os.environ.get("NAVER_BLOG_ID", "brian5302")
CATEGORY = "데일리"
DAILY_LABEL = {"am": "오전 데일리", "pm": "장마감 체크"}


# ---------------------------------------------------------------- 설정
def state_dir() -> Path:
    env = os.environ.get("NAVER_BLOG_STATE_DIR")
    if env:
        return Path(env)
    legacy = Path(r"C:\CLAUDE\1")          # report.py·dashboard.py 가 쓰는 폴더 (있을 때만)
    return legacy / "blog_post" if legacy.exists() else Path.home() / "Documents" / "naver_blog_state"


def profile_dir() -> Path:
    env = os.environ.get("NAVER_BLOG_PROFILE")
    return Path(env) if env else Path.home() / "Documents" / "naver_blog_profile"


def debug_dir() -> Path:
    return state_dir() / "debug"


def say(msg: str) -> None:
    """화면(워크플로 로그)과 로그 파일에 같이 남긴다."""
    print(msg, flush=True)
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "naver_blog.log", "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now(KST):%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def marker_path(date: datetime, mode: str) -> Path:
    return state_dir() / f".published_{date:%Y-%m-%d}_{mode}"


def already_published(date: datetime, mode: str) -> dict | None:
    p = marker_path(date, mode)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {"at": "", "url": ""}
    return None


def write_marker(date: datetime, mode: str, info: dict) -> None:
    p = marker_path(date, mode)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": f"{datetime.now(KST):%Y-%m-%d %H:%M:%S}", **info},
                            ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- 실행
def auto_mode(now: datetime) -> str | None:
    """실행 시각으로 오전/오후를 고른다. 예약(08:30·16:45)에서 몇 시간 늦게 돌아도 잡히게 넓게 둔다."""
    if 6 <= now.hour < 12:
        return "am"
    if 15 <= now.hour < 20:
        return "pm"
    return None


def run(mode: str | None = None, date: datetime | None = None, force: bool = False,
        dry_run: bool = False, headed: bool = False) -> int:
    import naver_blog_content as content
    import naver_blog_editor as editor
    from playwright.sync_api import sync_playwright

    import naver_blog_browser as bb

    date = date or datetime.now(KST)
    if mode is None:
        mode = auto_mode(date)
        if mode is None:
            say(f"── 네이버 블로그 자동 발행: 예약 시각(평일 08:30·16:45)이 아니어서 건너뜁니다 "
                f"({datetime.now(KST):%H:%M} · 직접 올리려면 --mode am|pm)")
            return 0
    label = DAILY_LABEL[mode]

    say(f"── 네이버 블로그 자동 발행: {date:%Y-%m-%d} {label} ({datetime.now(KST):%H:%M} 실행)")

    if not force:
        prev = already_published(date, mode)
        if prev:
            say(f"   이미 발행한 글입니다 ({prev.get('at')} · {prev.get('url')}) → 건너뜁니다")
            return 0

    # 로그인부터 확인한다 (발행할 수 없는 날 캡처부터 하는 헛수고를 하지 않게).
    # Playwright 인스턴스는 한 번만 띄워 캡처·발행에 함께 쓴다.
    ctx = None
    pw = sync_playwright().start()
    if not dry_run:
        try:
            ctx = bb.launch_profile(pw, profile_dir(), headless=not headed)
        except Exception:
            _close(None, pw)
            raise
        if not editor.session_ok(ctx):
            say("   네이버 로그인 세션이 없습니다 → 발행하지 않고 끝냅니다.")
            say(f"   회사 PC에서 딱 한 번만 해 주세요:  python \"{Path(__file__).resolve()}\" --login")
            say(f"   (전용 프로필: {profile_dir()} — 한 번 로그인하면 그 뒤로는 계속 유지됩니다)")
            _close(ctx, pw)
            return 0

    shots_root = state_dir() / "shots"
    content.cleanup(shots_root)
    out_dir = shots_root / f"{date:%Y-%m-%d}-{mode}"
    try:
        plan = content.build_plan(mode, date, out_dir, headless=not headed, pw=pw)
    except Exception:
        _close(ctx, pw)
        raise
    if not plan:
        say("   발행할 자료가 없습니다 (휴장일이거나 아직 자료가 안 올라옴) → 정상 종료")
        _close(ctx, pw)
        return 0
    say(f"   재료 {len(plan['images'])}개 · 블록 {len(plan['blocks'])}개 · 제목 {plan['title']}")

    if dry_run:
        for b in plan["blocks"]:
            kind, _, value = b.partition(":")
            say(f"     [{kind}] {value[:90]}")
        say("   --dry-run 이므로 발행하지 않았습니다")
        _close(ctx, pw)
        return 0

    try:
        result = editor.write_post(ctx, BLOG_ID, plan["blocks"], plan["title"], CATEGORY,
                                   private=True, debug_dir=debug_dir())
    except editor.LoginRequired:
        say("   글쓰기 화면이 로그인으로 넘어갔습니다 → 다시 --login 이 필요합니다")
        _close(ctx, pw)
        return 0
    finally:
        _close(ctx, pw)

    write_marker(date, mode, {"url": result.get("url", ""), "log_no": result.get("log_no"),
                              "category": result.get("category"), "private": result.get("private")})
    say(f"   발행 완료: {result.get('url')} (카테고리 {result.get('category')} · "
        f"비공개 {result.get('private')})")
    return 0


def _close(ctx, pw) -> None:
    """브라우저·playwright 정리 (실패해도 조용히)."""
    try:
        if ctx is not None:
            ctx.close()
    except Exception:
        pass
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        pass



def check_editor() -> int:
    """발행하지 않고 에디터 요소만 점검한다 (회사 PC에서 --login 뒤 한 번 돌려 보면 좋다)."""
    import naver_blog_editor as editor
    from playwright.sync_api import sync_playwright

    import naver_blog_browser as bb

    say("네이버 블로그 에디터 점검 (발행하지 않습니다)")
    with sync_playwright() as pw:
        ctx = bb.launch_profile(pw, profile_dir(), headless=False)
        try:
            if not editor.session_ok(ctx):
                say("  로그인 세션이 없습니다 → 먼저 --login 을 실행해 주세요")
                return 1
            res = editor.probe(ctx, BLOG_ID, CATEGORY, debug_dir())
        finally:
            try:
                ctx.close()
            except Exception:
                pass
    for key, ok in res.items():
        say(f"  {key:16} {'✅' if ok else '❌'}")
    bad = [k for k, v in res.items() if not v]
    if bad:
        say(f"  확인 실패: {', '.join(bad)} — 같은 폴더 debug\\ 의 화면·HTML 을 보면 어디가 달라졌는지 알 수 있습니다")
        return 1
    say("  모두 정상입니다 — 자동 발행이 그대로 돌아갑니다")
    return 0


def login_wait(minutes: int = 15) -> int:
    """로그인 창을 띄우고, 로그인이 끝나 세션이 저장될 때까지 기다린다 (회사 PC에서 1회)."""
    import naver_blog_editor as editor
    from playwright.sync_api import sync_playwright

    import naver_blog_browser as bb

    say(f"네이버 로그인 창을 엽니다 — 프로필 {profile_dir()}")
    say("  브라우저에서 네이버에 로그인해 주세요. 2단계 인증이 뜨면 '이 브라우저는 2단계 인증 없이 로그인'을 체크하세요.")
    say("  로그인이 끝나면 이 창은 자동으로 닫힙니다 (최대 %d분 대기)." % minutes)
    with sync_playwright() as pw:
        ctx = bb.launch_profile(pw, profile_dir(), headless=False)
        try:
            editor.open_login_window(ctx)
            deadline = time.monotonic() + minutes * 60
            while time.monotonic() < deadline:
                time.sleep(5)
                if editor.session_ok(ctx):
                    say("  로그인 확인 — 세션을 프로필에 저장했습니다. 이제 자동 발행이 됩니다.")
                    time.sleep(2)
                    return 0
            say("  시간 안에 로그인이 확인되지 않았습니다. 다시 실행해 주세요.")
            return 1
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="네이버 블로그 오전 데일리·장마감 체크 자동 발행")
    ap.add_argument("--mode", choices=("am", "pm"), help="am=오전 데일리, pm=장마감 체크 (기본: 실행 시각)")
    ap.add_argument("--date", help="YYYY-MM-DD (기본: 오늘)")
    ap.add_argument("--login", action="store_true", help="로그인 창을 열어 세션을 저장한다 (회사 PC에서 1회)")
    ap.add_argument("--check-editor", action="store_true", help="발행하지 않고 에디터 화면이 잡히는지만 점검한다")
    ap.add_argument("--force", action="store_true", help="오늘 이미 발행했어도 다시 올린다")
    ap.add_argument("--dry-run", action="store_true", help="캡처만 만들고 발행하지 않는다")
    ap.add_argument("--headed", action="store_true", help="브라우저 창을 띄워서 실행 (동작 확인용)")
    ap.add_argument("--verbose", action="store_true", help="오류 전체 출력")
    args = ap.parse_args(argv)

    if args.login:
        return login_wait()
    if args.check_editor:
        return check_editor()

    date = datetime.now(KST)
    if args.date:
        date = datetime.strptime(args.date, "%Y-%m-%d").replace(tzinfo=KST)
    try:
        return run(args.mode, date, args.force, args.dry_run, args.headed)
    except Exception as exc:
        say(f"   실패: {type(exc).__name__}: {exc}")
        if args.verbose:
            say(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
