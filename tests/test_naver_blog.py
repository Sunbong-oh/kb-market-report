"""네이버 블로그 자동 발행(회사 PC) 단위 테스트.

실제 네이버 로그인·에디터·사이트 접속 없이 도는 부분만 확인한다.
  - 글 재료(요약 문장, 뉴스 링크 고르기, 강세종목 고르기)
  - 외국인 선물 GIF (15:45 확정치 반영 · 450×360 · 프레임 수)
  - 글 블록 순서(비공개 발행 전 본문 구성)
  - 상태 마커(중복 발행 방지)

    python -m pytest tests -q
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import naver_blog_content as content  # noqa: E402
import naver_blog_editor as editor  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 14, 16, 45, tzinfo=KST)


# ------------------------------------------------------------------ 글 문구
def test_first_sentence_stops_at_sentence_end():
    note = "지난밤 미국 증시가 반등했습니다. 첫째는 국제유가 급락입니다. 둘째는 AI 옥석 가리기."
    assert content._first_sentence(note) == "지난밤 미국 증시가 반등했습니다."


def test_first_sentence_empty_is_empty():
    assert content._first_sentence("") == ""


def test_link_label_trims_and_adds_press():
    row = {"title": "가" * 80, "press": "매일경제"}
    label = content.link_label(row)
    assert label.endswith("(매일경제)")
    assert "…" in label
    assert len(label) < 80


def test_news_url_with_13_digit_run_is_dropped(monkeypatch):
    rows = [
        {"title": "코스피 사상 최고치 마감", "dt": "20261214153000", "press": "A",
         "url": "https://n.news.naver.com/mnews/article/001/0012345678901"},
        {"title": "외국인 순매수 이어져", "dt": "20261214152000", "press": "B",
         "url": "https://n.news.naver.com/mnews/article/002/0001234567"},
    ]
    monkeypatch.setattr(content, "naver_main_news", lambda **kw: rows)
    picked = content.pick_news("pm", limit=3)
    assert [p["press"] for p in picked] == ["B"]


def test_news_needs_market_keyword(monkeypatch):
    rows = [
        {"title": "연예인 결혼식 사진 공개", "dt": "20261214153000", "press": "A",
         "url": "https://n.news.naver.com/mnews/article/001/0000000001"},
        {"title": "코스피 5,100선 회복", "dt": "20261214152000", "press": "B",
         "url": "https://n.news.naver.com/mnews/article/002/0000000002"},
    ]
    monkeypatch.setattr(content, "naver_main_news", lambda **kw: rows)
    assert [p["press"] for p in content.pick_news("pm")] == ["B"]


def test_news_same_story_is_kept_once(monkeypatch):
    rows = [
        {"title": "외국인 순매수에 코스피 상승 마감", "dt": "20261214153000", "press": "A",
         "url": "https://n.news.naver.com/mnews/article/001/0000000001"},
        {"title": "외국인 순매수에 코스피 상승 마감", "dt": "20261214152000", "press": "B",
         "url": "https://n.news.naver.com/mnews/article/002/0000000002"},
    ]
    monkeypatch.setattr(content, "naver_main_news", lambda **kw: rows)
    assert len(content.pick_news("pm")) == 1


# ------------------------------------------------------------------ 강세종목
def _strong(date: str, name: str, region: str | None = None) -> dict:
    return {"date": date, "ticker": "T", "name": name, "file": f"{date}_T.html", "region": region,
            "changePct": 12.34}


def test_pick_strong_pm_uses_today_kr_only():
    items = [_strong("2026-12-14", "오로라", "🇰🇷 한국시장"), _strong("2026-12-14", "MU"),
             _strong("2026-12-11", "옛날", "🇰🇷 한국시장")]
    day, picked = content.pick_strong(items, NOW, "kr")
    assert day == "2026-12-14"
    assert [p["name"] for p in picked] == ["오로라"]


def test_pick_strong_am_falls_back_to_recent_us_report():
    items = [_strong("2026-12-10", "마이크론"), _strong("2026-12-14", "오로라", "🇰🇷 한국시장")]
    day, picked = content.pick_strong(items, NOW, "us")
    assert day == "2026-12-10"
    assert [p["name"] for p in picked] == ["마이크론"]


def test_pick_strong_am_ignores_old_us_report():
    items = [_strong("2026-12-01", "옛날미국")]
    assert content.pick_strong(items, NOW, "us") == ("", [])


def test_strong_links_point_to_site():
    links = content._strong_links([_strong("2026-12-14", "오로라", "🇰🇷 한국시장")])
    assert links[0]["url"] == f"{content.SITE}/strong/2026-12-14_T.html"
    assert "+12.34%" in links[0]["label"]


# ------------------------------------------------------------------ 선물 GIF
def _snapshot() -> dict:
    times = ["0900", "0901", "0902", "0903", "0904", "0905"]
    return {
        "/api/futures?minutes=1": {
            "futures": {"price": 779.15, "change": 5.55},
            "bars": [{"t": t, "c": 770 + i} for i, t in enumerate(times)],
            "flows": [{"t": t, "외국인": i * 10} for i, t in enumerate(times)],
        },
        "/api/market": {"investors": [{"name": "외국인", "futures": 4724},
                                      {"name": "기관계", "futures": -5081}]},
    }


def test_gif_series_uses_1545_confirmed_flow():
    data = dict(_snapshot()["/api/futures?minutes=1"])
    data["market_flows"] = {"외국인": 4724}
    times, fut, flo = content._gif_series(data)
    assert times[-1] == "1545"          # 확정 프레임이 붙는다
    assert flo[-1] == 4724              # 매매동향 최종값과 일치
    assert len(times) == len(fut) == len(flo)


def test_gif_series_needs_enough_points():
    data = {"bars": [{"t": "0900", "c": 770}], "flows": [{"t": "0900", "외국인": 0}]}
    assert content._gif_series(data) == ([], [], [])


def test_build_futures_gif_makes_450x360_gif(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    path = content.build_futures_gif(NOW, tmp_path, _snapshot())
    assert path and path.exists()
    im = Image.open(path)
    assert im.size == (450, 360)
    assert im.n_frames > 1
    im.seek(im.n_frames - 1)
    assert im.convert("RGB").size == (450, 360)


def test_futures_gif_skips_without_snapshot(tmp_path):
    assert content.build_futures_gif(NOW, tmp_path, {}) is None


def test_nice_ticks_covers_range():
    ticks = content._nice_ticks(770.0, 790.0)
    assert ticks[0] >= 770.0 and ticks[-1] <= 790.0
    assert all(b > a for a, b in zip(ticks, ticks[1:]))


# ------------------------------------------------------------------ 블록 구성
def _blocks(mode: str, meta: dict | None = None, shots: list[str] | None = None,
            gif: str | None = None, date: datetime = NOW) -> list[str]:
    shots_p = [Path(s) for s in (shots or [])]
    return content._blocks(mode, date, meta or {}, shots_p, Path(gif) if gif else None)


def test_pm_blocks_order_and_footer(monkeypatch):
    monkeypatch.setattr(content, "pick_news", lambda *a, **k: [])
    blocks = _blocks("pm", {"one": "▶ 외국인 순매도, 코스피 하락 마감"},
                     ["pm-index.png", "pm-flow.png", "pm-theme.png", "pm-value.png"], "fut.gif")
    assert blocks[0] == "text:외국인 순매도, 코스피 하락 마감"
    assert blocks[1] == "image:pm-index.png"
    assert blocks[2] == "image:pm-flow.png"
    assert blocks[3].startswith("gif:")      # 교차차트 GIF 는 매매동향 아래
    assert blocks.index("image:pm-flow.png") < blocks.index("image:pm-value.png")
    assert blocks[-2].split("|")[0] == "link:▶ Brian's 투자노트 바로가기"
    assert blocks[-1] == f"link:{content.SITE}/|{content.SITE}/"


def test_am_blocks_put_news_between_headline_and_indicators(monkeypatch):
    news = [{"title": "미국 증시 반등", "press": "매일경제", "url": "https://n.news.naver.com/a/1/0000000001", "dt": "x"}]
    monkeypatch.setattr(content, "pick_news", lambda *a, **k: news)
    monkeypatch.setattr(content, "briefing_note", lambda *a, **k: "간밤 미국증시가 반등했습니다. 자세한 설명.")
    blocks = _blocks("am", {"headline": "나스닥 상승", "putcall": "Put/Call 0.87", "sub": "2026-12-14 06:30 KST"},
                     ["am-headline.png", "am-indicators.png"])
    assert blocks[0] == "text:간밤 미국증시가 반등했습니다."
    assert "text:Put/Call 0.87" in blocks
    assert blocks.index("image:am-headline.png") < blocks.index("text:■ 간밤 미국증시 주요 뉴스")
    assert blocks.index("text:■ 간밤 미국증시 주요 뉴스") < blocks.index("image:am-indicators.png")
    assert any(b.startswith("link:미국 증시 반등 (매일경제)|") for b in blocks)
    assert any(b.startswith("text:※ 2026-12-14 06:30 KST") for b in blocks)


def test_news_links_have_blank_line_between(monkeypatch):
    news = [{"title": f"기사 {i}", "press": "A", "url": f"https://n.news.naver.com/m/{i}/000000000{i}", "dt": "x"}
            for i in range(3)]
    monkeypatch.setattr(content, "pick_news", lambda *a, **k: news)
    blocks = _blocks("pm", {})
    first = next(i for i, b in enumerate(blocks) if b.startswith("link:기사 0"))
    assert blocks[first + 1] == "blank"
    assert blocks[first + 2].startswith("link:기사 1")


def test_strong_section_added_when_report_exists(monkeypatch):
    monkeypatch.setattr(content, "pick_news", lambda *a, **k: [])
    meta = {"strong_day": "2026-12-14",
            "strong_links": [{"label": "오로라 +24.62% 상세 리포트", "url": f"{content.SITE}/strong/x.html"}]}
    blocks = _blocks("pm", meta, ["pm-strong.png"])
    assert "text:■ 2026-12-14 강세종목 리포트" in blocks
    assert any(b.startswith("link:오로라 +24.62% 상세 리포트|") for b in blocks)


# ------------------------------------------------------------------ 상태 마커
def test_marker_roundtrip(tmp_path, monkeypatch):
    import naver_blog_auto as auto

    monkeypatch.setenv("NAVER_BLOG_STATE_DIR", str(tmp_path))
    assert auto.already_published(NOW, "am") is None
    auto.write_marker(NOW, "am", {"url": "https://blog.naver.com/brian5302/1", "log_no": "1"})
    got = auto.already_published(NOW, "am")
    assert got["url"].endswith("/1")
    assert auto.marker_path(NOW, "am").name == ".published_2026-12-14_am"
    assert auto.already_published(NOW, "pm") is None


# ------------------------------------------------------------------ 에디터 도우미
def test_css_string_escapes_quotes():
    assert editor._css_str('a"b') == '"a\\"b"'


def test_selectors_cover_login_and_publish():
    # 네이버가 구조를 바꿔도 후보가 여러 개 남아 있게 (한 후보만 두면 바로 깨진다)
    for key in ("TITLE", "IMAGE_BUTTON", "LINK_BUTTON", "PUBLISH_OPEN", "PUBLISH_CONFIRM",
                "CATEGORY_OPEN", "EDITOR_FRAME"):
        assert len(editor.S[key]) >= 2, key
