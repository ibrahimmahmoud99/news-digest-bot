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
    r"(?:live-blog|liveblog|in photos:|photo gallery|podcast:|horoscope|crossword|wordle|quiz:|"
    r"\bperfumer\b|\bfragrances?\b|\bhaute couture\b|\bfashion week\b|\btravel guide\b|\bhotel review\b|\brecipes?\b)",
    re.IGNORECASE,
)
BACKGROUND_EXPLAINER_PATTERN = re.compile(
    r"(?:\bwhat we know\b|\bexplainer\b|\bq&a\b|\btimeline\b|\bwho is\b|\bwhat to know\b|\beverything you need to know\b)",
    re.IGNORECASE,
)
INVESTIGATION_SIGNALS = re.compile(
    r"(?:investigation|investigates?|exposé|exclusive|times investigation|"
    r"special report|months of reporting|spent months|in-depth|"
    r"how we reported|here['’]s how we|behind the reporting|"
    r"the secret of|rebuilt with|looted|recruited)",
    re.IGNORECASE,
)
DEEP_CONTENT_PATTERN = re.compile(
    r"(?:\blong read\b|\bbig read\b|\bdeep dive\b|\bclandestine\b|\bessay\b|"
    r"\bfeature\b|\bstrategy\b|\bdoctrine\b|\bgeopolitic\w*\b|\binside\s+(?:the|a)\b)",
    re.IGNORECASE,
)
TIER_1_SOURCES = {
    "New York Times", "Financial Times", "The Economist", "Foreign Affairs", "Foreign Policy",
    "The Atlantic", "Project Syndicate", "WSJ", "Washington Post", "The Guardian",
    "Reuters", "AP News", "AFP", "BBC", "Al-Monitor", "Mada Masr", "The National", "Al Jazeera",
}
DEEP_CONTENT_KINDS = {"longform", "opinion", "study"}


def matches_priority_author(author: str, priority_authors: list[str] | set[str] | None) -> bool:
    if not author or not priority_authors:
        return False
    author_low = author.lower()
    return any(p.strip().lower() in author_low for p in priority_authors if p and p.strip())


def compute_article_score(
    art: Article,
    *,
    now: datetime | None = None,
    lookback_hours: float = 14.0,
    priority_authors: list[str] | set[str] | None = None,
) -> float:
    """Score article editorial depth & substance (0-100), prioritizing investigations, long-form reports & top columnists."""
    ref_now = now or datetime.now(timezone.utc)
    score = 0.0
    combined_text = f"{art.title} {art.snippet}"

    # 1. Source credibility & editorial tier (0-22)
    score += 22.0 if art.source in TIER_1_SOURCES else 15.0

    # 2. Content depth: real snippet + direct publisher link (0-22)
    snip_len = len(art.snippet)
    if snip_len >= 180:
        score += 15.0
    elif snip_len >= 100:
        score += 12.0
    elif snip_len > 0:
        score += 7.0
    if art.is_direct_link:
        score += 7.0

    # 3. Primary editorial track bonus: investigations, longform reports, columnists & studies
    if art.content_kind in ("longform", "study"):
        score += 14.0
    elif art.content_kind == "opinion":
        score += 12.0 if art.author else 8.0

    if art.author:
        score += 3.0
    if matches_priority_author(art.author, priority_authors):
        score += 10.0

    has_investigation_signal = bool(INVESTIGATION_SIGNALS.search(combined_text))
    if has_investigation_signal:
        score += 12.0

    deep_hits = {m.group(0).lower() for m in DEEP_CONTENT_PATTERN.finditer(combined_text)}
    score += min(2, len(deep_hits)) * 4.0

    # 4. High-impact geopolitical/economic signals (0-18)
    title_hits = {m.group(0).lower() for m in HIGH_IMPACT_PATTERN.finditer(art.title)}
    snippet_hits = {m.group(0).lower() for m in HIGH_IMPACT_PATTERN.finditer(art.snippet)}
    distinct_hits = len(title_hits | snippet_hits)
    score += min(4, distinct_hits) * 4.0
    if title_hits:
        score += 2.0

    # 5. Watch-file & regional relevance (0-12)
    if art.watch_files:
        score += 12.0
    elif art.regional_hint:
        score += 5.0

    # 6. Modest recency factor (0-6) so freshness helps break ties without overriding depth
    age_hours = max(0.0, (ref_now - art.published).total_seconds() / 3600.0)
    window = max(1.0, lookback_hours)
    score += max(0.0, 6.0 * (1.0 - min(age_hours, window) / window))

    # 7. Penalize noisy live-blog micro-blurbs, photo galleries, lifestyle fluff, podcasts,
    #    and generic explainers (but NEVER penalize a strong investigation with an explainer-like title).
    if LOW_QUALITY_PATTERN.search(art.link) or LOW_QUALITY_PATTERN.search(art.title):
        score -= 18.0
    if BACKGROUND_EXPLAINER_PATTERN.search(art.title) and not has_investigation_signal:
        score -= 10.0

    return round(max(0.0, min(100.0, score)), 1)


