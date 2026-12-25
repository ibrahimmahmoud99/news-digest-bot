from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import feedparser
import requests
from pydantic import BaseModel, Field

import bot

BASE_DIR = Path(__file__).resolve().parent
STRATEGIC_CONFIG_PATH = BASE_DIR / "strategic_sources.json"
STRATEGIC_STATE_PATH = BASE_DIR / "state" / "strategic_seen.json"

log = logging.getLogger("strategic-weekly-bot")

ContentType = Literal[
    "research_report",
    "strategic_analysis",
    "policy_brief",
    "expert_commentary",
    "opinion",
]

CONTENT_TYPE_LABELS_AR: dict[str, str] = {
    "research_report": "ورقة بحثية / تقرير",
    "strategic_analysis": "تحليل استراتيجي",
    "policy_brief": "موجز سياسات",
    "expert_commentary": "تعليق خبير",
    "opinion": "مقال رأي",
}

DEFAULT_CONTENT_WEIGHTS: dict[str, int] = {
    "research_report": 100,
    "strategic_analysis": 95,
    "policy_brief": 80,
    "expert_commentary": 55,
    "opinion": 25,
}

_REPORT_RE = re.compile(
    r"(?:/reports?/|/research/|/papers?/|/studies/|/publications?/|special report|research paper|working paper|study:|report:|دراسة|تقرير|أوراق بحثية)",
    re.IGNORECASE,
)
_BRIEF_RE = re.compile(
    r"(?:/policy-brief|/briefs?/|/insight/|/memo/|policy brief|briefing|issue brief|تقدير موقف|موجز سياسات)",
    re.IGNORECASE,
)
_OPINION_RE = re.compile(
    r"(?:/opinion/|/op-ed/|/editorial/|/column/|opinion:|editorial:|op-ed|podcast|episode|review:|book review|رأي:|مقال رأي)",
    re.IGNORECASE,
)
_COMMENTARY_RE = re.compile(
    r"(?:/commentary/|/blog/|/q-a/|/interview/|commentary:|q&a|interview|تعليق|حوار)",
    re.IGNORECASE,
)
_ANALYSIS_RE = re.compile(
    r"(?:/analysis/|/articles?/|/essays?/|strategic|geopolitic|deterrence|doctrine|تحليل استراتيجي)",
    re.IGNORECASE,
)


@dataclass
class StrategicArticle:
    key: str
    title: str
    institution: str
    institution_ar: str
    perspective_note: str
    author: str
    link: str
    snippet: str
    published: datetime
    content_type: ContentType
    is_direct_link: bool
    regional_hint: bool = False
    priority_score: float = 0.0


class StrategicStudy(BaseModel):
    id: int = Field(description="Numeric ID of the selected study from the candidate list.")
    dossier_ar: str = Field(
        description="Country or strategic dossier in Arabic (e.g. 'مصر والاقتصاد الإقليمي', 'إيران والردع', 'غزة وإسرائيل', 'سوريا ولبنان', 'النظام الدولي والطاقة')."
    )
    content_type: ContentType = Field(
        description="Content type: research_report, strategic_analysis, policy_brief, expert_commentary, or opinion."
    )
    author_if_known: str = Field(
        default="",
        description="Author name ONLY if explicitly provided in the candidate metadata or snippet; empty string otherwise. NEVER invent a name.",
    )
    main_thesis_ar: str = Field(
        description=(
            "Core thesis/argument in clear Arabic (2 sentences max), attributed to the study/author "
            "(e.g. 'يرى التقرير أن...'), strictly grounded in the provided title and snippet."
        )
    )
    scenario_or_assessment_ar: str = Field(
        description=(
            "The strategic assessment, projection, or scenario proposed by the study (1-2 sentences in Arabic), "
            "attributed as the institution's assessment (not objective fact). If the snippet lacks an explicit scenario, state that briefly."
        )
    )
    perspective_framing_ar: str = Field(
        description="Ultra-brief 1-line Arabic note reminding the reader of the institution's perspective/lens."
    )


