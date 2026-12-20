"""Date-bounded Telegram technology and hiring coverage from public indexes and feeds."""
from __future__ import annotations

import datetime as dt
import html
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from .notify import pages
from .util import IST, canonical_url, clip, norm, now, parse_iso

HN = "https://hn.algolia.com/api/v1/search"
GOOGLE = "https://news.google.com/rss/search"
FEEDS = {
    "TechCrunch": "https://techcrunch.com/feed/",
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/index",
    "Lobsters": "https://lobste.rs/rss",
}


class NewsPages(list):
    """Rendered pages with source completeness for the brief delivery checkpoint."""

    def __init__(self, pages, *, complete=True):
        super().__init__(pages)
        self.complete = complete


@dataclass(frozen=True)
class Story:
    title: str
    url: str
    published: dt.datetime
    source: str
    summary: str = ""


def archive(label, stories, start, end):
    """Keep every fetched headline, including ones outside this display window."""
    from .db import DB
    db = DB()
    try:
        db.c.executescript("""
        CREATE TABLE IF NOT EXISTS news_archive (
            section TEXT, url TEXT, title TEXT, published REAL, source TEXT, summary TEXT,
            fetched_at TEXT, last_seen TEXT, PRIMARY KEY(section, url, published)
        );
        CREATE INDEX IF NOT EXISTS news_archive_date ON news_archive(section, published);
        """)
        stamp = now().isoformat()
        rows = []
        for story in stories:
            try:
                url = urlsplit(story.url)
                if (url.scheme not in ("http", "https") or not url.hostname or url.username
                        or not story.title.strip() or not story.published.tzinfo):
                    continue
                rows.append((label, story.url, story.title, story.published.timestamp(),
                             story.source, story.summary, stamp, stamp))
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue
        with db.c:
            db.c.executemany("""INSERT INTO news_archive VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(section,url,published) DO UPDATE SET last_seen=excluded.last_seen""", rows)
        return [Story(row["title"], row["url"], dt.datetime.fromtimestamp(row["published"], IST),
                      row["source"], row["summary"]) for row in db.c.execute(
            "SELECT * FROM news_archive WHERE section=? AND published>=? AND published<? ORDER BY published DESC",
            (label, start.timestamp(), end.timestamp()))]
    finally:
        db.c.close()


def _get(url, **params):
    response = requests.get(url, params=params, timeout=(3, 5), headers={"User-Agent": "JobHunter/1.0"})
    response.raise_for_status()
    return response


def _hn(start, end):
    result = _get(HN, tags="story", hitsPerPage=50,
                  numericFilters=f"created_at_i>={int(start.timestamp())},created_at_i<{int(end.timestamp())}").json()
    return [Story(row["title"], row.get("url") or f"https://news.ycombinator.com/item?id={row['objectID']}",
                  dt.datetime.fromtimestamp(row["created_at_i"], IST), "Hacker News")
            for row in result["hits"] if row.get("title") and row.get("created_at_i")]


def _hn_catch_up(start, end):
    midnight = dt.datetime.combine(end.date(), dt.time.min, IST)
    if start >= midnight:
        return _hn(start, end)
    # Query today separately so popular older posts cannot crowd out today's news.
    with ThreadPoolExecutor(max_workers=2) as pool:
        current = pool.submit(_hn, midnight, end)
        earlier = pool.submit(_hn, start, midnight)
        return current.result() + earlier.result()


def _rss(response, source, *, descriptions=False):
    root = ET.fromstring(response.content)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("Missing RSS channel")
    stories = []
    for entry in channel.findall("item"):
        title, url, stamp = (entry.findtext(key, "") for key in ("title", "link", "pubDate"))
        if not (title and url and stamp):
            continue
        try:
            published = parsedate_to_datetime(stamp)
        except (ValueError, TypeError, OverflowError):
            continue
        if published.tzinfo is None:
            continue
        publisher = entry.findtext("source") or source
        suffix = f" - {publisher}"
        summary = ""
        if descriptions:
            summary = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", entry.findtext("description", ""))).split())
        stories.append(Story(title.removesuffix(suffix), url, published.astimezone(IST), publisher, summary))
    return stories


def _google(topic, start, end):
    # The provider's date operators are only a broad search. Filter exact IST timestamps locally.
    query = (f"{topic} after:{start.date() - dt.timedelta(days=1)} "
             f"before:{end.date() + dt.timedelta(days=1)}")
    return _rss(_get(GOOGLE, q=query, hl="en-IN", gl="IN", ceid="IN:en"), "Google News")