def select_balanced_candidates(articles: list[Article], config: dict) -> list[Article]:
    max_per_source = int(config.get("max_per_source", 8))
    max_candidates = int(config.get("max_candidates_for_ai", 140))
    reg_quota = int(config.get("max_regional_candidates", 90))
    glob_quota = int(config.get("max_global_candidates", 50))
    lookback_hours = float(config.get("lookback_hours", 14))
    deep_lookback_hours = float(config.get("deep_lookback_hours", max(36.0, lookback_hours)))
    priority_authors = config.get("priority_authors") or []
    now = datetime.now(timezone.utc)

    for art in articles:
        if art.quality_score <= 0.0:
            win = deep_lookback_hours if art.content_kind in DEEP_CONTENT_KINDS else lookback_hours
            art.quality_score = compute_article_score(
                art,
                now=now,
                lookback_hours=win,
                priority_authors=priority_authors,
            )

    def _rank_key(a: Article) -> tuple[bool, float, datetime]:
        return (a.content_kind in DEEP_CONTENT_KINDS, a.quality_score, a.published)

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
        source_order = sorted(
            buckets.keys(),
            key=lambda s: (
                buckets[s][0].content_kind in DEEP_CONTENT_KINDS,
                bool(buckets[s][0].watch_files),
                buckets[s][0].quality_score,
                buckets[s][0].published,
            ),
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

    has_deep = any(a.content_kind in DEEP_CONTENT_KINDS for a in articles)
    if not has_deep or "max_deep_candidates" not in config:
        reg_pool = _interleave_by_source(_cap_source(regional_all))
        glob_pool = _interleave_by_source(_cap_source(global_all))

        selected_reg = reg_pool[:reg_quota]
        selected_glob = glob_pool[:glob_quota]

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

    # When deep content (longform reports, features, columnists) is present, reserve dedicated
    # candidate slots first so breaking-news volume never crowds out deep journalism.
    deep_quota = min(max_candidates, int(config.get("max_deep_candidates", 95)))
    news_quota = max(0, max_candidates - deep_quota)

    deep_reg = [a for a in regional_all if a.content_kind in DEEP_CONTENT_KINDS]
    deep_glob = [a for a in global_all if a.content_kind in DEEP_CONTENT_KINDS]
    news_reg = [a for a in regional_all if a.content_kind not in DEEP_CONTENT_KINDS]
    news_glob = [a for a in global_all if a.content_kind not in DEEP_CONTENT_KINDS]

    deep_reg_pool = _interleave_by_source(_cap_source(deep_reg))
    deep_glob_pool = _interleave_by_source(_cap_source(deep_glob))
    news_reg_pool = _interleave_by_source(_cap_source(news_reg))
    news_glob_pool = _interleave_by_source(_cap_source(news_glob))

    deep_reg_limit = max(1, round(deep_quota * (reg_quota / max(1, reg_quota + glob_quota))))
    deep_glob_limit = max(0, deep_quota - deep_reg_limit)
    sel_deep_reg = deep_reg_pool[:deep_reg_limit]
    sel_deep_glob = deep_glob_pool[:deep_glob_limit]
    deep_rem_reg = deep_reg_pool[len(sel_deep_reg):]
    deep_rem_glob = deep_glob_pool[len(sel_deep_glob):]

    deep_selected = sel_deep_reg + sel_deep_glob
    deep_spare = max(0, deep_quota - len(deep_selected))
    if deep_spare > 0 and deep_rem_reg:
        take = deep_rem_reg[:deep_spare]
        deep_selected.extend(take)
        deep_spare -= len(take)
    if deep_spare > 0 and deep_rem_glob:
        take = deep_rem_glob[:deep_spare]
        deep_selected.extend(take)
        deep_spare -= len(take)

    # Any unused deep slots spill over to secondary news so we don't waste candidate budget.
    effective_news_quota = news_quota + deep_spare
    news_reg_limit = max(0, round(effective_news_quota * (reg_quota / max(1, reg_quota + glob_quota))))
    news_glob_limit = max(0, effective_news_quota - news_reg_limit)
    sel_news_reg = news_reg_pool[:news_reg_limit]
    sel_news_glob = news_glob_pool[:news_glob_limit]
    news_rem_reg = news_reg_pool[len(sel_news_reg):]
    news_rem_glob = news_glob_pool[len(sel_news_glob):]

    news_selected = sel_news_reg + sel_news_glob
    news_spare = max(0, effective_news_quota - len(news_selected))
    if news_spare > 0 and news_rem_reg:
        take = news_rem_reg[:news_spare]
        news_selected.extend(take)
        news_spare -= len(take)
    if news_spare > 0 and news_rem_glob:
        take = news_rem_glob[:news_spare]
        news_selected.extend(take)

    return (deep_selected + news_selected)[:max_candidates]


def build_fallback_headlines_digest(articles: list[Article], config: dict) -> NewsDigest:
    """Build a clean headlines-only digest when every AI model is temporarily unavailable."""
    max_deep = int(config.get("max_deep_reads", 6))
    max_regional = int(config.get("max_regional", 4))
    max_global = int(config.get("max_global", 2))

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

    deep_pool = [(idx, a) for idx, a in enumerate(articles, start=1) if a.content_kind in DEEP_CONTENT_KINDS]
    used_deep = {idx for idx, _ in _pick(deep_pool, max_deep)}
    reg_pool = [(idx, a) for idx, a in enumerate(articles, start=1) if a.regional_hint and idx not in used_deep]
    glob_pool = [(idx, a) for idx, a in enumerate(articles, start=1) if not a.regional_hint and idx not in used_deep]

    items: list[DigestItem] = []
    for idx, art in _pick(deep_pool, max_deep):
        if art.content_kind == "opinion":
            stype = "column_opinion"
        elif INVESTIGATION_SIGNALS.search(f"{art.title} {art.snippet}"):
            stype = "investigation"
        else:
            stype = "deep_analysis"
        items.append(DigestItem(id=idx, category="deep_read", story_type=stype, summary_ar=""))
    for idx, _ in _pick(reg_pool, max_regional):
        items.append(DigestItem(id=idx, category="regional", summary_ar=""))
    for idx, _ in _pick(glob_pool, max_global):
        items.append(DigestItem(id=idx, category="global", summary_ar=""))

    return NewsDigest(
        headline_ar="⚠️ تعذّر التلخيص بالذكاء الاصطناعي مؤقتاً بسبب ضغط الخدمة — إليك أبرز العناوين والروابط:",
        items=items,
    )