class ComparativeAngle(BaseModel):
    dossier_ar: str = Field(description="Shared strategic dossier or issue in Arabic.")
    comparison_ar: str = Field(
        description=(
            "Concise 2-3 sentence Arabic comparison contrasting how 2+ institutions with different perspectives "
            "frame the same issue, grounded strictly in the selected/candidate studies."
        )
    )
    study_ids: list[int] = Field(
        default_factory=list,
        description="Numeric IDs of the 2+ candidate studies being compared.",
    )


class StrategicDigest(BaseModel):
    big_picture_ar: str = Field(
        description="2-3 crisp Arabic sentences capturing the overarching strategic themes across this week's think-tank output."
    )
    comparative_angles: list[ComparativeAngle] = Field(
        default_factory=list,
        description="Up to 2 comparative readings contrasting different institutional perspectives on the same regional/global dossier.",
    )
    studies: list[StrategicStudy] = Field(
        description="5 to 7 highest-priority studies ordered by strategic depth and relevance (Research Reports & Strategic Analysis first)."
    )


def load_strategic_config() -> dict:
    return json.loads(STRATEGIC_CONFIG_PATH.read_text(encoding="utf-8"))


def load_strategic_seen(retention_days: int = 30) -> dict[str, dict[str, str]]:
    if not STRATEGIC_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STRATEGIC_STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.warning("state/strategic_seen.json was invalid JSON; starting fresh.")
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    pruned: dict[str, dict[str, str]] = {}
    for key, raw in data.items():
        if not isinstance(raw, dict):
            continue
        ts_str = str(raw.get("ts", ""))
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                pruned[key] = {
                    "ts": dt.isoformat(),
                    "title": str(raw.get("title", "")),
                    "institution": str(raw.get("institution", "")),
                }
        except ValueError:
            continue
    return pruned


def save_strategic_seen(seen: dict[str, dict[str, str]]) -> None:
    STRATEGIC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = STRATEGIC_STATE_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(seen, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STRATEGIC_STATE_PATH)


def extract_author(entry: dict) -> str:
    raw = entry.get("author") or ""
    if not raw:
        authors = entry.get("authors")
        if isinstance(authors, list):
            names = [str(a.get("name", "")).strip() for a in authors if isinstance(a, dict) and a.get("name")]
            raw = ", ".join(names[:2])
    cleaned = bot.clean_html(str(raw))
    # Reject internal CMS usernames (e.g. 'hschaub', 'admin', 'editor') with no spaces or proper capitalization.
    if not cleaned or re.fullmatch(r"[a-z0-9._-]+", cleaned):
        return ""
    if len(cleaned) > 80:
        cleaned = cleaned[:77].rstrip() + "..."
    return cleaned


def infer_content_type(
    title: str,
    link: str,
    categories: list[str],
    default_type: str = "strategic_analysis",
) -> ContentType:
    haystack = f"{link} {' '.join(categories)} {title}"
    if _OPINION_RE.search(haystack):
        return "opinion"
    if _REPORT_RE.search(haystack):
        return "research_report"
    if _BRIEF_RE.search(haystack):
        return "policy_brief"
    if _COMMENTARY_RE.search(haystack):
        return "expert_commentary"
    if _ANALYSIS_RE.search(haystack):
        return "strategic_analysis"
    if default_type in DEFAULT_CONTENT_WEIGHTS:
        return default_type  # type: ignore[return-value]
    return "strategic_analysis"


