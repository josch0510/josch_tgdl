"""Forwarding rule conditions: keywords and links in a message's text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

KEYWORD_MODES: tuple[str, ...] = ("any", "all")
MAX_KEYWORDS = 50
MAX_KEYWORD_LEN = 100
MAX_DOMAINS = 50

# Plain-text fallback when Telegram did not mark a link with an entity.
_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"'()\[\]{}]+")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$")


@dataclass(frozen=True)
class MatchRule:
    keywords: tuple[str, ...] = ()
    keyword_mode: str = "any"
    require_link: bool = False
    link_domains: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()     # file categories, any of (Archives, Videos, ...)

    @property
    def has_condition(self) -> bool:
        return bool(self.keywords) or self.require_link or bool(self.categories)


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Telegram entity offsets/lengths count UTF-16 code units."""
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="ignore")


def extract_links(text: str, entities: Iterable[Any] | None) -> list[str]:
    """URLs in a message: visible links (MessageEntityUrl), hidden links
    behind text (MessageEntityTextUrl.url) and, as a fallback, URL-looking
    words in the plain text."""
    links: list[str] = []
    for e in entities or ():
        name = type(e).__name__
        if name == "MessageEntityTextUrl" and getattr(e, "url", None):
            links.append(str(e.url))
        elif name == "MessageEntityUrl":
            links.append(_utf16_slice(text, int(e.offset), int(e.length)))
    links += _URL_RE.findall(text or "")
    seen: set[str] = set()
    return [u for u in (x.strip() for x in links) if u and not (u in seen or seen.add(u))]


def url_host(url: str) -> str | None:
    u = url.strip()
    if "://" not in u:
        u = "http://" + u
    try:
        host = urlsplit(u).hostname
    except ValueError:
        return None
    return host.lower().rstrip(".") if host else None


def domain_matches(host: str, domains: Sequence[str]) -> bool:
    """example.com matches example.com and any subdomain (www.example.com)."""
    return any(host == d or host.endswith("." + d) for d in domains)


def matches(rule: MatchRule, text: str, links: Sequence[str], category: str | None = None) -> bool:
    """All configured conditions must hold (file category AND keywords AND
    link). ``category`` is the message's file category (None: no file)."""
    if not rule.has_condition:
        return False
    if rule.categories and category not in rule.categories:
        return False
    if rule.keywords:
        haystack = (text or "").casefold()
        hits = [k.casefold() in haystack for k in rule.keywords]
        if not (any(hits) if rule.keyword_mode == "any" else all(hits)):
            return False
    if rule.require_link:
        if not links:
            return False
        if rule.link_domains:
            hosts = [h for h in (url_host(u) for u in links) if h]
            if not any(domain_matches(h, rule.link_domains) for h in hosts):
                return False
    return True


# ------------------------------------------------------------- parsing
def parse_keywords(raw: str) -> list[str]:
    """One keyword per line; blank lines ignored; duplicates removed."""
    out: list[str] = []
    for line in (raw or "").splitlines():
        k = line.strip()
        if k and k.casefold() not in {x.casefold() for x in out}:
            out.append(k)
    return out


def normalize_domain(raw: str) -> str | None:
    """'https://www.YouTube.com/watch' -> 'www.youtube.com'; None if invalid."""
    value = raw.strip().lower()
    if not value:
        return None
    host = url_host(value) if ("/" in value or ":" in value) else value.rstrip(".")
    if host and host.startswith("*."):
        host = host[2:]
    if host and host.startswith("www.") and host.count(".") >= 2:
        host = host[4:]  # "www.youtube.com" should also match youtube.com links
    try:
        host = host.encode("idna").decode("ascii") if host else None
    except UnicodeError:
        return None
    return host if host and _DOMAIN_RE.match(host) else None


def parse_domains(raw: str) -> tuple[list[str], list[str]]:
    """Returns (valid domains, invalid entries)."""
    valid: list[str] = []
    invalid: list[str] = []
    for line in re.split(r"[\s,]+", raw or ""):
        if not line:
            continue
        d = normalize_domain(line)
        if d is None:
            invalid.append(line)
        elif d not in valid:
            valid.append(d)
    return valid, invalid