def _line(story):
    e = html.escape
    stamp = story.published.astimezone(IST).strftime("%d %b %H:%M")
    line = f'• <a href="{e(story.url, quote=True)}">{e(clip(story.title, 185))}</a> · {e(clip(story.source, 75))} · {stamp}'
    if story.summary and norm(story.summary) != norm(story.title):
        line += "\n  " + e(clip(story.summary, 185))
    return line


def digest(start, end, *, compact=False):
    """Gather independent sources concurrently; render only rows inside the requested range."""
    if end <= start:
        return [f"<b>News · {start:%d %b %Y}</b>\nThe day has just begun in IST. Check again shortly."]
    with ThreadPoolExecutor(max_workers=7) as pool:
        sources = [
            ("Hacker News", pool.submit(_hn_catch_up if compact else _hn, start, end), 3 if compact else 8),
            *((label, pool.submit(lambda url, name: _rss(_get(url), name, descriptions=name != "Lobsters"),
                                  url, label), 1 if compact else 3) for label, url in FEEDS.items()),
            ("Tech headlines", pool.submit(_google, '("tech news" OR "artificial intelligence" OR software) '
                                           '(site:theverge.com OR site:wired.com OR site:reuters.com OR site:venturebeat.com)',
                                           start, end),
             2 if compact else 6),
            ("Hiring &amp; job market", pool.submit(_google, '(tech OR software OR AI) (hiring OR layoffs OR jobs)', start, end),
             3 if compact else 7),
            ("India &amp; world", pool.submit(_google, 'site:reuters.com OR site:apnews.com OR site:thehindu.com', start, end),
             2 if compact else 5),
        ]
        blocks, unavailable, seen = [], [], set()
        today_start = dt.datetime.combine(end.date(), dt.time.min, IST)
        for label, future, limit in sources:
            try:
                stories = future.result()
            except (requests.RequestException, ET.ParseError, ValueError, KeyError, TypeError, OverflowError):
                unavailable.append(label)
                stories = []
            saved = archive(label, stories, start, end)
            stories = [*stories, *saved]
            current, earlier = [], []
            for story in stories:
                if not (start <= story.published < end) or not story.title.strip() or len(html.escape(story.url)) > 1600:
                    continue
                target = earlier if compact and story.published < today_start else current
                if len(target) >= (2 if target is earlier else limit):
                    continue
                try:
                    url = urlsplit(story.url)
                    if url.scheme not in ("https", "http") or not url.hostname or url.username:
                        continue
                    keys = {("url", canonical_url(story.url)), ("title", norm(story.title))}
                except ValueError:
                    continue
                if keys & seen:
                    continue
                seen.update(keys)
                target.append(_line(story))
                if len(current) == limit and (start >= today_start or not compact or len(earlier) == 2):
                    break
            if current or earlier:
                lines = current + (["<i>Earlier in the catch-up window</i>\n" + earlier[0], *earlier[1:]] if earlier else [])
                blocks.extend([f"<b>{label}</b>\n{lines[0]}", *lines[1:]])
    last_day = (end - dt.timedelta(microseconds=1)).date()
    dates = f"{start:%d %b %Y}" if start.date() == last_day else f"{start:%d %b %Y} – {last_day:%d %b %Y}"
    if not blocks:
        blocks.append("No timestamped results available from the sources checked.")
    if unavailable:
        blocks.append("Unavailable sources · " + ", ".join(unavailable))
    blocks.append("Selected stories · publication or Hacker News submission time in IST. "
                  "Fetched headlines are archived locally; dates before collection may be incomplete.")
    return NewsPages(pages(f"<b>News · {dates}</b>", blocks), complete=not unavailable)


def command(arg, at=None):
    at = at or now()
    today = at.date()
    arg = arg.strip().casefold().rstrip("?")
    if arg in ("", "today", "yesterday"):
        day = today - dt.timedelta(days=arg == "yesterday")
    else:
        day = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
            try:
                day = dt.datetime.strptime(arg, fmt).date()
                break
            except ValueError:
                continue
        if day is None:
            return "Try <code>news</code>, <code>news yesterday</code> or <code>news YYYY-MM-DD</code>."
    if day > today:
        return "That date is in the future in IST. Try today or an earlier date."
    start = dt.datetime.combine(day, dt.time.min, IST)
    return digest(start, min(start + dt.timedelta(days=1), at))


def catch_up(since, at=None):
    at = at or now()
    midnight = dt.datetime.combine(at.date(), dt.time.min, IST)
    return digest(min(parse_iso(since) or midnight, midnight), at, compact=True)