def score_strategic_article(
    art: StrategicArticle,
    *,
    weights: dict[str, int] | None = None,
    now: datetime | None = None,
    lookback_days: float = 10.0,
) -> float:
    w_map = weights or DEFAULT_CONTENT_WEIGHTS
    base = float(w_map.get(art.content_type, 55))
    score = base

    if art.regional_hint:
        score += 25.0
    if len(art.snippet) >= 120:
        score += 15.0
    elif art.snippet:
        score += 7.0
    if art.is_direct_link:
        score += 8.0
    if art.author:
        score += 5.0

    # Small recency tie-breaker (max 5 pts) — content depth & type priority dominate.
    ref_now = now or datetime.now(timezone.utc)
    age_days = max(0.0, (ref_now - art.published).total_seconds() / 86400.0)
    score += max(0.0, 5.0 * (1.0 - min(age_days, lookback_days) / max(1.0, lookback_days)))
    return round(score, 1)


def select_strategic_candidates(articles: list[StrategicArticle], config: dict) -> list[StrategicArticle]:
    weights = config.get("content_type_weights", DEFAULT_CONTENT_WEIGHTS)
    lookback_days = float(config.get("lookback_days", 10))
    max_per_source = int(config.get("max_per_source", 5))
    max_candidates = int(config.get("max_candidates_for_ai", 70))
    now = datetime.now(timezone.utc)

    for art in articles:
        if art.priority_score <= 0.0:
            art.priority_score = score_strategic_article(
                art,
                weights=weights,
                now=now,
                lookback_days=lookback_days,
            )

    # Sort by priority_score descending, cap per institution, then interleave round-robin across institutions
    # so all 15 perspectives (Western, Arab, Egyptian, Turkish, Israeli, European) appear evenly.
    ranked = sorted(articles, key=lambda a: (a.priority_score, a.published), reverse=True)
    buckets: dict[str, list[StrategicArticle]] = {}
    for art in ranked:
        lst = buckets.setdefault(art.institution, [])
        if len(lst) < max_per_source:
            lst.append(art)

    inst_order = sorted(
        buckets.keys(),
        key=lambda inst: (buckets[inst][0].regional_hint, buckets[inst][0].priority_score),
        reverse=True,
    )
    interleaved: list[StrategicArticle] = []
    round_idx = 0
    while len(interleaved) < max_candidates:
        added = False
        for inst in inst_order:
            if round_idx < len(buckets[inst]):
                interleaved.append(buckets[inst][round_idx])
                added = True
                if len(interleaved) >= max_candidates:
                    break
        if not added:
            break
        round_idx += 1
    return interleaved


@dataclass
class StrategicFetchResult:
    source_cfg: dict
    feed_url: str
    is_gnews: bool
    entries: list
    error: str | None = None


def _fetch_one_strategic_feed(source_cfg: dict, feed_url: str) -> StrategicFetchResult:
    is_gnews = "news.google.com" in urlparse(feed_url).netloc
    try:
        resp = bot._http_get_feed(feed_url, is_gnews)
    except requests.RequestException as exc:
        return StrategicFetchResult(source_cfg, feed_url, is_gnews, [], error=str(exc))
    parsed = feedparser.parse(resp.content)
    return StrategicFetchResult(source_cfg, feed_url, is_gnews, list(parsed.entries))


