"""HTML parsing: main text, title, publication date, links, feed discovery and RSS/Atom parsing."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from lxml import etree

try:  # optional, better extraction when installed
    import trafilatura  # type: ignore
except Exception:  # pragma: no cover
    trafilatura = None

NOISE_TAGS = ["script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "iframe", "button"]
WS = re.compile(r"[ \t\r\f\v]+")
NL = re.compile(r"\n{3,}")


@dataclass
class Page:
    url: str
    title: str = ""
    description: str = ""
    text: str = ""
    published: str | None = None
    links: list[dict] = field(default_factory=list)       # {url, text}
    feeds: list[str] = field(default_factory=list)


def to_iso(value) -> str | None:
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else dateparser.parse(str(value), fuzzy=True)
    except (ValueError, OverflowError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if dt.year < 1995 or dt > datetime.now(timezone.utc) + timedelta(days=2):
        return None
    return dt.replace(microsecond=0).isoformat()


def clean_text(s: str) -> str:
    s = unescape(s or "")
    s = WS.sub(" ", s)
    s = "\n".join(line.strip() for line in s.splitlines())
    return NL.sub("\n\n", s).strip()


def html_to_text(html: str) -> str:
    if not html:
        return ""
    if "<" not in html:
        return clean_text(html)
    soup = BeautifulSoup(html, "lxml")
    return clean_text(soup.get_text("\n"))


def _published_from_soup(soup: BeautifulSoup) -> str | None:
    for attr, name in (("property", "article:published_time"), ("property", "og:published_time"),
                       ("name", "pubdate"), ("name", "publish-date"), ("name", "date"),
                       ("itemprop", "datePublished"), ("name", "dc.date"), ("name", "DC.date.issued"),
                       ("property", "article:modified_time")):
        tag = soup.find("meta", attrs={attr: name})
        if tag and tag.get("content"):
            iso = to_iso(tag["content"])
            if iso:
                return iso
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                for k in ("datePublished", "dateCreated", "uploadDate"):
                    if d.get(k):
                        iso = to_iso(d[k])
                        if iso:
                            return iso
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
            elif isinstance(d, list):
                stack.extend(d)
    t = soup.find("time", attrs={"datetime": True})
    if t:
        return to_iso(t["datetime"])
    return None


def parse_html(html: str, url: str) -> Page:
    page = Page(url=url)
    if not html:
        return page
    soup = BeautifulSoup(html, "lxml")
    og = soup.find("meta", attrs={"property": "og:title"})
    page.title = clean_text((og.get("content") if og else None) or (soup.title.string if soup.title and soup.title.string else ""))
    desc = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
    page.description = clean_text(desc.get("content", "")) if desc else ""
    page.published = _published_from_soup(soup)
    for link in soup.find_all("link", attrs={"rel": True, "href": True}):
        rel = " ".join(link.get("rel")).lower() if isinstance(link.get("rel"), list) else str(link.get("rel")).lower()
        typ = (link.get("type") or "").lower()
        if "alternate" in rel and ("rss" in typ or "atom" in typ):
            page.feeds.append(urljoin(url, link["href"]))
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absu = urljoin(url, href).split("#")[0]
        if absu in seen:
            continue
        seen.add(absu)
        page.links.append({"url": absu, "text": clean_text(a.get_text(" "))[:160]})
    text = ""
    if trafilatura is not None:
        try:
            text = trafilatura.extract(html, url=url, include_comments=False, favor_recall=True) or ""
        except Exception:
            text = ""
    if len(text) < 200:
        for tag in soup(NOISE_TAGS):
            tag.decompose()
        main = soup.find("article") or soup.find("main") or soup.find(attrs={"role": "main"}) or soup.body or soup
        text = clean_text(main.get_text("\n"))
        # drop very short lines (menus, buttons)
        lines = [ln for ln in text.splitlines() if len(ln) > 25 or ln.endswith((".", "?", "!", ":"))]
        text = "\n".join(lines) if len("\n".join(lines)) > 200 else text
    page.text = text[:60000]
    return page


ARTICLE_HINT = re.compile(r"/(20\d\d|news|blog|press|article|articles|post|posts|update|updates|story|insights|announcement)s?/", re.I)


def article_links(page: Page, same_domain_only: bool = True, limit: int = 40) -> list[dict]:
    """Heuristic list of links on a listing page that look like individual articles."""
    base = urlparse(page.url).netloc.lower().removeprefix("www.")
    out = []
    for link in page.links:
        u = urlparse(link["url"])
        host = u.netloc.lower().removeprefix("www.")
        if same_domain_only and host != base:
            continue
        segments = [s for s in u.path.split("/") if s]
        long_text = len(link["text"]) >= 25
        looks_article = bool(ARTICLE_HINT.search(u.path + "/")) and len(segments) >= 2
        slug_like = len(segments) >= 1 and segments[-1].count("-") >= 3
        if (looks_article or slug_like) and long_text:
            out.append(link)
        if len(out) >= limit:
            break
    return out


# --- feeds -----------------------------------------------------------------------------------------------
@dataclass
class FeedItem:
    title: str
    url: str
    published: str | None
    summary: str
    publisher: str = ""
    publisher_url: str = ""


def _txt(el) -> str:
    return "".join(el.itertext()).strip() if el is not None else ""


def looks_like_feed(text: str, content_type: str = "") -> bool:
    head = text[:600].lower()
    return ("xml" in content_type and ("<rss" in head or "<feed" in head or "<rdf" in head)) or \
        "<rss" in head or "<feed" in head or "<rdf:rdf" in head


def parse_feed(xml_text: str) -> list[FeedItem]:
    if not xml_text:
        return []
    try:
        root = etree.fromstring(xml_text.encode("utf-8", errors="replace"),
                                parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError:
        return []
    if root is None:
        return []
    items: list[FeedItem] = []

    def local(tag) -> str:
        return tag.split("}")[-1].lower() if isinstance(tag, str) else ""

    for el in root.iter():
        name = local(el.tag)
        if name not in ("item", "entry"):
            continue
        fields = {local(c.tag): c for c in el}
        title = html_to_text(_txt(fields.get("title")))
        link = ""
        if "link" in fields:
            for c in el:
                if local(c.tag) == "link":
                    href = c.get("href")
                    rel = c.get("rel", "alternate")
                    if href and rel == "alternate":
                        link = href
                        break
                    if not href and _txt(c):
                        link = _txt(c)
                        break
        if not link and "guid" in fields and _txt(fields["guid"]).startswith("http"):
            link = _txt(fields["guid"])
        date = None
        for k in ("pubdate", "published", "updated", "date", "issued"):
            if k in fields and _txt(fields[k]):
                date = to_iso(_txt(fields[k]))
                if date:
                    break
        summary = ""
        for k in ("description", "summary", "content", "encoded"):
            if k in fields and _txt(fields[k]):
                summary = html_to_text(_txt(fields[k]))
                break
        publisher, publisher_url = "", ""
        if "source" in fields:
            publisher = _txt(fields["source"])
            publisher_url = fields["source"].get("url", "")
        if title or link:
            items.append(FeedItem(title=title, url=link.strip(), published=date, summary=summary[:3000],
                                  publisher=publisher, publisher_url=publisher_url))
    return items


COMMON_FEED_PATHS = ["/feed", "/rss", "/rss.xml", "/feed.xml", "/atom.xml", "/blog/feed", "/news/feed", "/blog/rss.xml",
                     "/index.xml"]


def load_page(url: str, min_chars: int = 400):
    """Fetch and parse a page; if the static HTML is thin (client-side rendered site) and JS rendering is available,
    render it in headless Chromium. Rendering is only attempted when the plain request succeeded — it is never used
    to get past a block, login or bot protection. Returns (FetchResult, Page | None, rendered: bool)."""
    from . import fetch
    r = fetch.fetch(url)
    page = parse_html(r.text, r.final_url or url) if r.ok else None
    if r.ok and page is not None and len(page.text) < min_chars and fetch.render_available():
        rr = fetch.render(url)
        if rr.ok:
            p2 = parse_html(rr.text, rr.final_url or url)
            if len(p2.text) > len(page.text):
                known = {lk["url"] for lk in p2.links}
                p2.links += [lk for lk in page.links if lk["url"] not in known]
                p2.feeds = list(dict.fromkeys(p2.feeds + page.feeds))
                p2.published = p2.published or page.published
                p2.description = p2.description or page.description
                return rr, p2, True
    return r, page, False
