import pytest
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from tgdl.core.matching import (
    MatchRule, extract_links, matches, normalize_domain, parse_domains, parse_keywords, url_host,
)


def u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_extract_links_utf16_offsets_and_hidden_links() -> None:
    text = "😀 新影片 https://youtu.be/abc 請看"
    ents = [MessageEntityUrl(offset=u16("😀 新影片 "), length=u16("https://youtu.be/abc")),
            MessageEntityTextUrl(offset=0, length=2, url="https://www.youtube.com/watch?v=1")]
    assert extract_links(text, ents) == ["https://youtu.be/abc", "https://www.youtube.com/watch?v=1"]


def test_extract_links_plain_text_fallback_and_dedup() -> None:
    assert extract_links("see www.example.com/a and https://x.org/b https://x.org/b", None) == \
        ["www.example.com/a", "https://x.org/b"]
    assert extract_links("no links here", []) == []


@pytest.mark.parametrize("rule, text, links, expected", [
    (MatchRule(keywords=("4K", "藍光")), "新片 4k 上架", [], True),                    # any, case-insensitive
    (MatchRule(keywords=("4K", "藍光"), keyword_mode="all"), "新片 4k 上架", [], False),
    (MatchRule(keywords=("4K", "藍光"), keyword_mode="all"), "4K 藍光版", [], True),
    (MatchRule(require_link=True), "hi", ["https://a.com"], True),
    (MatchRule(require_link=True), "hi", [], False),
    (MatchRule(require_link=True, link_domains=("youtube.com",)), "", ["https://m.youtube.com/x"], True),
    (MatchRule(require_link=True, link_domains=("youtube.com",)), "", ["https://notyoutube.com/x"], False),
    (MatchRule(require_link=True, link_domains=("youtube.com",)), "", ["https://youtube.com.evil.io"], False),
    (MatchRule(keywords=("release",), require_link=True), "new release", [], False),   # AND
    (MatchRule(keywords=("release",), require_link=True), "new release", ["https://g.com"], True),
    (MatchRule(), "anything", ["https://a.com"], False),                              # no condition
])
def test_matches(rule, text, links, expected) -> None:
    assert matches(rule, text, links) is expected


def test_parse_and_normalize() -> None:
    assert parse_keywords(" a \n\nB\nb\n中文 ") == ["a", "B", "中文"]
    assert normalize_domain("https://WWW.YouTube.com/watch?v=1") == "youtube.com"
    assert normalize_domain("*.github.com") == "github.com"
    assert normalize_domain("www.com") == "www.com"
    assert normalize_domain("例子.台灣") == "xn--fsqu00a.xn--kpry57d"
    assert normalize_domain("bad_domain!") is None and normalize_domain("-x.com") is None
    assert parse_domains("youtube.com, github.com\nbad!") == (["youtube.com", "github.com"], ["bad!"])
    assert url_host("Example.COM/path") == "example.com"
