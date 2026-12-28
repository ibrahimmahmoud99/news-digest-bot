from __future__ import annotations

import re

from digest.models import Article, DigestItem, NewsDigest


def compile_regional_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    cleaned = [kw.strip() for kw in keywords if kw and kw.strip()]
    if not cleaned:
        return None
    # Sort longest-first so multi-word phrases like "middle east" match cleanly.
    cleaned.sort(key=len, reverse=True)
    pattern = r"\b(?:" + "|".join(re.escape(kw) for kw in cleaned) + r")\b"
    return re.compile(pattern, re.IGNORECASE)


def select_balanced_candidates(articles: list[Article], config: dict) -> list[Article]:
    max_per_source = int(config.get("max_per_source", 8))
    max_candidates = int(config.get("max_candidates_for_ai", 140))
    reg_quota = int(config.get("max_regional_candidates", 90))
    glob_quota = int(config.get("max_global_candidates", 50))

    regional_all = sorted((a for a in articles if a.regional_hint), key=lambda a: a.published, reverse=True)
    global_all = sorted((a for a in articles if not a.regional_hint), key=lambda a: a.published, reverse=True)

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

    reg_pool = _cap_source(regional_all)
    glob_pool = _cap_source(global_all)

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
