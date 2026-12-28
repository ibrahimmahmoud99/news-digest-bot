from __future__ import annotations

import re
from datetime import datetime, timezone

from digest.models import Article, DigestItem, NewsDigest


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
