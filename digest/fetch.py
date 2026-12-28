from __future__ import annotations

import logging
import threading
import time
from calendar import timegm
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import feedparser
import requests

from digest.models import Article, FetchResult, FetchStats
from digest.scoring import (
    compile_regional_pattern,
    compile_watch_file_patterns,
    compute_article_score,
    select_balanced_candidates,
)
from digest.state import clean_html, normalize_title, title_key

log = logging.getLogger("news-digest-bot")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; NewsDigestBot/1.0; +https://github.com/)"
}

SOURCE_ALIASES = {
    "the wall street journal": "WSJ",
    "wall street journal": "WSJ",
    "wsj": "WSJ",
    "the washington post": "Washington Post",
    "washington post": "Washington Post",
    "associated press": "AP News",
    "ap news": "AP News",
    "the associated press": "AP News",
    "reuters": "Reuters",
    "afp.com": "AFP",
    "afp": "AFP",
    "financial times": "Financial Times",
    "the guardian": "The Guardian",
    "al-monitor": "Al-Monitor",
    "al monitor": "Al-Monitor",
    "middle east eye": "Middle East Eye",
    "al jazeera": "Al Jazeera",
    "asharq al-awsat": "Asharq Al-Awsat",
    "the national": "The National",
    "mada masr": "Mada Masr",
    "ahram online": "Ahram Online",
    "haaretz": "Haaretz",
    "the times of israel": "Times of Israel",
    "times of israel": "Times of Israel",
    "l'orient today": "L'Orient Today",
    "bbc": "BBC",
    "bbc news": "BBC",
    "france 24": "France 24",
    "dw": "DW",
    "deutsche welle": "DW",
    "cnbc": "CNBC",
    "npr": "NPR",
}


def normalize_source_name(name: str) -> str:
    cleaned = name.strip()
    return SOURCE_ALIASES.get(cleaned.lower(), cleaned)


def parse_google_news_title(raw_title: str, entry: dict) -> tuple[str, str | None]:
    inferred_source = None
    src_obj = entry.get("source")
    if isinstance(src_obj, dict) and src_obj.get("title"):
        inferred_source = normalize_source_name(str(src_obj["title"]))

    title = raw_title.strip()
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        tail_norm = normalize_source_name(tail)
        if inferred_source and (
            tail_norm.lower() == inferred_source.lower() or tail.strip().lower() == str(src_obj.get("title", "")).lower()
        ):
            title = head.strip()
        elif not inferred_source and len(tail) <= 40:
            inferred_source = tail_norm
            title = head.strip()
    return title, inferred_source


def extract_published(entry: dict) -> datetime:
    for field in ("published_parsed", "updated_parsed"):
        val = entry.get(field)
        if val:
            return datetime.fromtimestamp(timegm(val), tz=timezone.utc)
    return datetime.now(timezone.utc)


# Google News throttles bursts from a single IP, so cap concurrent requests to it
# (direct publisher RSS feeds stay fully parallel).
GNEWS_MAX_CONCURRENT = 2
GNEWS_SPACING_S = 0.5
GNEWS_RETRY_DELAY_S = 3.0
_gnews_semaphore = threading.Semaphore(GNEWS_MAX_CONCURRENT)


def _http_get_feed(feed_url: str, is_gnews: bool) -> requests.Response:
    if not is_gnews:
        resp = requests.get(feed_url, headers=HTTP_HEADERS, timeout=20)
        resp.raise_for_status()
        return resp

    last_exc: requests.RequestException | None = None
    for attempt in range(1, 3):
        with _gnews_semaphore:
            try:
                resp = requests.get(feed_url, headers=HTTP_HEADERS, timeout=20)
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                last_exc = exc
            finally:
                time.sleep(GNEWS_SPACING_S)
        if attempt == 1:
            time.sleep(GNEWS_RETRY_DELAY_S)
    assert last_exc is not None
    raise last_exc


def _fetch_single_feed(configured_name: str, infer_source: bool, feed_url: str) -> FetchResult:
    is_gnews = "news.google.com" in urlparse(feed_url).netloc
    try:
        resp = _http_get_feed(feed_url, is_gnews)
    except requests.RequestException as exc:
        return FetchResult(
            source_name=configured_name,
            infer_source=infer_source,
            feed_url=feed_url,
            is_gnews=is_gnews,
            entries=[],
            error=str(exc),
        )

    parsed = feedparser.parse(resp.content)
    return FetchResult(
        source_name=configured_name,
        infer_source=infer_source,
        feed_url=feed_url,
        is_gnews=is_gnews,
        entries=list(parsed.entries),
    )


def extract_snippet(entry: dict, title: str, is_gnews: bool, max_snippet_chars: int = 900) -> str:
    raw = entry.get("summary") or entry.get("description") or ""
    if not raw:
        content_list = entry.get("content")
        if isinstance(content_list, list):
            for item in content_list:
                if isinstance(item, dict) and item.get("value"):
                    raw = str(item["value"])
                    break
    snippet = clean_html(str(raw))
    # Google News descriptions typically just repeat the title and outlet name.
    if is_gnews and normalize_title(snippet).startswith(normalize_title(title)):
        snippet = ""
    if len(snippet) > max_snippet_chars:
        snippet = snippet[:max_snippet_chars - 3].rstrip() + "..."
    return snippet