def fetch_strategic_articles(
    config: dict,
    seen: dict[str, dict[str, str]],
) -> tuple[list[StrategicArticle], dict[str, int]]:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=int(config.get("lookback_days", 10)))
    regional_re = bot.compile_regional_pattern(config.get("regional_keywords", []))
    max_snippet_chars = int(config.get("max_snippet_chars", 1200))

    tasks: list[tuple[dict, str]] = []
    for src in config.get("sources", []):
        for url in src.get("feeds", []):
            tasks.append((src, url))

    ordered: dict[int, StrategicFetchResult] = {}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(tasks)))) as pool:
        fmap = {pool.submit(_fetch_one_strategic_feed, src, url): i for i, (src, url) in enumerate(tasks)}
        for fut in as_completed(fmap):
            ordered[fmap[fut]] = fut.result()

    by_key: dict[str, StrategicArticle] = {}
    ok_feeds = 0
    failed_feeds = 0
    for i in range(len(tasks)):
        res = ordered[i]
        src = res.source_cfg
        inst_name = src["name"]
        if res.error is not None:
            log.warning("Failed strategic feed %s: %s", inst_name, res.error)
            failed_feeds += 1
            continue
        ok_feeds += 1
        for entry in res.entries:
            raw_title = bot.clean_html(entry.get("title", ""))
            link = (entry.get("link") or "").strip()
            if not raw_title or not link:
                continue
            if res.is_gnews:
                title, _ = bot.parse_google_news_title(raw_title, entry)
            else:
                title = raw_title
            published = bot.extract_published(entry)
            if published < cutoff:
                continue
            key = bot.title_key(title)
            if key in seen:
                continue

            snippet = bot.extract_snippet(entry, title, res.is_gnews, max_snippet_chars)
            author = "" if res.is_gnews else extract_author(entry)
            tags = [
                str(t.get("term", ""))
                for t in (entry.get("tags") or [])
                if isinstance(t, dict) and t.get("term")
            ]
            ctype = infer_content_type(
                title,
                link,
                tags,
                default_type=str(src.get("default_content_type", "strategic_analysis")),
            )
            haystack = f"{title} {snippet}"
            regional_hint = bool(regional_re and regional_re.search(haystack))

            cand = StrategicArticle(
                key=key,
                title=title,
                institution=inst_name,
                institution_ar=str(src.get("name_ar", inst_name)),
                perspective_note=str(src.get("perspective_note", "")),
                author=author,
                link=link,
                snippet=snippet,
                published=published,
                content_type=ctype,
                is_direct_link=not res.is_gnews,
                regional_hint=regional_hint,
            )
            existing = by_key.get(key)
            if existing is None or (cand.is_direct_link, len(cand.snippet)) > (existing.is_direct_link, len(existing.snippet)):
                by_key[key] = cand

    selected = select_strategic_candidates(list(by_key.values()), config)
    return selected, {"total_feeds": len(tasks), "ok_feeds": ok_feeds, "failed_feeds": failed_feeds}


