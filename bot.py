from __future__ import annotations

import argparse
import json
import logging
import sys
import time

import requests

from digest.fetch import (
    GNEWS_MAX_CONCURRENT,
    GNEWS_RETRY_DELAY_S,
    GNEWS_SPACING_S,
    HTTP_HEADERS,
    SOURCE_ALIASES,
    _fetch_single_feed,
    _http_get_feed,
    extract_author,
    extract_published,
    extract_snippet,
    fetch_articles,
    infer_content_kind,
    normalize_source_name,
    parse_google_news_title,
)
from digest.gemini_client import (
    GEMINI_TIMEOUT_S,
    INTERACTIONS_URL,
    _extract_gemini_output_text,
    review_digest_with_ai,
    summarize_with_gemini,
)
from digest.models import (
    Article,
    BASE_DIR,
    CONFIG_PATH,
    ContentKind,
    DigestItem,
    DigestReview,
    ENV_PATH,
    FEED_HEALTH_PATH,
    FetchResult,
    FetchStats,
    NewsDigest,
    RUN_HISTORY_PATH,
    SOURCE_METRICS_PATH,
    STATE_PATH,
    TransientGeminiError,
)
from digest.scoring import (
    BACKGROUND_EXPLAINER_PATTERN,
    DEEP_CONTENT_KINDS,
    DEEP_CONTENT_PATTERN,
    HIGH_IMPACT_PATTERN,
    INVESTIGATION_SIGNALS,
    LOW_QUALITY_PATTERN,
    TIER_1_SOURCES,
    build_fallback_headlines_digest,
    compile_regional_pattern,
    compile_watch_file_patterns,
    compute_article_score,
    matches_priority_author,
    select_balanced_candidates,
)
from digest.state import (
    build_run_record,
    clean_html,
    get_recent_sent_titles,
    get_unhealthy_feeds,
    load_config,
    load_dotenv_if_present,
    load_feed_health,
    load_run_history,
    load_seen,
    load_source_metrics,
    normalize_title,
    render_github_step_summary,
    save_feed_health,
    save_run_history,
    save_seen,
    save_source_metrics,
    title_key,
    update_feed_health,
    update_source_metrics,
    write_github_step_summary,
)
from digest.telegram import (
    TELEGRAM_MAX_LEN,
    _post_telegram_message,
    format_digest_messages,
    send_telegram_chunks,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("news-digest-bot")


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
            kind_str = art.content_kind.upper()
            auth_str = f" | By: {art.author}" if art.author else ""
            wf_str = f" [WF: {', '.join(art.watch_files)}]" if art.watch_files else ""
            print(f"[{idx:02d}] [{kind_str:8s}] [{tag}] [S={int(round(art.quality_score)):2d}]{wf_str} ({art.source}{auth_str}) {art.title}")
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
