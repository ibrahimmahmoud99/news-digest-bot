from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import threading
import time
from calendar import timegm
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import feedparser
import requests
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "sources.json"
STATE_PATH = BASE_DIR / "state" / "seen.json"
FEED_HEALTH_PATH = BASE_DIR / "state" / "feed_health.json"
RUN_HISTORY_PATH = BASE_DIR / "state" / "run_history.json"
SOURCE_METRICS_PATH = BASE_DIR / "state" / "source_metrics.json"
ENV_PATH = BASE_DIR / ".env"

TELEGRAM_MAX_LEN = 3900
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("news-digest-bot")


@dataclass
class Article:
    key: str
    title: str
    source: str
    link: str
    snippet: str
    published: datetime
    is_direct_link: bool
    regional_hint: bool = False
    watch_files: tuple[str, ...] = ()
    quality_score: float = 0.0


class DigestItem(BaseModel):
    id: int = Field(description="Numeric ID of the selected article from the input list.")
    category: Literal["regional", "global"] = Field(
        description="'regional' for Middle East & Arab world news; 'global' for major world news."
    )
    importance_score: int = Field(
        default=5,
        ge=1,
        le=10,
        description=(
            "Editorial importance score from 1 to 10 based on real-world political, diplomatic, "
            "security, or economic consequence — NOT buzz or frequency across outlets."
        ),
    )
    story_type: Literal["new_development", "follow_up", "analysis", "background"] = Field(
        default="new_development",
        description=(
            "Editorial classification: 'new_development' (new event/decision/statement), "
            "'follow_up' (important new details or reactions to an ongoing story), "
            "'analysis' (substantive interpretation), or 'background' (contextual explainer — exclude from daily briefing)."
        ),
    )
    watch_file: str = Field(
        default="",
        description=(
            "Exact Arabic name from the configured watch_files list if this regional story belongs to one; "
            "empty string for global stories or regional stories outside those files."
        ),
    )
    tag_ar: str = Field(
        default="",
        description=(
            "Short 1-2 word Arabic topic tag for quick scanning "
            "(e.g. 'أمن', 'دبلوماسية', 'اقتصاد', 'طاقة', 'تكنولوجيا', 'مصر', 'غزة', 'دولي')."
        ),
    )
    summary_ar: str = Field(
        description=(
            "Concise, objective summary in clear Modern Standard Arabic (2-3 sentences max) "
            "based strictly on the provided title and snippet. Do not invent facts."
        )
    )
    why_it_matters_ar: str = Field(
        default="",
        description=(
            "ONLY for the single top story (matching top_story_id): 1 brief Arabic sentence "
            "explaining why it matters or its key impact, strictly grounded in the provided facts. "
            "Leave empty string for all other items."
        ),
    )
    related_ids: list[int] = Field(
        default_factory=list,
        description=(
            "Numeric IDs of OTHER candidate articles from DIFFERENT outlets covering the EXACT SAME "
            "specific event (not merely the same topic or country). Empty list if none."
        ),
    )
    source_additions_ar: list[str] = Field(
        default_factory=list,
        description=(
            "ONLY when related_ids is non-empty: up to 3 brief 1-line Arabic bullets explaining what "
            "each distinct outlet uniquely added (e.g. 'Reuters: أضافت تفاصيل عن...'), strictly grounded "
            "in the provided snippets. Leave empty if no merged sources."
        ),
    )


class NewsDigest(BaseModel):
    headline_ar: str = Field(
        description="A single concise Arabic sentence capturing the main theme of this briefing."
    )
    quick_take_ar: list[str] = Field(
        default_factory=list,
        description="Up to 3 ultra-brief Arabic bullet lines (max 12 words each) for a 15-second scan of the top developments.",
    )
    top_story_id: int | None = Field(
        default=None,
        description="Numeric ID of the single most important story among the selected items.",
    )
    items: list[DigestItem] = Field(
        description="Selected top stories, regional first, then global."
    )


class DigestReview(BaseModel):
    overall_score: int = Field(ge=1, le=10, description="Overall editorial quality score (1-10).")
    top_stories_coverage: int = Field(ge=1, le=10, description="1-10: Are the day's most important stories covered?")
    no_fluff: int = Field(ge=1, le=10, description="1-10: Is the briefing free of trivial or low-value stories?")
    ordering_logic: int = Field(ge=1, le=10, description="1-10: Is the ordering and Top Story choice logical?")
    summary_clarity: int = Field(ge=1, le=10, description="1-10: Is every Arabic summary self-contained and clear without clicking the article?")
    regional_balance: int = Field(ge=1, le=10, description="1-10: Is there good balance across Egypt, the Levant, the Gulf/Yemen, Iran, and global news?")
    global_relevance_ar: int = Field(ge=1, le=10, description="1-10: Are the selected global stories genuinely relevant to an Arab reader?")
    strengths_ar: list[str] = Field(default_factory=list, description="Up to 2 brief Arabic bullets on what worked well.")
    missed_stories_ar: list[str] = Field(
        default_factory=list,
        description="Up to 2 high-impact SKIPPED candidate stories that should have been included (empty list if none were missed).",
    )
    improvements_ar: list[str] = Field(default_factory=list, description="Up to 3 concise, actionable Arabic bullets on specific weaknesses or stories to improve.")


def load_dotenv_if_present() -> None:
    if not ENV_PATH.exists():
        return
    for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_seen(retention_days: int) -> dict[str, dict[str, str]]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.warning("state/seen.json was invalid JSON; starting fresh.")
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    pruned: dict[str, dict[str, str]] = {}
    for key, raw in data.items():
        if isinstance(raw, str):
            ts_str, title, source = raw, "", ""
        elif isinstance(raw, dict):
            ts_str = str(raw.get("ts", ""))
            title = str(raw.get("title", ""))
            source = str(raw.get("source", ""))
        else:
            continue
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                entry: dict[str, str] = {"ts": dt.isoformat()}
                if title:
                    entry["title"] = title
                if source:
                    entry["source"] = source
                pruned[key] = entry
        except ValueError:
            continue
    return pruned