def fetch_articles(config: dict, seen: dict[str, dict[str, str]]) -> tuple[list[Article], FetchStats]:
    t0 = time.monotonic()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=config.get("lookback_hours", 14))
    regional_re = compile_regional_pattern(config.get("regional_keywords", []))
    watch_patterns = compile_watch_file_patterns(config)
    max_snippet_chars = int(config.get("max_snippet_chars", 900))

    tasks: list[tuple[str, bool, str]] = []
    for src in config.get("sources", []):
        configured_name = src["name"]
        infer_source = bool(src.get("infer_source_from_title", False))
        for feed_url in src.get("feeds", []):
            tasks.append((configured_name, infer_source, feed_url))

    results: list[FetchResult] = []
    max_workers = min(int(config.get("fetch_workers", 8)), max(1, len(tasks)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(_fetch_single_feed, name, infer_src, url): idx
            for idx, (name, infer_src, url) in enumerate(tasks)
        }
        ordered: dict[int, FetchResult] = {}
        for future in as_completed(future_map):
            ordered[future_map[future]] = future.result()
        results = [ordered[i] for i in range(len(tasks))]

    by_key: dict[str, Article] = {}
    failed_feeds: list[str] = []
    empty_feeds: list[str] = []
    feed_outcomes: dict[str, tuple[str, str, str]] = {}
    source_fetch_stats: dict[str, dict[str, int]] = {}
    ok_feeds = 0

    def _src_bucket(name: str) -> dict[str, int]:
        return source_fetch_stats.setdefault(
            name,
            {
                "feeds_total": 0,
                "feeds_ok": 0,
                "raw_recent": 0,
                "dup_seen": 0,
                "dup_in_run": 0,
            },
        )

    for res in results:
        configured_name = res.source_name
        infer_source = res.infer_source
        is_gnews = res.is_gnews
        label = f"{configured_name} ({'Google News' if is_gnews else 'RSS'})"
        if not infer_source:
            _src_bucket(configured_name)["feeds_total"] += 1

        if res.error is not None:
            log.warning("Failed to fetch feed %s: %s", label, res.error)
            failed_feeds.append(label)
            feed_outcomes[res.feed_url] = (label, "failed", res.error[:200])
            continue

        ok_feeds += 1
        if not infer_source:
            _src_bucket(configured_name)["feeds_ok"] += 1
        if not res.entries:
            log.warning("Feed returned 0 entries: %s", label)
            empty_feeds.append(label)
            feed_outcomes[res.feed_url] = (label, "empty", "")
            continue

        feed_outcomes[res.feed_url] = (label, "ok", "")
        log.info("Fetched %d entries from %s", len(res.entries), label)

        for entry in res.entries:
            raw_title = clean_html(entry.get("title", ""))
            link = (entry.get("link") or "").strip()
            if not raw_title or not link:
                continue

            if is_gnews:
                title, inferred = parse_google_news_title(raw_title, entry)
                source_name = inferred if (infer_source and inferred) else configured_name
            else:
                title = raw_title
                source_name = configured_name

            published = extract_published(entry)
            if published < cutoff:
                continue

            sb = _src_bucket(source_name)
            sb["raw_recent"] += 1

            key = title_key(title)
            if key in seen:
                sb["dup_seen"] += 1
                continue

            snippet = extract_snippet(entry, title, is_gnews, max_snippet_chars)

            haystack = f"{title} {snippet}"
            matched_watch = tuple(name for name, _, pat in watch_patterns if pat.search(haystack))
            regional_hint = bool(matched_watch or (regional_re and regional_re.search(haystack)))

            candidate = Article(
                key=key,
                title=title,
                source=source_name,
                link=link,
                snippet=snippet,
                published=published,
                is_direct_link=not is_gnews,
                regional_hint=regional_hint,
                watch_files=matched_watch,
            )

            existing = by_key.get(key)
            if existing is None:
                by_key[key] = candidate
            else:
                sb["dup_in_run"] += 1
                # Prefer direct official RSS link or richer snippet.
                cand_score = (candidate.is_direct_link, len(candidate.snippet))
                exist_score = (existing.is_direct_link, len(existing.snippet))
                if cand_score > exist_score:
                    by_key[key] = candidate

    selected_candidates = select_balanced_candidates(list(by_key.values()), config)
    stats = FetchStats(
        total_feeds=len(tasks),
        ok_feeds=ok_feeds,
        failed_feeds=failed_feeds,
        empty_feeds=empty_feeds,
        elapsed_s=time.monotonic() - t0,
        feed_outcomes=feed_outcomes,
        source_fetch_stats=source_fetch_stats,
    )
    return selected_candidates, stats