def summarize_strategic_with_gemini(
    articles: list[StrategicArticle],
    config: dict,
) -> tuple[StrategicDigest, str, float]:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    max_studies = int(config.get("max_studies", 7))
    raw_models = [
        config.get("model", "gemini-3.5-flash-lite"),
        *config.get("fallback_models", ["gemini-3.6-flash", "gemini-4-hydrogen"]),
    ]
    models_to_try = list(dict.fromkeys(m for m in raw_models if m))
    timeout_s = int(config.get("gemini_timeout_s", bot.GEMINI_TIMEOUT_S))

    system_instruction = (
        "You are a senior strategic-studies editor preparing an Arabic Weekly Strategic Reading & Think-Tank Briefing.\n"
        "CRITICAL EDITORIAL RULES:\n"
        f"1. Select 5 to {max_studies} highest-value studies from the candidate list.\n"
        "2. CONTENT-TYPE PRIORITY (strictly prefer depth over opinion):\n"
        "   - Very High: `research_report` (Research Papers / Reports) and `strategic_analysis` (Strategic Analysis)\n"
        "   - High: `policy_brief` (Policy Briefs)\n"
        "   - Medium: `expert_commentary` (Expert Commentary)\n"
        "   - Selective ONLY: `opinion` (only if exceptionally consequential)\n"
        "3. CRITICAL PERSPECTIVE AWARENESS: Think tanks are NOT neutral truth-tellers; every institution has funding, geography, and political framing.\n"
        "   - NEVER present a think tank's conclusion as objective fact. Always attribute ('يرى التقرير...', 'تطرح الدراسة...', 'يقدّر المعهد...').\n"
        "   - Include a crisp 1-line `perspective_framing_ar` noting the institution's lens based on its provided `Lens` metadata.\n"
        "   - STRICT INSTITUTION DIVERSITY: NEVER pick more than 1 study per institution unless fewer than 5 distinct institutions have relevant studies. Represent a wide mix across Western, Arab, Egyptian, Turkish, Israeli, and European perspectives.\n"
        "4. COMPARATIVE READING (`comparative_angles`): Whenever 2+ candidates from DIFFERENT institutional perspectives address the same dossier (e.g. Iran, Gaza, Syria, Egypt, Gulf, global order), add up to 2 concise comparative entries contrasting how they frame the issue differently.\n"
        "5. STRICT GROUNDING: Base every thesis, scenario, and comparison ONLY on the provided titles, snippets, authors, and institutional lenses. NEVER invent authors, statistics, or scenarios not supported by the text. If `Author` is not given, leave `author_if_known` empty.\n"
        "6. Prioritize Middle East, Egypt, Levant, Gulf, Iran, Turkey, and major global geopolitical/economic shifts relevant to an Arab reader."
    )

    lines: list[str] = []
    for idx, art in enumerate(articles, start=1):
        date_s = art.published.strftime("%Y-%m-%d")
        auth_part = f" | Author: {art.author}" if art.author else ""
        block = (
            f"[{idx}] ({art.institution} | {date_s} | Type: {art.content_type} | Priority: {int(art.priority_score)}{auth_part})\n"
            f"    Lens: {art.perspective_note}\n"
            f"    Title: {art.title}"
        )
        if art.snippet:
            block += f"\n    Snippet: {art.snippet}"
        lines.append(block)

    prompt = (
        "Here are this week's candidate strategic studies, policy briefs, and analyses from 15 institutions. "
        "Curate, synthesize, and compare them according to your editorial rules:\n\n"
        + "\n\n".join(lines)
    )

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": StrategicDigest.model_json_schema(),
    }

    rounds = max(1, int(config.get("gemini_rounds", 3)))
    delays = [float(d) for d in config.get("gemini_round_delays_s", [20, 45])]
    total_budget_s = float(config.get("gemini_total_budget_s", 360))
    attempts = [(rnd, m) for rnd in range(1, rounds + 1) for m in models_to_try]
    t_all = time.monotonic()
    last_exc: Exception | None = None

    for i, (rnd, model) in enumerate(attempts):
        if rnd > 1 and model == models_to_try[0]:
            time.sleep(delays[min(rnd - 2, len(delays) - 1)])
        remaining = total_budget_s - (time.monotonic() - t_all)
        if remaining < 5:
            break
        has_next = i + 1 < len(attempts)
        t_m = time.monotonic()
        body = {
            "model": model,
            "system_instruction": system_instruction,
            "input": prompt,
            "store": False,
            "response_format": response_format,
        }
        try:
            resp = requests.post(bot.INTERACTIONS_URL, headers=headers, json=body, timeout=min(timeout_s, remaining))
            elapsed = time.monotonic() - t_m
        except requests.RequestException as exc:
            last_exc = bot.TransientGeminiError(f"{model} failed: {exc}")
            if has_next:
                time.sleep(1.5)
                continue
            raise last_exc from exc

        if not resp.ok:
            retryable = resp.status_code in {408, 429, 500, 502, 503, 504}
            err_cls = bot.TransientGeminiError if retryable else RuntimeError
            last_exc = err_cls(f"{model} HTTP {resp.status_code}: {resp.text[:250]}")
            if has_next and retryable:
                time.sleep(1.5)
                continue
            raise last_exc

        raw_text = bot._extract_gemini_output_text(resp.json())
        if not raw_text:
            last_exc = bot.TransientGeminiError(f"{model} returned empty output.")
            if has_next:
                time.sleep(1.5)
                continue
            raise last_exc

        digest = StrategicDigest.model_validate_json(raw_text)
        log.info("Strategic brief generated via %s in %.1fs (round %d).", model, elapsed, rnd)
        return digest, model, elapsed

    assert last_exc is not None
    raise last_exc


