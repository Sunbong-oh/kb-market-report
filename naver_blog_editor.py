"""네이버 블로그 스마트에디터 ONE 에 글을 쓰고 비공개로 발행한다 (Playwright).

중요한 전제
  - 로그인은 자동화하지 않는다. 회사 PC에서 `python naver_blog_auto.py --login` 을 한 번 실행해
    전용 프로필(예: 문서\\naver_blog_profile)에 선봉님 세션을 담아 두면, 그 뒤로는 그 프로필을 재사용한다.
    (네이버는 클라우드·해외 IP 로그인을 막는다. 회사 PC의 한국 IP + 사람이 한 번 만든 세션으로만 된다.)
  - 에디터는 blog.naver.com 안 iframe(#mainFrame)에 실린다. 페이지와 프레임 어느 쪽이든 잡히게 scope 로 다룬다.
  - 셀렉터는 네이버가 에디터를 바꾸면 깨진다. 그래서 모든 요소를 '후보 목록'의 첫 보이는 요소로 찾고,
    실패하면 화면 캡처 + DOM 을 debug 폴더에 남긴다 (--debug).

글 순서(블록)
  text:...   문단 하나
  blank      빈 문단
  link:라벨|URL   문단 하나 + 링크
  image:경로  사진 한 장 (한 번에 한 장씩 올린다)
  gif:경로    GIF (사진과 같게 업로드)
"""

from __future__ import annotations

import re
import sys
import time
from datetime import datetime
from pathlib import Path

KST_OFFSET = 9 * 3600

# ---------------------------------------------------------------- 셀렉터 (후보 목록, 위에서부터)
S = {
    "EDITOR_FRAME": ["#mainFrame", "iframe[title*='에디터']", "iframe#se2_iframe"],
    "TITLE": ["[data-a11y-title='제목']", ".se-documentTitle .se-text-paragraph",
              ".se-title-text .se-text-paragraph", ".se-title-text"],
    "TEXT": ["[data-a11y-title='본문']", ".se-component.se-text .se-text-paragraph",
             ".se-component-content .se-text-paragraph"],
    "IMAGE_BUTTON": ["button[data-name='image'].se-image-toolbar-button", "button.se-image-toolbar-button",
                     "button[data-name='image']"],
    "LINK_BUTTON": ["button[data-name='text-link']", "button.se-link-toolbar-button"],
    "LINK_INPUT": ["input.se-custom-layer-link-input", "input[placeholder*='URL']",
                   "input[placeholder*='링크']"],
    "LINK_APPLY": ["button.se-custom-layer-link-apply-button", "button[data-name='link-apply']",
                   ".se-custom-layer-link-apply-button"],
    "PUBLISH_OPEN": ["button[data-click-area='tpb.publish']", "button[class*='publish_btn']"],
    "PUBLISH_LAYER": ["div[class*='layer_publish']", "[class*='layer_publish']"],
    "PUBLISH_CONFIRM": ["button[data-testid='seOnePublishBtn']", "button[data-click-area='tpb*i.publish']",
                        "button[class*='confirm_btn']"],
    "CATEGORY_OPEN": ["button[data-click-area='tpb*i.category']", "button[aria-label='카테고리 목록 버튼']",
                      "button[class*='selectbox_button']"],
    "CATEGORY_SCOPE": "div[class*='option_category']",
    "HELP_CLOSE": ["button.se-help-panel-close-button", "[class*='se-help-panel'] button[class*='close']"],
    "RECOVER_CANCEL": [".se-popup-button-cancel", ".se-popup button[class*='cancel']"],
    "PUBLISH_DONE": [".se-popup-alert", "[class*='layer_publish'] [class*='confirm']"],
}


class LoginRequired(RuntimeError):
    """전용 프로필에 네이버 세션이 없다 — 선봉님이 회사 PC에서 --login 을 한 번 해야 한다."""


