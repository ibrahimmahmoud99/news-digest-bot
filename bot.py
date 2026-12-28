from __future__ import annotations

import argparse
import logging
import sys
import time

from digest.fetch import fetch_articles
from digest.gemini_client import summarize_with_gemini
from digest.models import TransientGeminiError
from digest.scoring import build_fallback_headlines_digest
from digest.state import get_recent_sent_titles, load_config, load_dotenv_if_present, load_seen, save_seen
from digest.telegram import format_digest_messages, send_telegram_chunks

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("news-digest-bot")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch, summarize, and send a bilingual news digest to Telegram.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run Gemini summarization and print output without sending to Telegram or saving state.",
    )
    parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="Only fetch and list candidate articles (no Gemini or Telegram calls).",
    )
    args = parser.parse_args()

    t_start = time.monotonic()
    load_dotenv_if_present()
    config = load_config()
    seen = load_seen(int(config.get("seen_retention_days", 7)))

    articles, fetch_stats = fetch_articles(config, seen)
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

    if args.fetch_only:
        for idx, art in enumerate(articles, start=1):
            tag = "REG" if art.regional_hint else "GLB"
            print(f"[{idx:02d}] [{tag}] ({art.source}) {art.title}")
            if art.snippet:
                print(f"     {art.snippet[:140]}...")
        return 0

    if not articles:
        log.info("No new articles found; nothing to send.")
        if not args.dry_run:
            save_seen(seen)
        return 0

    recent_titles = get_recent_sent_titles(
        seen,
        hours=int(config.get("recent_dedup_hours", 36)),
        limit=int(config.get("recent_dedup_limit", 20)),
    )

    run_status = "ok"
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

    chunks, selected = format_digest_messages(
        digest,
        articles,
        int(config.get("timezone_offset_hours", 3)),
    )

    if not selected:
        log.info("Gemini (%s) selected 0 articles; nothing to send.", used_model)
        return 0

    if args.dry_run:
        for idx, (msg, chunk_articles) in enumerate(chunks, start=1):
            print(f"\n===== MESSAGE {idx}/{len(chunks)} ({len(chunk_articles)} articles) =====\n")
            print(msg)
    else:
        sent_parts, saved_articles = send_telegram_chunks(chunks, seen)
        log.info(
            "Completed Telegram delivery: %d/%d chunks sent, %d articles saved to state/seen.json.",
            sent_parts,
            len(chunks),
            saved_articles,
        )

    log.info(
        "RUN SUMMARY | status=%s | mode=%s | feeds=%d/%d | failed=%d | empty=%d | candidates=%d | selected=%d | model=%s | fetch=%.1fs | gemini=%.1fs | total=%.1fs",
        run_status,
        "dry-run" if args.dry_run else "live",
        fetch_stats.ok_feeds,
        fetch_stats.total_feeds,
        len(fetch_stats.failed_feeds),
        len(fetch_stats.empty_feeds),
        len(articles),
        len(selected),
        used_model,
        fetch_stats.elapsed_s,
        gemini_elapsed,
        time.monotonic() - t_start,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