def format_strategic_messages(
    digest: StrategicDigest,
    articles: list[StrategicArticle],
    tz_offset_hours: int = 3,
) -> tuple[list[tuple[str, list[StrategicArticle]]], list[StrategicArticle]]:
    tz = timezone(timedelta(hours=tz_offset_hours))
    date_str = datetime.now(tz).strftime("%Y-%m-%d")

    header = (
        f"🧭 <b>النشرة الأسبوعية للدراسات والقراءة الاستراتيجية</b>\n"
        f"📅 {html.escape(date_str)} · قراءة مقارنة لمراكز الأبحاث والدوريات الدولية\n\n"
        f"<i>{html.escape(digest.big_picture_ar.strip())}</i>\n\n"
        f"⚠️ <i>تنويه تحريري: مراكز الأبحاث ليست محايدة بالضرورة؛ تُقرأ استنتاجاتها ضمن منظورها المؤسسي وتُقارن ببعضها لا كحقائق مطلقة.</i>"
    )

    sections: list[tuple[str, list[StrategicArticle]]] = [(header, [])]

    if digest.comparative_angles:
        sections.append(("━━━━━━━━━━━━━━━\n⚖️ <b>مقارنة الزوايا وتباين التقديرات</b>", []))
        for angle in digest.comparative_angles[:2]:
            doss = html.escape(angle.dossier_ar.strip())
            comp = html.escape(angle.comparison_ar.strip())
            sections.append((f"🔸 <b>{doss}</b>\n{comp}", []))

    selected_articles: list[StrategicArticle] = []
    used_ids: set[int] = set()
    inst_counts: dict[str, int] = {}
    study_blocks: list[tuple[str, list[StrategicArticle]]] = []

    for study in digest.studies:
        if study.id in used_ids or not (1 <= study.id <= len(articles)):
            continue
        art = articles[study.id - 1]
        if inst_counts.get(art.institution, 0) >= 2:
            continue
        used_ids.add(study.id)
        inst_counts[art.institution] = inst_counts.get(art.institution, 0) + 1
        selected_articles.append(art)

        num = len(selected_articles)
        safe_title = html.escape(art.title)
        inst_display = (
            art.institution_ar
            if art.institution.lower() in art.institution_ar.lower()
            else f"{art.institution_ar} ({art.institution})"
        )
        safe_inst = html.escape(inst_display)
        author_text = (art.author or study.author_if_known or "").strip()
        safe_author = html.escape(author_text) if author_text else "غير مذكور في الخلاصة"
        pub_date = art.published.strftime("%Y-%m-%d")
        safe_dossier = html.escape(study.dossier_ar.strip())
        type_label = CONTENT_TYPE_LABELS_AR.get(study.content_type, study.content_type)
        safe_thesis = html.escape(study.main_thesis_ar.strip())
        safe_scenario = html.escape(study.scenario_or_assessment_ar.strip())
        safe_lens = html.escape(study.perspective_framing_ar.strip())
        safe_link = html.escape(art.link, quote=True)

        block_lines = [
            f"<b>{num}. {safe_title}</b>",
            f"🏛 <b>المؤسسة:</b> {safe_inst}",
            f"✍️ <b>الكاتب:</b> {safe_author} · 📅 {pub_date}",
            f"📂 <b>الملف:</b> {safe_dossier} · 🏷 <b>[{type_label}]</b>",
            f"💡 <b>الفكرة الرئيسية:</b> {safe_thesis}",
            f"🔭 <b>التقدير / السيناريو:</b> {safe_scenario}",
        ]
        if safe_lens:
            block_lines.append(f"🧭 <b>المنظور المؤسسي:</b> <i>{safe_lens}</i>")
        block_lines.append(f"🔗 <a href=\"{safe_link}\">اقرأ الدراسة الأصلية</a>")
        study_blocks.append(("\n".join(block_lines), [art]))

    if study_blocks:
        sections.append(("━━━━━━━━━━━━━━━\n📚 <b>أبرز الدراسات والتقارير الاستراتيجية</b>", []))
        sections.extend(study_blocks)

    chunks: list[tuple[str, list[StrategicArticle]]] = []
    current_text = ""
    current_articles: list[StrategicArticle] = []
    for part, arts in sections:
        candidate = f"{current_text}\n\n{part}" if current_text else part
        if len(candidate) <= bot.TELEGRAM_MAX_LEN:
            current_text = candidate
            current_articles.extend(arts)
        else:
            if current_text:
                chunks.append((current_text, current_articles))
            current_text = part[:bot.TELEGRAM_MAX_LEN - 3] + "..." if len(part) > bot.TELEGRAM_MAX_LEN else part
            current_articles = list(arts)
    if current_text:
        chunks.append((current_text, current_articles))

    return chunks, selected_articles