def first_visible(scope, selectors: list[str], timeout_ms: int = 5_000):
    """후보를 순서대로 훑어 '보이는' 첫 요소. 숨은 요소가 앞에 오는 경우가 많아 .first 로는 부족하다."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        for sel in selectors:
            try:
                loc = scope.locator(sel)
                n = loc.count()
            except Exception:
                continue
            for i in range(min(n, 25)):
                cand = loc.nth(i)
                try:
                    if cand.is_visible():
                        return cand
                except Exception:
                    continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def find(page, scope, selectors: list[str], timeout_ms: int = 5_000):
    """에디터 프레임(scope) 안에서 먼저 찾고, 없으면 페이지 전체에서도 찾는다.

    발행 설정 레이어처럼 네이버가 프레임 밖(최상위 문서)에 그리는 화면도 있어서 두 곳을 다 본다.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        loc = first_visible(scope, selectors, 0)
        if loc is not None:
            return loc
        if scope is not page:
            loc = first_visible(page, selectors, 0)
            if loc is not None:
                return loc
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


# ---------------------------------------------------------------- 세션
def session_ok(ctx, timeout_ms: int = 60_000) -> bool:
    """blog.naver.com/MyBlog.naver 로 들어가 로그인 화면으로 튕기는지 본다 (DOM 마크보다 튼튼하다)."""
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        page.goto("https://blog.naver.com/MyBlog.naver", wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(1200)
    except Exception as exc:
        print(f"  세션 확인 실패: {type(exc).__name__}", file=sys.stderr)
        return False
    url = page.url or ""
    if "nid.naver.com" in url or "/login" in url.lower():
        return False
    return True


def open_login_window(ctx) -> None:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://nid.naver.com/nidlogin.login", wait_until="domcontentloaded", timeout=60_000)


# ---------------------------------------------------------------- 에디터 열기
def open_editor(ctx, blog_id: str, debug_dir: Path | None = None):
    """글쓰기 화면을 열고 (page, scope) 를 돌려준다. scope 는 iframe 이면 frame, 아니면 page."""
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(f"https://blog.naver.com/{blog_id}?Redirect=Write", wait_until="domcontentloaded", timeout=90_000)
    if "nid.naver.com" in (page.url or ""):
        raise LoginRequired("글쓰기 화면이 로그인 페이지로 넘어갔습니다")
    scope = first_scope(page, S["EDITOR_FRAME"], 40_000)
    if scope is None:
        scope = page  # 최신 에디터는 iframe 없이 최상위에 실리기도 한다
    # 로그인 직후 자동으로 열리는 도움말 패널이 툴바 클릭을 막는다
    for _ in range(2):
        btn = first_visible(scope, S["HELP_CLOSE"], 1500)
        if btn:
            try:
                btn.click()
                page.wait_for_timeout(300)
            except Exception:
                break
        else:
            break
    if first_visible(scope, S["TITLE"], 30_000) is None:
        _dump(page, scope, debug_dir, "editor-not-ready")
        raise RuntimeError("에디터 제목 칸을 찾지 못했습니다 (네이버 에디터 구조가 바뀌었을 수 있습니다)")
    cancel = first_visible(scope, S["RECOVER_CANCEL"], 800)
    if cancel:  # '작성 중인 글 복구' 팝업은 새 글로 시작한다
        try:
            cancel.click()
        except Exception:
            pass
    return page, scope


def first_scope(page, selectors: list[str], timeout_ms: int):
    """에디터 iframe(#mainFrame)의 Frame 을 돌려준다. iframe 이 없으면 page(최상위 문서)."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        for sel in selectors:
            try:
                handle = page.query_selector(sel)
            except Exception:
                handle = None
            if handle is not None:
                try:
                    frame = handle.content_frame()
                except Exception:
                    frame = None
                if frame is not None:
                    return frame
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.3)


# ---------------------------------------------------------------- 입력
def _insert(page, text: str) -> bool:
    """한글은 자판 이벤트보다 insertText 가 안전하다 (IME 로 들어온 것과 같게 처리된다)."""
    try:
        page.keyboard.insert_text(text)
        return True
    except Exception:
        try:
            page.keyboard.type(text, delay=12)
            return True
        except Exception:
            return False


def _body_text(scope) -> str:
    """에디터 문서 전체의 글자 (제목 포함). 어느 컨테이너가 잡히든 한 번에 읽는다."""
    try:
        return scope.evaluate("""() => {
          const root = ['.se-main-container', '.se-editor', '.se-component-content']
            .map(s => document.querySelector(s)).find(Boolean) || document.body;
          return (root.innerText || '').replace(/\\s+/g, ' ');
        }""")
    except Exception:
        return ""


def set_title(page, scope, title: str) -> None:
    el = first_visible(scope, S["TITLE"], 15_000)
    if el is None:
        raise RuntimeError("제목 칸을 찾지 못했습니다")
    el.click()
    page.wait_for_timeout(200)
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    _insert(page, title)
    page.wait_for_timeout(300)
    got = ""
    try:
        got = scope.evaluate("""() => {
          const e = document.querySelector('[data-a11y-title="제목"]') ||
                    document.querySelector('.se-documentTitle');
          return e ? (e.innerText || '').trim() : '';
        }""")
    except Exception:
        pass
    if title[:6] not in got:
        print(f"  제목 확인 실패(넣은 값: {title[:10]}…) — 화면 값: {got[:30]!r}", file=sys.stderr)


def _type_paragraph(page, scope, text: str) -> None:
    before = _body_text(scope)
    _insert(page, text)
    page.wait_for_timeout(250)
    after = _body_text(scope)
    if text[:8] and text[:8] not in after:
        # 한 번 더 시도 (포커스가 다른 곳에 있었던 경우)
        body = first_visible(scope, S["TEXT"], 3_000)
        if body:
            body.click()
            page.keyboard.press("Control+End")
            _insert(page, text)
            page.wait_for_timeout(250)
            after = _body_text(scope)
    if text[:8] and text[:8] not in after and text[:8] not in before:
        print(f"  문단 입력 확인 실패: {text[:24]!r}", file=sys.stderr)


def _select_paragraph(page, scope, label: str) -> bool:
    """방금 넣은 문단을 클릭해 Home→Shift+End 로 고른다 (한 줄 기준)."""
    try:
        loc = scope.locator(f".se-text-paragraph:has-text({_css_str(label)})")
        n = loc.count()
    except Exception:
        return False
    for i in range(min(n, 10)):
        cand = loc.nth(n - 1 - i)   # 최근에 넣은 문단부터 (앞 문단에 비슷한 말이 있어도 헷갈리지 않게)
        try:
            if not cand.is_visible():
                continue
            cand.click()
            page.wait_for_timeout(150)
            page.keyboard.press("Home")
            page.keyboard.press("Shift+End")
            return True
        except Exception:
            continue
    return False


def _css_str(text: str) -> str:
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


def add_link(page, scope, label: str, url: str) -> bool:
    if not _select_paragraph(page, scope, label):
        print(f"  링크 문단을 찾지 못했습니다: {label[:20]!r}", file=sys.stderr)
        return False
    btn = find(page, scope, S["LINK_BUTTON"], 8_000)
    if btn is None:
        print("  링크 버튼을 찾지 못했습니다", file=sys.stderr)
        return False
    btn.click()
    field = find(page, scope, S["LINK_INPUT"], 8_000)
    if field is None:
        print("  링크 주소 입력칸을 찾지 못했습니다", file=sys.stderr)
        return False
    field.click()
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    _insert(page, url)
    page.wait_for_timeout(250)
    ok = find(page, scope, S["LINK_APPLY"], 5_000)
    if ok:
        ok.click()
    else:
        page.keyboard.press("Enter")
    page.wait_for_timeout(400)
    # 링크 적용 뒤에는 선택이 남아 있으면 다음 Enter 가 그 문단을 지운다 → 오른쪽 화살표로 접는다
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(150)
    return True


def _component_count(scope) -> int:
    try:
        return scope.locator(".se-component").count()
    except Exception:
        return 0


def add_images(page, scope, path: Path, debug_dir: Path | None = None) -> bool:
    """사진 한 장을 커서 위치에 넣는다. 올라온 수(컴포넌트 수)로 확인한다."""
    before = _component_count(scope)
    btn = find(page, scope, S["IMAGE_BUTTON"], 10_000)
    if btn is None:
        print("  사진 버튼을 찾지 못했습니다", file=sys.stderr)
        return False
    try:
        with page.expect_file_chooser(timeout=15_000) as fc:
            btn.click()
        fc.value.set_files(str(path))
    except Exception as exc:
        print(f"  사진 선택창을 열지 못했습니다: {type(exc).__name__}", file=sys.stderr)
        _dump(page, scope, debug_dir, "image-chooser")
        return False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if _component_count(scope) > before:
            break
        time.sleep(0.4)
    # '전송중...' 이 사라질 때까지
    for _ in range(60):
        busy = False
        try:
            busy = scope.locator("text=전송중").count() > 0
        except Exception:
            pass
        if not busy:
            break
        time.sleep(0.5)
    page.wait_for_timeout(400)
    if _component_count(scope) <= before:
        print(f"  사진이 올라오지 않았습니다: {path.name}", file=sys.stderr)
        _dump(page, scope, debug_dir, "image-upload")
        return False
    return True


def _caret_to_end(page, scope) -> None:
    """마지막 문단으로 커서를 옮긴다 (사진 아래에 글을 이어 쓰기 위해)."""
    try:
        loc = scope.locator(".se-component.se-text .se-text-paragraph, [data-a11y-title='본문'] .se-text-paragraph")
        if loc.count() == 0:
            return
        loc.last.click()
        page.wait_for_timeout(150)
        page.keyboard.press("Control+End")
        page.wait_for_timeout(100)
    except Exception:
        pass


# ---------------------------------------------------------------- 발행
def _find_category(page, scope, name: str):
    """발행 레이어의 카테고리 목록에서 이름이 같은 항목(정확 일치를 먼저)."""
    scope_sel = S["CATEGORY_SCOPE"]
    for root in (scope, page):
        exact: list = []
        try:
            items = root.locator(f"{scope_sel} li[class*='item__']")
            n = items.count()
        except Exception:
            n = 0
        for i in range(min(n, 60)):
            it = items.nth(i)
            try:
                txt = (it.inner_text() or "").replace("하위 카테고리", "").strip()
            except Exception:
                continue
            if txt.split("\n")[0].strip() == name:
                exact.insert(0, it)
            elif name in txt:
                exact.append(it)
        if exact:
            return exact[0]
    return None


def _private_selected(page, scope) -> bool:
    """발행 패널에서 '비공개'가 실제로 선택됐는지 (라디오 checked 또는 선택 표시)."""
    js = """() => {
      const r = document.querySelector('#open_private') ||
                [...document.querySelectorAll('input[type=radio]')].find(
                  i => /private/i.test(i.value || '') || /private/i.test(i.id || ''));
      if (r) return !!r.checked;
      // 라디오가 아닌 버튼형이면 '비공개' 라벨 요소가 선택 표시를 갖는지 본다
      const el = [...document.querySelectorAll('label, button, li, a')]
        .filter(e => (e.innerText || '').trim() === '비공개')
        .find(e => e.getClientRects().length);
      if (!el) return false;
      return /selected|checked|active|on/i.test(el.className || '') ||
             el.getAttribute('aria-checked') === 'true' ||
             el.getAttribute('aria-selected') === 'true';
    }"""
    for root in (scope, page):
        try:
            if root.evaluate(js):
                return True
        except Exception:
            continue
    return False


def publish(page, scope, category: str, private: bool = True, debug_dir: Path | None = None) -> dict:
    open_btn = find(page, scope, S["PUBLISH_OPEN"], 15_000)
    if open_btn is None:
        _dump(page, scope, debug_dir, "publish-open")
        raise RuntimeError("발행 버튼을 찾지 못했습니다")
    open_btn.click()
    if find(page, scope, S["PUBLISH_LAYER"], 15_000) is None:
        _dump(page, scope, debug_dir, "publish-layer")
        raise RuntimeError("발행 설정 화면이 열리지 않았습니다")
    page.wait_for_timeout(800)

    result = {"category": None, "private": None}
    cat_btn = find(page, scope, S["CATEGORY_OPEN"], 8_000)
    if cat_btn:
        cat_btn.click()
        page.wait_for_timeout(500)
        item = _find_category(page, scope, category)
        if item:
            try:
                item.click()
                result["category"] = category
                page.wait_for_timeout(400)
            except Exception:
                pass
        if not result["category"]:
            print(f"  카테고리 '{category}' 를 고르지 못했습니다", file=sys.stderr)
            _dump(page, scope, debug_dir, "category")
    else:
        print("  카테고리 목록 버튼을 찾지 못했습니다", file=sys.stderr)

    if private:
        clicked = False
        for sel in ("#open_private", "input[value='private']"):
            for root in (scope, page):
                try:
                    if root.locator(sel).count() == 0:
                        continue
                    # 커스텀 라디오라 JS click 이 확실하다
                    root.evaluate(f"document.querySelector({_css_str(sel)}).click()")
                    clicked = True
                    break
                except Exception:
                    continue
            if clicked:
                break
        if not clicked:
            lab = find(page, scope, ["label:has-text('비공개')", "button:has-text('비공개')"], 3_000)
            if lab:
                try:
                    lab.click()
                    clicked = True
                except Exception:
                    pass
        page.wait_for_timeout(400)
        # 실제로 비공개가 선택됐는지 확인한다. 확인이 안 되면 발행하지 않는다 —
        # 발행 패널의 기본값이 '전체공개'라서, 잘못 누르면 글이 공개로 올라간다.
        result["private"] = _private_selected(page, scope)
        if not result["private"]:
            say = "  비공개 설정을 확인하지 못했습니다 → 발행하지 않습니다 (기본값이 전체공개입니다)"
            print(say, file=sys.stderr)
            _dump(page, scope, debug_dir, "private-unconfirmed")
            raise RuntimeError("비공개 설정 확인 실패 — 공개로 올라가지 않게 발행을 멈췄습니다")

    confirm = find(page, scope, S["PUBLISH_CONFIRM"], 10_000)
    if confirm is None:
        _dump(page, scope, debug_dir, "publish-confirm")
        raise RuntimeError("최종 발행 버튼을 찾지 못했습니다")
    confirm.click()
    page.wait_for_timeout(3000)
    # 발행 완료: 주소가 글 보기로 바뀌거나 완료 안내가 뜬다
    deadline = time.monotonic() + 45
    log_no = None
    while time.monotonic() < deadline:
        m = re.search(r"logNo=(\d+)", page.url or "")
        if m:
            log_no = m.group(1)
            break
        try:
            href = scope.evaluate("""() => {
              const a = [...document.querySelectorAll('a[href*="logNo="]')].slice(-1)[0];
              return a ? a.getAttribute('href') : '';
            }""")
            m = re.search(r"logNo=(\d+)", href or "")
            if m:
                log_no = m.group(1)
                break
            body = scope.evaluate("() => document.body.innerText || ''")
            if "발행되었습니다" in body or "발행 완료" in body:
                break
        except Exception:
            pass
        time.sleep(1)
    result["log_no"] = log_no
    result["url"] = f"https://blog.naver.com/{'brian5302'}/{log_no}" if log_no else (page.url or "")
    return result


def probe(ctx, blog_id: str, category: str, debug_dir: Path | None = None) -> dict:
    """발행하지 않고 에디터 요소가 다 잡히는지만 확인한다 (회사 PC 첫 점검용).

    발행 패널을 열어 카테고리·비공개 라디오까지 눌러 보고 **최종 발행은 누르지 않는다**.
    """
    page, scope = open_editor(ctx, blog_id, debug_dir)
    res: dict = {}
    res["제목 칸"] = first_visible(scope, S["TITLE"], 8_000) is not None
    res["본문 칸"] = first_visible(scope, S["TEXT"], 8_000) is not None
    res["사진 버튼"] = find(page, scope, S["IMAGE_BUTTON"], 8_000) is not None
    res["링크 버튼"] = find(page, scope, S["LINK_BUTTON"], 5_000) is not None
    open_btn = find(page, scope, S["PUBLISH_OPEN"], 10_000)
    res["발행 버튼"] = open_btn is not None
    res["발행 패널"] = False
    res["카테고리 목록"] = False
    res[f"카테고리 '{category}'"] = False
    res["비공개 라디오"] = False
    res["비공개 선택 확인"] = False
    res["최종 발행 버튼"] = False
    if open_btn is not None:
        open_btn.click()
        res["발행 패널"] = find(page, scope, S["PUBLISH_LAYER"], 10_000) is not None
        page.wait_for_timeout(700)
        cat_btn = find(page, scope, S["CATEGORY_OPEN"], 6_000)
        res["카테고리 목록"] = cat_btn is not None
        if cat_btn is not None:
            cat_btn.click()
            page.wait_for_timeout(500)
            item = _find_category(page, scope, category)
            res[f"카테고리 '{category}'"] = item is not None
            if item is not None:
                try:
                    item.click()
                except Exception:
                    pass
                page.wait_for_timeout(300)
        for root in (scope, page):
            try:
                if root.locator("#open_private").count():
                    res["비공개 라디오"] = True
                    root.evaluate("document.querySelector('#open_private').click()")
                    break
            except Exception:
                continue
        page.wait_for_timeout(400)
        res["비공개 선택 확인"] = _private_selected(page, scope)
        res["최종 발행 버튼"] = find(page, scope, S["PUBLISH_CONFIRM"], 6_000) is not None
        print("  ※ 최종 발행은 누르지 않았습니다 (확인만)")
    return res


# ---------------------------------------------------------------- 글쓰기 전체
def write_post(ctx, blog_id: str, blocks: list[str], title: str, category: str,
               private: bool = True, debug_dir: Path | None = None) -> dict:
    page, scope = open_editor(ctx, blog_id, debug_dir)
    set_title(page, scope, title)

    body = first_visible(scope, S["TEXT"], 20_000)
    if body is None:
        _dump(page, scope, debug_dir, "body-missing")
        raise RuntimeError("본문 입력 칸을 찾지 못했습니다")
    body.click()
    page.wait_for_timeout(300)

    started = False
    for k, block in enumerate(blocks):
        kind, _, value = block.partition(":")
        if kind == "blank":
            page.keyboard.press("Enter")
            continue
        if kind in ("image", "gif"):
            _caret_to_end(page, scope)
            if not add_images(page, scope, Path(value), debug_dir):
                continue
            started = False
            continue
        # 글 문단
        if started:
            page.keyboard.press("Enter")
        elif k:  # 바로 앞이 사진 → 커서를 마지막 문단 끝으로 옮기고 쓴다
            _caret_to_end(page, scope)
        if kind == "link":
            label, _, url = value.rpartition("|")
            _type_paragraph(page, scope, label)
            if not add_link(page, scope, label, url):
                _type_paragraph(page, scope, " " + url)  # 링크가 안 되면 주소라도 남긴다
        else:
            _type_paragraph(page, scope, value)
        started = True

    page.wait_for_timeout(500)
    # 빈 글·잘린 글이 비공개로라도 올라가지 않게 확인하고 발행한다
    body = _body_text(scope)
    if len(body.strip()) < 20:
        _dump(page, scope, debug_dir, "body-empty")
        raise RuntimeError(f"본문이 비어 있습니다({len(body.strip())}자) — 발행하지 않았습니다")
    if len(blocks) > 6 and body.count(" ") < 5:
        _dump(page, scope, debug_dir, "body-short")
        raise RuntimeError("본문이 거의 들어가지 않았습니다 — 발행하지 않았습니다")
    result = publish(page, scope, category, private, debug_dir)
    result.update({"title": title, "blocks": len(blocks)})
    return result


# ---------------------------------------------------------------- 디버그
def _dump(page, scope, debug_dir: Path | None, tag: str) -> None:
    if not debug_dir:
        return
    try:
        debug_dir = Path(debug_dir)
        debug_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        page.screenshot(path=str(debug_dir / f"{stamp}-{tag}.png"), full_page=True)
        html = ""
        try:
            html = scope.evaluate("() => document.documentElement.outerHTML")
        except Exception:
            html = page.content()
        (debug_dir / f"{stamp}-{tag}.html").write_text(html or "", encoding="utf-8")
        print(f"  디버그 저장: {debug_dir / f'{stamp}-{tag}.png'}", file=sys.stderr)
    except Exception:
        pass