def get_recent_sent_titles(
    seen: dict[str, dict[str, str]],
    hours: int = 36,
    limit: int = 20,
) -> list[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    recent: list[tuple[datetime, str]] = []
    for entry in seen.values():
        if not isinstance(entry, dict):
            continue
        title = (entry.get("title") or "").strip()
        ts_str = entry.get("ts") or ""
        if not title or not ts_str:
            continue
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dt >= cutoff:
            source = (entry.get("source") or "").strip()
            label = f"({source}) {title}" if source else title
            recent.append((dt, label))
    recent.sort(key=lambda item: item[0], reverse=True)
    return [label for _, label in recent[:limit]]


def save_seen(seen: dict[str, dict[str, str]]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(seen, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STATE_PATH)


def clean_html(text: str) -> str:
    if not text:
        return ""
    stripped = re.sub(r"<[^>]+>", " ", text)
    unescaped = html.unescape(stripped)
    return re.sub(r"\s+", " ", unescaped).strip()


def normalize_title(title: str) -> str:
    lowered = title.lower().strip()
    lowered = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def title_key(title: str) -> str:
    return hashlib.sha256(normalize_title(title).encode("utf-8")).hexdigest()[:16]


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


@dataclass
class FetchResult:
    source_name: str
    infer_source: bool
    feed_url: str
    is_gnews: bool
    entries: list
    error: str | None = None


@dataclass
class FetchStats:
    total_feeds: int
    ok_feeds: int
    failed_feeds: list[str]
    empty_feeds: list[str]
    elapsed_s: float
    feed_outcomes: dict[str, tuple[str, str, str]] = None  # type: ignore[assignment]
    source_fetch_stats: dict[str, dict[str, int]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.feed_outcomes is None:
            self.feed_outcomes = {}
        if self.source_fetch_stats is None:
            self.source_fetch_stats = {}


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


def compile_regional_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    cleaned = [kw.strip() for kw in keywords if kw and kw.strip()]
    if not cleaned:
        return None
    # Sort longest-first so multi-word phrases like "middle east" match cleanly.
    cleaned.sort(key=len, reverse=True)
    pattern = r"\b(?:" + "|".join(re.escape(kw) for kw in cleaned) + r")\b"
    return re.compile(pattern, re.IGNORECASE)


def compile_watch_file_patterns(config: dict) -> list[tuple[str, int, re.Pattern[str]]]:
    compiled: list[tuple[str, int, re.Pattern[str]]] = []
    for wf in config.get("watch_files", []):
        if not isinstance(wf, dict):
            continue
        name = str(wf.get("name", "")).strip()
        keywords = wf.get("keywords", [])
        if not name or not isinstance(keywords, list):
            continue
        pat = compile_regional_pattern([str(k) for k in keywords])
        if pat is not None:
            compiled.append((name, max(1, int(wf.get("max", 3))), pat))
    return compiled


HIGH_IMPACT_PATTERN = re.compile(
    r"\b(?:ceasefire|truce|treaty|sanctions?|summit|minister|president|prime minister|"
    r"central bank|imf|inflation|interest rate|currency|oil|gas|lng|nuclear|airstrike|"
    r"missile|drone|attack|explosion|invasion|election|parliament|agreement|deal|"
    r"diplomatic|embassy|tariff|trade|war|military|troops|hostage|evacuation|crisis|"
    r"billion|trillion|security council|un chief)\b",
    re.IGNORECASE,
)
LOW_QUALITY_PATTERN = re.compile(
    r"(?:live-blog|liveblog|in photos:|photo gallery|opinion:|editorial:|podcast:|horoscope|crossword)",
    re.IGNORECASE,
)
BACKGROUND_EXPLAINER_PATTERN = re.compile(
    r"(?:\bwhat we know\b|\bexplainer\b|\bq&a\b|\btimeline\b|\bwho is\b|\bwhat to know\b|\beverything you need to know\b)",
    re.IGNORECASE,
)
TIER_1_SOURCES = {
    "Reuters", "AP News", "AFP", "Financial Times", "WSJ", "Washington Post",
    "BBC", "The Guardian", "Al-Monitor", "Mada Masr", "The National", "Al Jazeera",
}


def compute_article_score(
    art: Article,
    *,
    now: datetime | None = None,
    lookback_hours: float = 14.0,
) -> float:
    """Score article quality & editorial substance (0-100) rather than relying on recency alone."""
    ref_now = now or datetime.now(timezone.utc)
    score = 0.0

    # 1. Source credibility & editorial tier (0-25)
    score += 25.0 if art.source in TIER_1_SOURCES else 18.0

    # 2. Content depth: real snippet + direct publisher link (0-25)
    snip_len = len(art.snippet)
    if snip_len >= 120:
        score += 16.0
    elif snip_len > 0:
        score += 8.0
    if art.is_direct_link:
        score += 9.0

    # 3. High-impact editorial signals (0-25)
    title_hits = {m.group(0).lower() for m in HIGH_IMPACT_PATTERN.finditer(art.title)}
    snippet_hits = {m.group(0).lower() for m in HIGH_IMPACT_PATTERN.finditer(art.snippet)}
    distinct_hits = len(title_hits | snippet_hits)
    score += min(4, distinct_hits) * 6.0
    if title_hits:
        score += 1.0

    # 4. Watch-file & regional relevance (0-15)
    if art.watch_files:
        score += 15.0
    elif art.regional_hint:
        score += 5.0

    # 5. Modest recency factor (0-10) so freshness helps break ties without overriding quality
    age_hours = max(0.0, (ref_now - art.published).total_seconds() / 3600.0)
    window = max(1.0, lookback_hours)
    score += max(0.0, 10.0 * (1.0 - min(age_hours, window) / window))

    # 6. Penalize noisy live-blog micro-blurbs, photo galleries, minor opinion, and generic explainers
    if LOW_QUALITY_PATTERN.search(art.link) or LOW_QUALITY_PATTERN.search(art.title):
        score -= 15.0
    if BACKGROUND_EXPLAINER_PATTERN.search(art.title):
        score -= 8.0

    return round(max(0.0, min(100.0, score)), 1)


def select_balanced_candidates(articles: list[Article], config: dict) -> list[Article]:
    max_per_source = int(config.get("max_per_source", 8))
    max_candidates = int(config.get("max_candidates_for_ai", 140))
    reg_quota = int(config.get("max_regional_candidates", 90))
    glob_quota = int(config.get("max_global_candidates", 50))
    lookback_hours = float(config.get("lookback_hours", 14))
    now = datetime.now(timezone.utc)

    for art in articles:
        if art.quality_score <= 0.0:
            art.quality_score = compute_article_score(art, now=now, lookback_hours=lookback_hours)

    # Rank by objective news quality score (content depth, impact signals, source tier, watch-file fit)
    # rather than raw recency alone.
    def _rank_key(a: Article) -> tuple[float, datetime]:
        return (a.quality_score, a.published)

    regional_all = sorted((a for a in articles if a.regional_hint), key=_rank_key, reverse=True)
    global_all = sorted((a for a in articles if not a.regional_hint), key=_rank_key, reverse=True)

    counts: dict[str, int] = {}

    def _cap_source(pool: list[Article]) -> list[Article]:
        if max_per_source <= 0:
            return pool
        out: list[Article] = []
        for art in pool:
            c = counts.get(art.source, 0)
            if c < max_per_source:
                out.append(art)
                counts[art.source] = c + 1
        return out

    def _interleave_by_source(pool: list[Article]) -> list[Article]:
        buckets: dict[str, list[Article]] = {}
        for art in pool:
            buckets.setdefault(art.source, []).append(art)
        # Order sources by their top article's watch-file match & quality score so high-impact
        # reports from strong international and regional outlets appear first in round 1.
        source_order = sorted(
            buckets.keys(),
            key=lambda s: (bool(buckets[s][0].watch_files), buckets[s][0].quality_score, buckets[s][0].published),
            reverse=True,
        )
        interleaved: list[Article] = []
        round_idx = 0
        while True:
            added = False
            for src in source_order:
                if round_idx < len(buckets[src]):
                    interleaved.append(buckets[src][round_idx])
                    added = True
            if not added:
                break
            round_idx += 1
        return interleaved

    reg_pool = _interleave_by_source(_cap_source(regional_all))
    glob_pool = _interleave_by_source(_cap_source(global_all))

    selected_reg = reg_pool[:reg_quota]
    selected_glob = glob_pool[:glob_quota]

    # Spillover: if one bucket didn't fill its quota, give the unused slots to the other.
    rem_reg = reg_pool[len(selected_reg):]
    rem_glob = glob_pool[len(selected_glob):]

    combined = selected_reg + selected_glob
    spare = max(0, max_candidates - len(combined))
    if spare > 0 and rem_reg:
        take = rem_reg[:spare]
        selected_reg.extend(take)
        spare -= len(take)
    if spare > 0 and rem_glob:
        take = rem_glob[:spare]
        selected_glob.extend(take)

    return (selected_reg + selected_glob)[:max_candidates]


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


INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
GEMINI_TIMEOUT_S = 45


class TransientGeminiError(RuntimeError):
    """Raised when all Gemini/Gemma models fail with transient errors (503, 429, timeout, etc.)."""


def _extract_gemini_output_text(payload: dict) -> str:
    if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        return payload["output_text"]

    steps = payload.get("steps") or []
    texts: list[str] = []
    for step in reversed(steps):
        if step.get("type") != "model_output":
            if texts:
                break
            continue
        for item in step.get("content") or []:
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
        if texts:
            break
    return "".join(reversed(texts)).strip()


def summarize_with_gemini(
    articles: list[Article],
    config: dict,
    recent_sent_titles: list[str] | None = None,
) -> tuple[NewsDigest, str, float]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    max_regional = int(config.get("max_regional", 6))
    max_global = int(config.get("max_global", 4))
    regional_focus = config.get("regional_focus", "Middle East and the Arab world")

    raw_models = [
        config.get("model", "gemini-3.5-flash-lite"),
        *config.get("fallback_models", ["gemini-4-hydrogen", "gemini-3.1-flash-lite"]),
    ]
    models_to_try = list(dict.fromkeys(m for m in raw_models if m))
    timeout_s = int(config.get("gemini_timeout_s", GEMINI_TIMEOUT_S))

    watch_files_cfg = [
        wf for wf in config.get("watch_files", [])
        if isinstance(wf, dict) and str(wf.get("name", "")).strip()
    ]
    watch_rules = ""
    if watch_files_cfg:
        wf_lines = "\n".join(
            f"   - \"{wf['name']}\" (up to {int(wf.get('max', 3))} stories)"
            for wf in watch_files_cfg
        )
        watch_rules = (
            "Regional Watch Files (ملفات المتابعة — prioritize these dossiers and respect each file's max):\n"
            f"{wf_lines}\n"
            "   For each selected regional story that fits a watch file, set `watch_file` to its EXACT Arabic name above. "
            "Respect each file's topical scope strictly (e.g. for 'مصر: سياسة واقتصاد', include ONLY Egyptian political, diplomatic, security, or economic news — skip social, entertainment, or condolence items). "
            "Do NOT force-fill a watch file if there are no important stories for it. "
            "Leave `watch_file` empty for global stories or regional stories outside these files.\n"
        )

    system_instruction = (
        "You are a senior news editor creating a concise bilingual briefing.\n"
        f"Regional focus: {regional_focus}.\n"
        f"{watch_rules}"
        "Rules:\n"
        f"1. Select up to {max_regional} most important REGIONAL stories (or up to the watch_files limits when active) and up to {max_global} most important GLOBAL stories (prioritize global stories with clear economic, energy, tech, or geopolitical relevance for an Arab reader).\n"
        "2. NEWS SCORING (IMPORTANCE OVER BUZZ): Assign each selected item an `importance_score` (1-10) based strictly on real-world political, diplomatic, security, or economic consequence — NOT buzz, recency, or how many outlets repeated it. "
        "A high-impact exclusive or substantive policy report from ONE strong outlet MUST outrank a low-impact viral story covered by 5 outlets.\n"
        "3. STRICT SAME-EVENT MERGING: If multiple candidate articles from DIFFERENT outlets report the EXACT SAME specific event (same actors + same specific meeting/incident/decision + same timeframe), merge them into ONE item:\n"
        "   - Use the richest article as `id` and list the other candidate IDs from DIFFERENT outlets covering that exact event in `related_ids`.\n"
        "   - Write a unified `summary_ar`. Fill `source_additions_ar` with at most 2 short 1-line Arabic bullets ONLY when another outlet adds a genuinely NEW fact, figure, or angle NOT already in `summary_ar` (leave `source_additions_ar` empty if outlets repeat the same facts). ONLY mention outlet names that match the EXACT outlet names of the IDs in `related_ids`.\n"
        "   - CRITICAL: NEVER merge two articles merely because they share keywords, countries, or a general topic. Only merge when they clearly report the exact same specific event.\n"
        "4. NEWS TYPE CLASSIFICATION (`story_type`): Classify every selected item accurately:\n"
        "   - `new_development`: A genuinely new event, decision, official statement, or breaking incident.\n"
        "   - `follow_up`: Important new details, official reactions, or a meaningful new phase of an ongoing story (keep if it adds real new facts beyond recent briefings).\n"
        "   - `analysis`: Substantive interpretation or deep reading — include ONLY if it adds distinct value and does NOT merely repeat an already-covered announcement.\n"
        "   - `background`: Contextual explainers ('What we know', recaps, history) — DO NOT select background articles for the daily briefing.\n"
        "5. STRICT SOURCE DIVERSITY: NEVER pick more than 2 primary stories (`id`) from the same outlet across the entire briefing. "
        "Inside the regional watch files, actively mix international outlets/wires (Reuters, AP News, AFP, BBC, The Guardian, WSJ, Washington Post, Financial Times, France 24, DW) "
        "with regional outlets rather than relying only on Middle East Eye or Al Jazeera.\n"
        "6. Skip minor opinion pieces, lifestyle, sports, or trivial fluff unless it is a major headline.\n"
        "7. Write each `summary_ar` in crisp, objective Modern Standard Arabic (2-3 sentences max) and assign a short 1-2 word Arabic `tag_ar` (e.g. 'أمن', 'دبلوماسية', 'اقتصاد', 'طاقة', 'تكنولوجيا', 'مصر', 'غزة', 'دولي').\n"
        "8. Identify the single highest-impact story via `top_story_id` and provide a 1-sentence `why_it_matters_ar` ONLY for that item (leave `why_it_matters_ar` empty for all other items). Also write 3 ultra-brief bullets in `quick_take_ar` for a 15-second scan.\n"
        "9. STRICT GROUNDING: Base every summary, bullet, `source_additions_ar`, and `why_it_matters_ar` ONLY on the provided titles and snippets. "
        "Never invent facts, quotes, numbers, or context not present in the input. "
        "If no snippet is provided (e.g. paywalled or headline-only), write a brief 1-sentence Arabic summary of the headline and add '(تفاصيل محدودة في الملخص المتاح)'.\n"
        "10. Order the returned items with all 'regional' items first (grouped by watch_file order, highest `importance_score` first), followed by 'global' items.\n"
        "11. Only reference numeric IDs that exist in the input list."
    )

    lines: list[str] = []
    for idx, art in enumerate(articles, start=1):
        ts = art.published.strftime("%Y-%m-%d %H:%M UTC")
        score_meta = f" | Score: {int(round(art.quality_score))}" if art.quality_score > 0 else ""
        wf_meta = f" | Watch: {', '.join(art.watch_files)}" if art.watch_files else ""
        block = f"[{idx}] ({art.source} | {ts}{score_meta}{wf_meta}) {art.title}"
        if art.snippet:
            block += f"\n    Snippet: {art.snippet}"
        lines.append(block)

    recent_block = ""
    if recent_sent_titles:
        recent_lines = "\n".join(f"- {t}" for t in recent_sent_titles)
        recent_block = (
            "Already sent in recent briefings (SKIP these same events even if another outlet rewrote "
            "the headline, UNLESS there is a major new development):\n"
            f"{recent_lines}\n\n"
        )

    prompt = (
        recent_block
        + "Here are the newly published candidate articles from the last cycle. "
        "Select and summarize the most important ones according to your instructions:\n\n"
        + "\n\n".join(lines)
    )

    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": NewsDigest.model_json_schema(),
    }
    last_exc: Exception | None = None

    # Bounded retry plan: try every model once per round, with progressive pauses between rounds.
    # A hard total budget guarantees the whole step can never hang for minutes.
    rounds = max(1, int(config.get("gemini_rounds", 3)))
    raw_delays = config.get("gemini_round_delays_s")
    if isinstance(raw_delays, list) and raw_delays:
        round_delays = [float(d) for d in raw_delays]
    else:
        round_delays = [float(config.get("gemini_round_delay_s", 20))]
    total_budget_s = float(config.get("gemini_total_budget_s", 360))
    attempts = [(rnd, model) for rnd in range(1, rounds + 1) for model in models_to_try]
    t_all = time.monotonic()

    # Call the Interactions REST endpoint directly so there are NO hidden SDK retries.
    for i, (rnd, model) in enumerate(attempts):
        if rnd > 1 and model == models_to_try[0]:
            delay_s = round_delays[min(rnd - 2, len(round_delays) - 1)]
            log.warning(
                "All %d models failed in round %d. Waiting %.0fs before round %d/%d...",
                len(models_to_try), rnd - 1, delay_s, rnd, rounds,
            )
            time.sleep(delay_s)

        remaining = total_budget_s - (time.monotonic() - t_all)
        if remaining < 5:
            log.error("Gemini total budget of %.0fs exhausted; stopping retries.", total_budget_s)
            break
        attempt_timeout = min(timeout_s, remaining)
        has_next = i + 1 < len(attempts)

        log.info(
            "Calling Gemini model: %s (round %d/%d, model %d/%d, timeout=%.0fs, no hidden retries)",
            model, rnd, rounds, models_to_try.index(model) + 1, len(models_to_try), attempt_timeout,
        )
        t_model = time.monotonic()
        body = {
            "model": model,
            "system_instruction": system_instruction,
            "input": prompt,
            "store": False,
            "response_format": response_format,
        }

        try:
            resp = requests.post(
                INTERACTIONS_URL,
                headers=headers,
                json=body,
                timeout=attempt_timeout,
            )
            elapsed = time.monotonic() - t_model
        except requests.RequestException as exc:
            elapsed = time.monotonic() - t_model
            last_exc = TransientGeminiError(f"Gemini model {model} request failed after {elapsed:.1f}s: {exc}")
            if has_next:
                log.warning("Model %s failed (%s) after %.1fs. Moving on in 1.5s...", model, type(exc).__name__, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc from exc

        if not resp.ok:
            retryable = resp.status_code in {408, 429, 500, 502, 503, 504}
            err_cls = TransientGeminiError if retryable else RuntimeError
            last_exc = err_cls(f"Gemini model {model} HTTP {resp.status_code} after {elapsed:.1f}s: {resp.text[:300]}")
            if has_next and retryable:
                log.warning("Model %s returned HTTP %d after %.1fs. Moving on in 1.5s...", model, resp.status_code, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc

        raw_text = _extract_gemini_output_text(resp.json())
        if not raw_text:
            last_exc = TransientGeminiError(f"Gemini model {model} returned an empty response after {elapsed:.1f}s.")
            if has_next:
                log.warning("Model %s returned empty output after %.1fs. Moving on in 1.5s...", model, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc

        digest = NewsDigest.model_validate_json(raw_text)
        log.info("Model %s succeeded (HTTP %d) in %.1fs (round %d).", model, resp.status_code, elapsed, rnd)
        return digest, model, elapsed

    assert last_exc is not None
    raise last_exc


def build_fallback_headlines_digest(articles: list[Article], config: dict) -> NewsDigest:
    """Build a clean headlines-only digest when every AI model is temporarily unavailable."""
    max_regional = int(config.get("max_regional", 8))
    max_global = int(config.get("max_global", 4))

    def _pick(pool: list[tuple[int, Article]], limit: int) -> list[tuple[int, Article]]:
        picked: list[tuple[int, Article]] = []
        counts: dict[str, int] = {}
        overflow: list[tuple[int, Article]] = []
        for idx, art in pool:
            if counts.get(art.source, 0) < 2:
                picked.append((idx, art))
                counts[art.source] = counts.get(art.source, 0) + 1
                if len(picked) >= limit:
                    return picked
            else:
                overflow.append((idx, art))
        for item in overflow:
            if len(picked) >= limit:
                break
            picked.append(item)
        return picked

    reg_pool = [(idx, a) for idx, a in enumerate(articles, start=1) if a.regional_hint]
    glob_pool = [(idx, a) for idx, a in enumerate(articles, start=1) if not a.regional_hint]

    items: list[DigestItem] = []
    for idx, _ in _pick(reg_pool, max_regional):
        items.append(DigestItem(id=idx, category="regional", summary_ar=""))
    for idx, _ in _pick(glob_pool, max_global):
        items.append(DigestItem(id=idx, category="global", summary_ar=""))

    return NewsDigest(
        headline_ar="⚠️ تعذّر التلخيص بالذكاء الاصطناعي مؤقتاً بسبب ضغط الخدمة — إليك أبرز العناوين والروابط:",
        items=items,
    )


def format_digest_messages(
    digest: NewsDigest,
    articles: list[Article],
    tz_offset_hours: int,
    watch_files_order: list[str] | None = None,
) -> tuple[list[tuple[str, list[Article]]], list[Article]]:
    tz = timezone(timedelta(hours=tz_offset_hours))
    now_local = datetime.now(tz)
    if now_local.hour < 5:
        period = "نشرة منتصف الليل"
    elif now_local.hour < 12:
        period = "نشرة الصباح"
    elif now_local.hour < 17:
        period = "نشرة الظهيرة"
    else:
        period = "نشرة المساء"
    date_str = now_local.strftime("%Y-%m-%d | %I:%M %p")

    header_parts = [
        f"📰 <b>{period} — أهم التقارير</b>",
        f"🕒 {html.escape(date_str)} (UTC{tz_offset_hours:+d})",
        "",
        f"<i>{html.escape(digest.headline_ar.strip())}</i>",
    ]
    quick_bullets = [b.strip().lstrip("•- ").strip() for b in digest.quick_take_ar if b and b.strip()][:3]
    if quick_bullets:
        header_parts.append("")
        header_parts.append("⚡ <b>في 15 ثانية:</b>")
        for bullet in quick_bullets:
            header_parts.append(f"• {html.escape(bullet)}")
    header = "\n".join(header_parts)

    STORY_TYPE_LABELS = {
        "follow_up": "🔄 متابعة",
        "analysis": "🔎 تحليل",
    }

    valid_items: list[tuple[DigestItem, Article]] = []
    used_ids: set[int] = set()
    selected_articles: list[Article] = []

    for item in digest.items:
        if item.story_type == "background":
            continue
        if item.id in used_ids or not (1 <= item.id <= len(articles)):
            continue
        used_ids.add(item.id)
        art = articles[item.id - 1]
        valid_items.append((item, art))
        selected_articles.append(art)

    # Resolve validated related_ids per item: only valid unseen candidate IDs from DIFFERENT outlets
    # that are not already selected as another primary story.
    related_map: dict[int, list[Article]] = {}
    claimed_related_ids: set[int] = set()
    for item, primary_art in valid_items:
        rel_arts: list[Article] = []
        seen_outlets: set[str] = {primary_art.source.lower()}
        for rid in item.related_ids:
            if (
                rid == item.id
                or rid in used_ids
                or rid in claimed_related_ids
                or not (1 <= rid <= len(articles))
            ):
                continue
            cand = articles[rid - 1]
            outlet_key = cand.source.lower()
            if outlet_key in seen_outlets:
                continue
            seen_outlets.add(outlet_key)
            claimed_related_ids.add(rid)
            rel_arts.append(cand)
        related_map[item.id] = rel_arts

    top_id = digest.top_story_id
    has_valid_top = top_id is not None and any(item.id == top_id for item, _ in valid_items)

    top_story_item: tuple[DigestItem, Article] | None = None
    regional_items: list[tuple[DigestItem, Article]] = []
    global_items: list[tuple[DigestItem, Article]] = []

    for item, art in valid_items:
        if has_valid_top and item.id == top_id:
            top_story_item = (item, art)
        elif item.category == "regional":
            regional_items.append((item, art))
        else:
            global_items.append((item, art))

    def _sort_by_importance(pool: list[tuple[DigestItem, Article]]) -> list[tuple[DigestItem, Article]]:
        # Python's sort is stable, so ties preserve original editorial order.
        return sorted(pool, key=lambda pair: pair[0].importance_score, reverse=True)

    def _render_block(num: int | None, item: DigestItem, art: Article, *, include_why: bool = False) -> tuple[str, list[Article]]:
        rel_arts = related_map.get(item.id, [])
        safe_title = html.escape(art.title)
        safe_source = html.escape(art.source)
        safe_tag = html.escape(item.tag_ar.strip())
        safe_summary = html.escape(item.summary_ar.strip())
        safe_why = html.escape(item.why_it_matters_ar.strip())
        safe_link = html.escape(art.link, quote=True)

        title_line = f"<b>{num}. {safe_title}</b>" if num is not None else f"<b>{safe_title}</b>"
        if rel_arts:
            extra_lbl = "مصدر آخر" if len(rel_arts) == 1 else f"{len(rel_arts)} مصادر أخرى"
            source_part = f"🏷 <i>{safe_source}</i> + <b>{extra_lbl}</b>"
        else:
            source_part = f"🏷 <i>{safe_source}</i>"
        meta_parts = [source_part]
        if safe_tag:
            meta_parts.append(f"<b>[{safe_tag}]</b>")
        if safe_summary and item.story_type in STORY_TYPE_LABELS:
            meta_parts.append(STORY_TYPE_LABELS[item.story_type])
        meta_line = " · ".join(meta_parts)

        block_lines = [title_line, meta_line]
        if safe_summary:
            block_lines.append(safe_summary)

        if rel_arts:
            additions = [a.strip().lstrip("•- ").strip() for a in item.source_additions_ar if a and a.strip()][:2]
            if additions:
                block_lines.append("🧩 <b>ما أضافته المصادر:</b>")
                for add_line in additions:
                    block_lines.append(f"• {html.escape(add_line)}")

        if include_why and safe_why:
            block_lines.append(f"💡 <b>لماذا يهم؟</b> {safe_why}")

        if rel_arts:
            link_parts = [f"<a href=\"{safe_link}\">{safe_source}</a>"]
            for rel in rel_arts:
                r_link = html.escape(rel.link, quote=True)
                r_src = html.escape(rel.source)
                link_parts.append(f"<a href=\"{r_link}\">{r_src}</a>")
            block_lines.append("🔗 المصادر: " + " · ".join(link_parts))
        else:
            block_lines.append(f"🔗 <a href=\"{safe_link}\">اقرأ التقرير</a>")

        return "\n".join(block_lines), [art, *rel_arts]

    sections: list[tuple[str, list[Article]]] = [(header, [])]
    if top_story_item is not None:
        sections.append(("━━━━━━━━━━━━━━━\n🔥 <b>الخبر الأهم</b>", []))
        sections.append(_render_block(None, top_story_item[0], top_story_item[1], include_why=True))

    has_watch_files = any(item.watch_file.strip() for item, _ in regional_items)

    if regional_items:
        sections.append(("━━━━━━━━━━━━━━━\n🌍 <b>أخبار إقليمية (الشرق الأوسط والعالم العربي)</b>", []))
        if has_watch_files:
            grouped: dict[str, list[tuple[DigestItem, Article]]] = {}
            unmatched: list[tuple[DigestItem, Article]] = []
            for item, art in regional_items:
                wf = item.watch_file.strip()
                if wf:
                    grouped.setdefault(wf, []).append((item, art))
                else:
                    unmatched.append((item, art))

            ordered_names: list[str] = []
            for name in (watch_files_order or []):
                if name in grouped and name not in ordered_names:
                    ordered_names.append(name)
            for name in grouped:
                if name not in ordered_names:
                    ordered_names.append(name)

            for name in ordered_names:
                sections.append((f"📌 <b>{html.escape(name)}</b>", []))
                for num, (item, art) in enumerate(_sort_by_importance(grouped[name]), start=1):
                    sections.append(_render_block(num, item, art))

            if unmatched:
                sections.append(("📌 <b>أخبار إقليمية أخرى</b>", []))
                for num, (item, art) in enumerate(_sort_by_importance(unmatched), start=1):
                    sections.append(_render_block(num, item, art))
        else:
            for num, (item, art) in enumerate(_sort_by_importance(regional_items), start=1):
                sections.append(_render_block(num, item, art))

    if global_items:
        sections.append(("━━━━━━━━━━━━━━━\n🌐 <b>أخبار عالمية</b>", []))
        for num, (item, art) in enumerate(_sort_by_importance(global_items), start=1):
            sections.append(_render_block(num, item, art))

    chunks: list[tuple[str, list[Article]]] = []
    current_text = ""
    current_articles: list[Article] = []
    for part, arts_in_part in sections:
        candidate = f"{current_text}\n\n{part}" if current_text else part
        if len(candidate) <= TELEGRAM_MAX_LEN:
            current_text = candidate
            if arts_in_part:
                current_articles.extend(arts_in_part)
        else:
            if current_text:
                chunks.append((current_text, current_articles))
            # If a single block exceeds the limit, strip HTML tags before truncating
            # so Telegram never receives a broken tag.
            if len(part) > TELEGRAM_MAX_LEN:
                plain = html.escape(clean_html(part))
                current_text = plain[:TELEGRAM_MAX_LEN - 3].rstrip() + "..."
            else:
                current_text = part
            current_articles = list(arts_in_part)
    if current_text:
        chunks.append((current_text, current_articles))

    return chunks, selected_articles


def _post_telegram_message(url: str, chat_id: str, text: str, part_idx: int, total_parts: int) -> None:
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
        except requests.RequestException as exc:
            if attempt < max_attempts:
                log.warning(
                    "Telegram network error on part %d/%d (attempt %d/%d): %s. Retrying in 2s...",
                    part_idx, total_parts, attempt, max_attempts, exc,
                )
                time.sleep(2)
                continue
            raise RuntimeError(f"Telegram network error on part {part_idx}/{total_parts}: {exc}") from exc

        if resp.ok:
            return

        retryable = resp.status_code == 429 or resp.status_code >= 500
        if retryable and attempt < max_attempts:
            delay = 3.0
            if resp.status_code == 429:
                try:
                    delay = float(resp.json().get("parameters", {}).get("retry_after", 3))
                except (ValueError, TypeError):
                    delay = 3.0
                delay = min(max(delay, 1.0), 30.0)
            log.warning(
                "Telegram HTTP %d on part %d/%d (attempt %d/%d). Retrying in %.1fs...",
                resp.status_code, part_idx, total_parts, attempt, max_attempts, delay,
            )
            time.sleep(delay)
            continue

        raise RuntimeError(f"Telegram API error on part {part_idx}/{total_parts}: {resp.status_code} {resp.text}")


def send_telegram_chunks(
    chunks: list[tuple[str, list[Article]]],
    seen: dict[str, dict[str, str]],
) -> tuple[int, int]:
    """Send Telegram message chunks sequentially and persist seen.json after EACH sent chunk."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    total_parts = len(chunks)
    sent_parts = 0
    saved_articles = 0

    for idx, (text, chunk_articles) in enumerate(chunks, start=1):
        try:
            _post_telegram_message(url, chat_id, text, idx, total_parts)
        except Exception as exc:
            log.error(
                "PARTIAL SEND FAILURE on part %d/%d (already sent & saved %d articles from %d chunk(s)): %s",
                idx, total_parts, saved_articles, sent_parts, exc,
            )
            raise

        sent_parts += 1
        log.info("Sent Telegram message %d/%d (%d chars, %d articles)", idx, total_parts, len(text), len(chunk_articles))

        if chunk_articles:
            now_iso = datetime.now(timezone.utc).isoformat()
            for art in chunk_articles:
                seen[art.key] = {
                    "ts": now_iso,
                    "title": art.title,
                    "source": art.source,
                }
            save_seen(seen)
            saved_articles += len(chunk_articles)
            log.info("Persisted %d sent article(s) to state/seen.json (total saved this run: %d).", len(chunk_articles), saved_articles)

    return sent_parts, saved_articles


def load_feed_health() -> dict[str, dict]:
    if not FEED_HEALTH_PATH.exists():
        return {}
    try:
        data = json.loads(FEED_HEALTH_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        log.warning("state/feed_health.json was invalid JSON; starting fresh.")
        return {}


def save_feed_health(health: dict[str, dict]) -> None:
    FEED_HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = FEED_HEALTH_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(health, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(FEED_HEALTH_PATH)


def update_feed_health(
    health: dict[str, dict],
    stats: FetchStats,
    now_iso: str | None = None,
) -> dict[str, dict]:
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    updated: dict[str, dict] = {}
    for feed_url, (label, status, error) in stats.feed_outcomes.items():
        prev = health.get(feed_url, {}) if isinstance(health.get(feed_url), dict) else {}
        prev_fail = int(prev.get("consecutive_failures", 0))
        prev_empty = int(prev.get("consecutive_empty", 0))
        last_ok_ts = str(prev.get("last_ok_ts", ""))

        if status == "ok":
            entry = {
                "label": label,
                "last_status": "ok",
                "consecutive_failures": 0,
                "consecutive_empty": 0,
                "last_ok_ts": ts,
                "last_error": "",
            }
        elif status == "empty":
            entry = {
                "label": label,
                "last_status": "empty",
                "consecutive_failures": 0,
                "consecutive_empty": prev_empty + 1,
                "last_ok_ts": last_ok_ts,
                "last_error": "",
            }
        else:
            entry = {
                "label": label,
                "last_status": "failed",
                "consecutive_failures": prev_fail + 1,
                "consecutive_empty": prev_empty,
                "last_ok_ts": last_ok_ts,
                "last_error": error,
            }
        updated[feed_url] = entry
    return updated


def get_unhealthy_feeds(health: dict[str, dict], threshold: int = 3) -> list[dict]:
    unhealthy: list[dict] = []
    for feed_url, entry in sorted(health.items()):
        if not isinstance(entry, dict):
            continue
        fails = int(entry.get("consecutive_failures", 0))
        empties = int(entry.get("consecutive_empty", 0))
        if fails >= threshold or empties >= threshold:
            unhealthy.append({"url": feed_url, **entry})
    return unhealthy


def load_run_history() -> list[dict]:
    if not RUN_HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(RUN_HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        log.warning("state/run_history.json was invalid JSON; starting fresh.")
        return []


def save_run_history(history: list[dict], limit: int = 60) -> None:
    RUN_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    trimmed = history[-max(1, limit):]
    tmp_path = RUN_HISTORY_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(trimmed, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(RUN_HISTORY_PATH)


def load_source_metrics() -> dict[str, dict]:
    if not SOURCE_METRICS_PATH.exists():
        return {}
    try:
        data = json.loads(SOURCE_METRICS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        log.warning("state/source_metrics.json was invalid JSON; starting fresh.")
        return {}


def save_source_metrics(metrics: dict[str, dict]) -> None:
    SOURCE_METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = SOURCE_METRICS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(metrics, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(SOURCE_METRICS_PATH)


def update_source_metrics(
    metrics: dict[str, dict],
    fetch_stats: FetchStats,
    articles: list[Article],
    digest: NewsDigest | None = None,
    now_iso: str | None = None,
) -> dict[str, dict]:
    ts = now_iso or datetime.now(timezone.utc).isoformat()
    updated: dict[str, dict] = {
        src: dict(entry) for src, entry in metrics.items() if isinstance(entry, dict)
    }

    def _entry(src: str) -> dict:
        return updated.setdefault(
            src,
            {
                "runs": 0,
                "feeds_total": 0,
                "feeds_ok": 0,
                "raw_recent": 0,
                "dup_count": 0,
                "candidates": 0,
                "candidates_with_snippet": 0,
                "quality_score_sum": 0.0,
                "selected_primary": 0,
                "selected_merged": 0,
                "high_impact_selected": 0,
                "importance_score_sum": 0,
                "last_seen_ts": ts,
            },
        )

    touched_sources: set[str] = set()
    for src, sfs in fetch_stats.source_fetch_stats.items():
        e = _entry(src)
        e["feeds_total"] = int(e.get("feeds_total", 0)) + int(sfs.get("feeds_total", 0))
        e["feeds_ok"] = int(e.get("feeds_ok", 0)) + int(sfs.get("feeds_ok", 0))
        e["raw_recent"] = int(e.get("raw_recent", 0)) + int(sfs.get("raw_recent", 0))
        e["dup_count"] = int(e.get("dup_count", 0)) + int(sfs.get("dup_seen", 0)) + int(sfs.get("dup_in_run", 0))
        e["last_seen_ts"] = ts
        touched_sources.add(src)

    for art in articles:
        e = _entry(art.source)
        e["candidates"] = int(e.get("candidates", 0)) + 1
        if art.snippet:
            e["candidates_with_snippet"] = int(e.get("candidates_with_snippet", 0)) + 1
        e["quality_score_sum"] = round(float(e.get("quality_score_sum", 0.0)) + float(art.quality_score), 1)
        e["last_seen_ts"] = ts
        touched_sources.add(art.source)

    if digest is not None:
        used_ids: set[int] = set()
        for item in digest.items:
            if item.story_type == "background":
                continue
            if item.id in used_ids or not (1 <= item.id <= len(articles)):
                continue
            used_ids.add(item.id)
            art = articles[item.id - 1]
            e = _entry(art.source)
            e["selected_primary"] = int(e.get("selected_primary", 0)) + 1
            e["importance_score_sum"] = int(e.get("importance_score_sum", 0)) + int(item.importance_score)
            if item.importance_score >= 7:
                e["high_impact_selected"] = int(e.get("high_impact_selected", 0)) + 1
            touched_sources.add(art.source)

            seen_rel_outlets = {art.source.lower()}
            for rid in item.related_ids:
                if rid == item.id or not (1 <= rid <= len(articles)):
                    continue
                rel_art = articles[rid - 1]
                if rel_art.source.lower() in seen_rel_outlets:
                    continue
                seen_rel_outlets.add(rel_art.source.lower())
                re_entry = _entry(rel_art.source)
                re_entry["selected_merged"] = int(re_entry.get("selected_merged", 0)) + 1
                touched_sources.add(rel_art.source)

    for src in touched_sources:
        e = updated[src]
        e["runs"] = int(e.get("runs", 0)) + 1
        ft = int(e.get("feeds_total", 0))
        fo = int(e.get("feeds_ok", 0))
        rr = int(e.get("raw_recent", 0))
        dc = int(e.get("dup_count", 0))
        cands = int(e.get("candidates", 0))
        snips = int(e.get("candidates_with_snippet", 0))
        sel_p = int(e.get("selected_primary", 0))
        sel_m = int(e.get("selected_merged", 0))
        e["fetch_success_rate"] = round(100.0 * fo / ft, 1) if ft > 0 else 100.0
        e["duplicate_rate"] = round(100.0 * dc / rr, 1) if rr > 0 else 0.0
        e["snippet_rate"] = round(100.0 * snips / cands, 1) if cands > 0 else 0.0
        e["selection_rate"] = round(100.0 * (sel_p + sel_m) / cands, 1) if cands > 0 else 0.0
        e["avg_quality_score"] = round(float(e.get("quality_score_sum", 0.0)) / cands, 1) if cands > 0 else 0.0
        e["avg_importance_score"] = round(int(e.get("importance_score_sum", 0)) / sel_p, 1) if sel_p > 0 else 0.0

    return updated


def review_digest_with_ai(
    digest_text: str,
    config: dict,
    *,
    articles: list[Article] | None = None,
    selected_ids: set[int] | None = None,
) -> tuple[DigestReview, str, float] | None:
    """Independent, non-blocking AI editorial critic evaluating the final briefing against available candidates and stats."""
    if not config.get("ai_editorial_review", True):
        return None
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key or not digest_text.strip():
        return None

    raw_models = [
        config.get("model", "gemini-3.5-flash-lite"),
        *config.get("fallback_models", ["gemini-3.6-flash"]),
    ]
    models_to_try = list(dict.fromkeys(m for m in raw_models if m))[:2]
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": DigestReview.model_json_schema(),
    }
    system_instruction = (
        "You are an independent senior Arabic newsroom editor auditing a daily Telegram news briefing.\n"
        "You are given THREE inputs: (1) the final sent briefing, (2) the candidate pool showing [SELECTED] vs [SKIPPED] stories, "
        "and (3) regional/watch-file and source distribution statistics.\n"
        "Be honest, evidence-based, and strict — do NOT flatter the briefing. Compare what was sent against what was SKIPPED.\n"
        "Evaluate it on 6 criteria (1-10 each):\n"
        "1. top_stories_coverage: Did we cover the day's most consequential events from the candidate pool, or did we miss major SKIPPED stories?\n"
        "2. no_fluff: Are trivial, social, or low-value stories avoided?\n"
        "3. ordering_logic: Is the Top Story choice and ordering logical?\n"
        "4. summary_clarity: Is every Arabic summary clear and self-contained without opening the article?\n"
        "5. regional_balance: Given what was available in the candidate pool, is there healthy balance across Egypt, the Levant, the Gulf/Yemen, Iran, and global news?\n"
        "6. global_relevance_ar: Are the global stories genuinely relevant or impactful for an Arab reader?\n"
        "List up to 2 high-impact SKIPPED stories in `missed_stories_ar` if any major story was missed, plus up to 2 strengths and up to 3 concrete improvements."
    )

    sel_set = selected_ids or set()
    stats_block = ""
    candidates_block = ""
    if articles:
        reg_avail = sum(1 for a in articles if a.regional_hint)
        glob_avail = len(articles) - reg_avail
        wf_avail: dict[str, int] = {}
        wf_sel: dict[str, int] = {}
        src_avail: dict[str, int] = {}
        src_sel: dict[str, int] = {}
        for idx, art in enumerate(articles, start=1):
            is_sel = idx in sel_set
            src_avail[art.source] = src_avail.get(art.source, 0) + 1
            if is_sel:
                src_sel[art.source] = src_sel.get(art.source, 0) + 1
            for wf in art.watch_files:
                wf_avail[wf] = wf_avail.get(wf, 0) + 1
                if is_sel:
                    wf_sel[wf] = wf_sel.get(wf, 0) + 1

        wf_summary = ", ".join(f"{k}: {wf_sel.get(k, 0)}/{v}" for k, v in wf_avail.items()) or "none"
        src_summary = ", ".join(
            f"{s}: {src_sel.get(s, 0)}/{c}"
            for s, c in sorted(src_avail.items(), key=lambda kv: (src_sel.get(kv[0], 0), kv[1]), reverse=True)[:14]
        )
        stats_block = (
            "=== INPUT 3: SOURCE & REGIONAL STATS (selected/available) ===\n"
            f"Pool: {len(articles)} total ({reg_avail} regional, {glob_avail} global), {len(sel_set)} selected/merged.\n"
            f"Watch files (selected/available): {wf_summary}\n"
            f"Top sources (selected/available): {src_summary}\n\n"
        )

        # Show top 80 candidates by quality_score (compact 1-line format) so the critic can spot missed high-impact stories.
        ranked_cands = sorted(
            enumerate(articles, start=1),
            key=lambda pair: (pair[0] in sel_set, pair[1].quality_score),
            reverse=True,
        )[:80]
        cand_lines = []
        for idx, art in ranked_cands:
            flag = "SELECTED" if idx in sel_set else "SKIPPED"
            wf_tag = f" | WF: {', '.join(art.watch_files)}" if art.watch_files else ""
            cand_lines.append(
                f"[{idx}] [{flag}] ({art.source} | Score:{int(round(art.quality_score))}{wf_tag}) {art.title}"
            )
        candidates_block = "=== INPUT 2: CANDIDATE POOL (top 80) ===\n" + "\n".join(cand_lines) + "\n\n"

    audit_input = (
        "=== INPUT 1: FINAL SENT BRIEFING ===\n"
        f"{digest_text[:12000]}\n\n"
        f"{candidates_block}"
        f"{stats_block}"
        "Audit the briefing honestly based on all three inputs."
    )

    for model in models_to_try:
        t0 = time.monotonic()
        body = {
            "model": model,
            "system_instruction": system_instruction,
            "input": audit_input,
            "store": False,
            "response_format": response_format,
        }
        try:
            resp = requests.post(INTERACTIONS_URL, headers=headers, json=body, timeout=30)
            elapsed = time.monotonic() - t0
            if not resp.ok:
                log.warning("AI editorial review HTTP %d on %s (non-fatal).", resp.status_code, model)
                continue
            raw_text = _extract_gemini_output_text(resp.json())
            if not raw_text:
                continue
            review = DigestReview.model_validate_json(raw_text)
            log.info("AI editorial review completed via %s in %.1fs (overall=%d/10).", model, elapsed, review.overall_score)
            return review, model, elapsed
        except Exception as exc:
            log.warning("AI editorial review failed on %s (non-fatal): %s", model, exc)
            continue
    return None


def build_run_record(
    *,
    status: str,
    mode: str,
    fetch_stats: FetchStats,
    unhealthy_feeds: list[dict],
    candidates: int,
    selected: int,
    primary_model: str,
    used_model: str,
    gemini_elapsed_s: float,
    total_elapsed_s: float,
    editorial_review: dict | None = None,
    error: str = "",
    now_iso: str | None = None,
) -> dict:
    used_fallback = bool(used_model and used_model != primary_model)
    rec = {
        "ts": now_iso or datetime.now(timezone.utc).isoformat(),
        "status": status,
        "mode": mode,
        "feeds_ok": fetch_stats.ok_feeds,
        "feeds_total": fetch_stats.total_feeds,
        "failed_feeds": list(fetch_stats.failed_feeds),
        "empty_feeds": list(fetch_stats.empty_feeds),
        "unhealthy_feeds": [str(f.get("label", f.get("url", ""))) for f in unhealthy_feeds],
        "candidates": candidates,
        "selected": selected,
        "primary_model": primary_model,
        "used_model": used_model,
        "used_fallback": used_fallback,
        "fetch_s": round(fetch_stats.elapsed_s, 1),
        "gemini_s": round(gemini_elapsed_s, 1),
        "total_s": round(total_elapsed_s, 1),
        "error": error[:300],
    }
    if editorial_review is not None:
        rec["editorial_review"] = editorial_review
    return rec


def render_github_step_summary(
    record: dict,
    history: list[dict],
    unhealthy_feeds: list[dict],
    threshold: int = 3,
    source_metrics: dict[str, dict] | None = None,
) -> str:
    status_badges = {
        "ok": "✅ نجح",
        "degraded-headlines-only": "⚠️ وضع الطوارئ (عناوين فقط)",
        "no-articles": "ℹ️ لا توجد أخبار جديدة",
        "failed": "❌ فشل",
    }
    status_label = status_badges.get(record["status"], record["status"])

    used_model = record.get("used_model") or "—"
    if record["status"] == "degraded-headlines-only":
        model_label = f"`{used_model}` (⚠️ كل نماذج AI تعذّرت)"
    elif record.get("used_fallback"):
        model_label = f"`{used_model}` (⚠️ نموذج احتياطي بدل `{record['primary_model']}`)"
    elif used_model != "—":
        model_label = f"`{used_model}` (✅ الأساسي)"
    else:
        model_label = "—"

    lines = [
        "## 🩺 مركز مراقبة صحة News Digest Bot",
        "",
        "| المؤشر | القيمة |",
        "|---|---|",
        f"| **الحالة** | {status_label} (`{record['mode']}`) |",
        f"| **المصادر المستجيبة** | **{record['feeds_ok']} / {record['feeds_total']}** (فشل: {len(record['failed_feeds'])} · فارغ: {len(record['empty_feeds'])}) |",
        f"| **الأخبار المجمّعة ← المختارة** | **{record['candidates']}** ← **{record['selected']}** |",
        f"| **نموذج Gemini** | {model_label} |",
        f"| **الزمن** | جلب `{record['fetch_s']}s` · تلخيص `{record['gemini_s']}s` · الإجمالي `{record['total_s']}s` |",
    ]

    if record.get("error"):
        lines.extend(["", f"> **الخطأ:** `{record['error']}`"])

    review = record.get("editorial_review")
    if isinstance(review, dict):
        lines.extend([
            "",
            f"### 📝 مراجعة الجودة التحريرية (AI Critic: **{review.get('overall_score', '—')}/10**)",
            "",
            "| المعيار | الدرجة |",
            "|---|---|",
            f"| تغطية أهم أحداث اليوم | {review.get('top_stories_coverage', '—')}/10 |",
            f"| خلو النشرة من الأخبار التافهة | {review.get('no_fluff', '—')}/10 |",
            f"| منطقية الترتيب والخبر الأهم | {review.get('ordering_logic', '—')}/10 |",
            f"| وضوح الملخص بدون الرجوع للمقال | {review.get('summary_clarity', '—')}/10 |",
            f"| التوازن الجغرافي | {review.get('regional_balance', '—')}/10 |",
            f"| ملاءمة الأخبار العالمية للقارئ العربي | {review.get('global_relevance_ar', '—')}/10 |",
        ])
        strengths = review.get("strengths_ar") or []
        if strengths:
            lines.append("")
            lines.append("**نقاط القوة:**")
            for s in strengths[:2]:
                lines.append(f"- {s}")
        missed = review.get("missed_stories_ar") or []
        if missed:
            lines.append("")
            lines.append("**أخبار مهمة فاتت النشرة:**")
            for m in missed[:2]:
                lines.append(f"- {m}")
        improvements = review.get("improvements_ar") or []
        if improvements:
            lines.append("")
            lines.append("**ملاحظات للتحسين:**")
            for imp in improvements[:3]:
                lines.append(f"- {imp}")

    if record["failed_feeds"]:
        lines.extend(["", f"**مصادر فشلت في هذا التشغيل:** {', '.join(record['failed_feeds'])}"])
    if unhealthy_feeds:
        lines.extend(["", f"### ⚠️ مصادر متعثّرة (≥ {threshold} مرات متتالية)"])
        for item in unhealthy_feeds[:10]:
            lbl = item.get("label", item.get("url", "unknown"))
            fails = int(item.get("consecutive_failures", 0))
            empties = int(item.get("consecutive_empty", 0))
            detail = f"فشل {fails} مرات" if fails >= threshold else f"فارغ {empties} مرات"
            lines.append(f"- **{lbl}**: {detail}")

    if source_metrics:
        ranked = sorted(
            source_metrics.items(),
            key=lambda kv: (
                int(kv[1].get("selected_primary", 0)) + int(kv[1].get("selected_merged", 0)),
                int(kv[1].get("high_impact_selected", 0)),
                float(kv[1].get("avg_quality_score", 0.0)),
            ),
            reverse=True,
        )
        top_sources = ranked[:8]
        if top_sources:
            lines.extend([
                "",
                "### 📈 جودة المصادر (تراكمي — أعلى 8 مصادر)",
                "",
                "| المصدر | نجاح الجلب | تكرار | نسبة الاختيار | أخبار مهمة | متوسط الجودة |",
                "|---|---|---|---|---|---|",
            ])
            for src_name, sm in top_sources:
                lines.append(
                    f"| {src_name} | {sm.get('fetch_success_rate', 0)}% | {sm.get('duplicate_rate', 0)}% "
                    f"| {sm.get('selection_rate', 0)}% ({sm.get('selected_primary', 0)}+{sm.get('selected_merged', 0)}) "
                    f"| {sm.get('high_impact_selected', 0)} | {sm.get('avg_quality_score', 0)} |"
                )

    recent = history[-5:]
    if recent:
        lines.extend([
            "",
            "### 📊 آخر التشغيلات",
            "",
            "| الوقت (UTC) | الحالة | المصادر | الأخبار | النموذج | تقييم AI | الزمن |",
            "|---|---|---|---|---|---|---|",
        ])
        for r in reversed(recent):
            ts_short = str(r.get("ts", ""))[:16].replace("T", " ")
            st = status_badges.get(str(r.get("status", "")), str(r.get("status", "")))
            feeds = f"{r.get('feeds_ok', 0)}/{r.get('feeds_total', 0)}"
            arts = f"{r.get('candidates', 0)}→{r.get('selected', 0)}"
            mdl = f"`{r.get('used_model') or '—'}`" + (" ⚠️" if r.get("used_fallback") else "")
            rev = r.get("editorial_review")
            rev_str = f"{rev['overall_score']}/10" if isinstance(rev, dict) and rev.get("overall_score") else "—"
            tot = f"{r.get('total_s', 0)}s"
            lines.append(f"| {ts_short} | {st} | {feeds} | {arts} | {mdl} | {rev_str} | {tot} |")

    return "\n".join(lines) + "\n"


def write_github_step_summary(markdown: str) -> bool:
    summary_path = (os.environ.get("GITHUB_STEP_SUMMARY") or "").strip()
    if not summary_path:
        return False
    try:
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(markdown)
        return True
    except OSError as exc:
        log.warning("Could not write GITHUB_STEP_SUMMARY (non-fatal): %s", exc)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch, summarize, and send a bilingual news digest to Telegram.")
    parser.add_argument("--dry-run", action="store_true", help="Run Gemini summarization and print output without sending to Telegram or saving state.")
    parser.add_argument("--fetch-only", action="store_true", help="Only fetch and list candidate articles (no Gemini or Telegram calls).")
    args = parser.parse_args()

    t_start = time.monotonic()
    load_dotenv_if_present()
    config = load_config()
    seen = load_seen(int(config.get("seen_retention_days", 7)))
    feed_health = load_feed_health()
    run_history = load_run_history()
    source_metrics = load_source_metrics()
    alert_threshold = int(config.get("feed_health_alert_threshold", 3))
    history_limit = int(config.get("run_history_limit", 60))
    primary_model = str(config.get("model", "gemini-3.5-flash-lite"))
    mode = "dry-run" if args.dry_run else "live"

    articles, fetch_stats = fetch_articles(config, seen)
    updated_health = update_feed_health(feed_health, fetch_stats)
    unhealthy_feeds = get_unhealthy_feeds(updated_health, threshold=alert_threshold)

    reg_cand = sum(1 for a in articles if a.regional_hint)
    glob_cand = len(articles) - reg_cand
    log.info(
        "Collected %d unique unseen candidate articles (regional=%d, global=%d; %d/%d feeds OK, %.1fs).",
        len(articles),
        reg_cand,
        glob_cand,
        fetch_stats.ok_feeds,
        fetch_stats.total_feeds,
        fetch_stats.elapsed_s,
    )
    if fetch_stats.failed_feeds:
        log.warning("Failed feeds (%d): %s", len(fetch_stats.failed_feeds), ", ".join(fetch_stats.failed_feeds))
    if fetch_stats.empty_feeds:
        log.warning("Empty feeds (%d): %s", len(fetch_stats.empty_feeds), ", ".join(fetch_stats.empty_feeds))
    if unhealthy_feeds:
        log.warning(
            "Persistently unhealthy feeds (>=%d consecutive runs): %s",
            alert_threshold,
            ", ".join(str(f.get("label", f.get("url"))) for f in unhealthy_feeds),
        )

    if args.fetch_only:
        for idx, art in enumerate(articles, start=1):
            tag = "REG" if art.regional_hint else "GLB"
            wf_str = f" [WF: {', '.join(art.watch_files)}]" if art.watch_files else ""
            print(f"[{idx:02d}] [{tag}]{wf_str} ({art.source}) {art.title}")
            if art.snippet:
                print(f"     {art.snippet[:140]}...")
        return 0

    def _record_and_summarize(
        status: str,
        *,
        selected_count: int = 0,
        used_model: str = "",
        gemini_elapsed: float = 0.0,
        digest_obj: NewsDigest | None = None,
        editorial_review: dict | None = None,
        error: str = "",
    ) -> None:
        updated_metrics = update_source_metrics(source_metrics, fetch_stats, articles, digest=digest_obj)
        record = build_run_record(
            status=status,
            mode=mode,
            fetch_stats=fetch_stats,
            unhealthy_feeds=unhealthy_feeds,
            candidates=len(articles),
            selected=selected_count,
            primary_model=primary_model,
            used_model=used_model,
            gemini_elapsed_s=gemini_elapsed,
            total_elapsed_s=time.monotonic() - t_start,
            editorial_review=editorial_review,
            error=error,
        )
        history_view = [*run_history, record]
        if not args.dry_run:
            save_feed_health(updated_health)
            save_run_history(history_view, limit=history_limit)
            save_source_metrics(updated_metrics)
        write_github_step_summary(
            render_github_step_summary(
                record,
                history_view,
                unhealthy_feeds,
                threshold=alert_threshold,
                source_metrics=updated_metrics,
            )
        )

    if not articles:
        log.info("No new articles found; nothing to send.")
        if not args.dry_run:
            save_seen(seen)
        _record_and_summarize("no-articles")
        return 0

    recent_titles = get_recent_sent_titles(
        seen,
        hours=int(config.get("recent_dedup_hours", 36)),
        limit=int(config.get("recent_dedup_limit", 20)),
    )
    run_status = "ok"
    used_model = ""
    gemini_elapsed = 0.0
    selected: list[Article] = []
    digest: NewsDigest | None = None
    chunks: list[tuple[str, list[Article]]] = []

    try:
        try:
            digest, used_model, gemini_elapsed = summarize_with_gemini(
                articles,
                config,
                recent_sent_titles=recent_titles,
            )
        except TransientGeminiError as exc:
            if not config.get("headlines_fallback_on_transient", True):
                raise
            log.warning(
                "All AI models temporarily unavailable (%s). Falling back to headlines-only digest.",
                exc,
            )
            digest = build_fallback_headlines_digest(articles, config)
            used_model = "headlines-only-fallback"
            gemini_elapsed = 0.0
            run_status = "degraded-headlines-only"

        watch_files_order = [
            str(wf["name"]).strip()
            for wf in config.get("watch_files", [])
            if isinstance(wf, dict) and str(wf.get("name", "")).strip()
        ]
        chunks, selected = format_digest_messages(
            digest,
            articles,
            int(config.get("timezone_offset_hours", 3)),
            watch_files_order=watch_files_order,
        )

        if not selected:
            log.info("Gemini (%s) selected 0 articles; nothing to send.", used_model)
            _record_and_summarize("no-articles", used_model=used_model, gemini_elapsed=gemini_elapsed, digest_obj=digest)
            return 0

        if args.dry_run:
            for idx, (msg, chunk_articles) in enumerate(chunks, start=1):
                print(f"\n===== MESSAGE {idx}/{len(chunks)} ({len(chunk_articles)} articles) =====\n")
                print(msg)
        else:
            sent_parts, saved_articles = send_telegram_chunks(chunks, seen)
            log.info("Completed Telegram delivery: %d/%d chunks sent, %d articles saved to state/seen.json.", sent_parts, len(chunks), saved_articles)
    except Exception as exc:
        _record_and_summarize(
            "failed",
            selected_count=len(selected),
            used_model=used_model,
            gemini_elapsed=gemini_elapsed,
            digest_obj=digest,
            error=str(exc),
        )
        raise

    # Independent non-blocking AI editorial review (runs AFTER Telegram delivery so it never delays or breaks delivery).
    editorial_review_dict: dict | None = None
    if run_status == "ok" and chunks:
        rendered_text = "\n\n".join(msg for msg, _ in chunks)
        selected_ids_for_review: set[int] = set()
        if digest is not None:
            for item in digest.items:
                if item.story_type == "background":
                    continue
                if 1 <= item.id <= len(articles):
                    selected_ids_for_review.add(item.id)
                for rid in item.related_ids:
                    if 1 <= rid <= len(articles):
                        selected_ids_for_review.add(rid)
        rev_res = review_digest_with_ai(
            rendered_text,
            config,
            articles=articles,
            selected_ids=selected_ids_for_review,
        )
        if rev_res is not None:
            rev_obj, rev_model, _ = rev_res
            editorial_review_dict = {**rev_obj.model_dump(), "reviewer_model": rev_model}
            if args.dry_run:
                print(f"\n===== AI EDITORIAL REVIEW ({rev_obj.overall_score}/10 via {rev_model}) =====")
                print(json.dumps(editorial_review_dict, indent=2, ensure_ascii=False))

    _record_and_summarize(
        run_status,
        selected_count=len(selected),
        used_model=used_model,
        gemini_elapsed=gemini_elapsed,
        digest_obj=digest,
        editorial_review=editorial_review_dict,
    )

    log.info(
        "RUN SUMMARY | status=%s | mode=%s | feeds=%d/%d | failed=%d | empty=%d | unhealthy=%d | candidates=%d | selected=%d | model=%s | fallback=%s | review=%s | fetch=%.1fs | gemini=%.1fs | total=%.1fs",
        run_status,
        mode,
        fetch_stats.ok_feeds,
        fetch_stats.total_feeds,
        len(fetch_stats.failed_feeds),
        len(fetch_stats.empty_feeds),
        len(unhealthy_feeds),
        len(articles),
        len(selected),
        used_model,
        used_model != primary_model,
        f"{editorial_review_dict['overall_score']}/10" if editorial_review_dict else "none",
        fetch_stats.elapsed_s,
        gemini_elapsed,
        time.monotonic() - t_start,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