def send_strategic_chunks(
    chunks: list[tuple[str, list[StrategicArticle]]],
    seen: dict[str, dict[str, str]],
) -> tuple[int, int]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    total_parts = len(chunks)
    sent_parts = 0
    saved = 0
    for idx, (text, chunk_articles) in enumerate(chunks, start=1):
        bot._post_telegram_message(url, chat_id, text, idx, total_parts)
        sent_parts += 1
        if chunk_articles:
            now_iso = datetime.now(timezone.utc).isoformat()
            for art in chunk_articles:
                seen[art.key] = {
                    "ts": now_iso,
                    "title": art.title,
                    "institution": art.institution,
                }
            save_strategic_seen(seen)
            saved += len(chunk_articles)
    return sent_parts, saved


def main() -> int:
    parser = argparse.ArgumentParser(description="Weekly Strategic Studies & Think-Tank Briefing.")
    parser.add_argument("--dry-run", action="store_true", help="Print output without sending to Telegram or saving state.")
    parser.add_argument("--fetch-only", action="store_true", help="Only fetch and list candidate studies.")
    args = parser.parse_args()

    t0 = time.monotonic()
    bot.load_dotenv_if_present()
    config = load_strategic_config()
    seen = load_strategic_seen(int(config.get("seen_retention_days", 30)))

    articles, fstats = fetch_strategic_articles(config, seen)
    log.info(
        "Collected %d strategic candidates (%d/%d feeds OK, failed=%d).",
        len(articles),
        fstats["ok_feeds"],
        fstats["total_feeds"],
        fstats["failed_feeds"],
    )

    if args.fetch_only:
        for idx, art in enumerate(articles, start=1):
            print(f"[{idx:02d}] [{art.content_type:18s}] [P={int(art.priority_score):3d}] ({art.institution}) {art.title}")
        return 0

    if not articles:
        log.info("No new strategic studies found.")
        return 0

    digest, used_model, gemini_s = summarize_strategic_with_gemini(articles, config)
    chunks, selected = format_strategic_messages(
        digest,
        articles,
        int(config.get("timezone_offset_hours", 3)),
    )
    if not selected:
        log.info("No studies selected; nothing to send.")
        return 0

    if args.dry_run:
        for idx, (msg, arts) in enumerate(chunks, start=1):
            print(f"\n===== STRATEGIC MESSAGE {idx}/{len(chunks)} ({len(arts)} studies) =====\n")
            print(msg)
    else:
        sent_parts, saved = send_strategic_chunks(chunks, seen)
        log.info("Sent %d/%d strategic chunks, saved %d studies to state/strategic_seen.json.", sent_parts, len(chunks), saved)

    summary_md = (
        "## 🧭 ملخص النشرة الأسبوعية للدراسات الاستراتيجية\n\n"
        f"- **الوضع:** `{'dry-run' if args.dry_run else 'live'}`\n"
        f"- **المصادر المستجيبة:** **{fstats['ok_feeds']} / {fstats['total_feeds']}**\n"
        f"- **الدراسات المرشحة ← المختارة:** **{len(articles)}** ← **{len(selected)}**\n"
        f"- **نموذج Gemini:** `{used_model}` (`{gemini_s:.1f}s` · إجمالي `{time.monotonic() - t0:.1f}s`)\n"
    )
    bot.write_github_step_summary(summary_md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
