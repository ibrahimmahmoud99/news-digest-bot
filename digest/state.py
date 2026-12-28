from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from digest.models import (
    Article,
    CONFIG_PATH,
    DigestReview,
    ENV_PATH,
    FEED_HEALTH_PATH,
    FetchStats,
    RUN_HISTORY_PATH,
    SOURCE_METRICS_PATH,
    STATE_PATH,
)

log = logging.getLogger("news-digest-bot")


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
