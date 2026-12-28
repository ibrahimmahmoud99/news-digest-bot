from __future__ import annotations

import html
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import requests

from digest.models import Article, NewsDigest
from digest.state import clean_html, save_seen

log = logging.getLogger("news-digest-bot")

TELEGRAM_MAX_LEN = 3900


def format_digest_messages(
    digest: NewsDigest,
    articles: list[Article],
    tz_offset_hours: int,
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

    header = (
        f"📰 <b>{period} — أهم التقارير</b>\n"
        f"🕒 {html.escape(date_str)} (UTC{tz_offset_hours:+d})\n\n"
        f"<i>{html.escape(digest.headline_ar.strip())}</i>"
    )

    regional_blocks: list[tuple[str, Article]] = []
    global_blocks: list[tuple[str, Article]] = []
    used_ids: set[int] = set()
    selected_articles: list[Article] = []

    reg_num = 1
    glob_num = 1

    for item in digest.items:
        if item.id in used_ids or not (1 <= item.id <= len(articles)):
            continue
        used_ids.add(item.id)
        art = articles[item.id - 1]
        selected_articles.append(art)

        if item.category == "regional":
            num = reg_num
            reg_num += 1
        else:
            num = glob_num
            glob_num += 1

        safe_title = html.escape(art.title)
        safe_source = html.escape(art.source)
        safe_summary = html.escape(item.summary_ar.strip())
        safe_link = html.escape(art.link, quote=True)

        block_lines = [
            f"<b>{num}. {safe_title}</b>",
            f"🏷 <i>{safe_source}</i>",
        ]
        if safe_summary:
            block_lines.append(safe_summary)
        block_lines.append(f"🔗 <a href=\"{safe_link}\">اقرأ التقرير</a>")
        block = "\n".join(block_lines)

        if item.category == "regional":
            regional_blocks.append((block, art))
        else:
            global_blocks.append((block, art))

    sections: list[tuple[str, Article | None]] = [(header, None)]
    if regional_blocks:
        sections.append(("━━━━━━━━━━━━━━━\n🌍 <b>أخبار إقليمية (الشرق الأوسط والعالم العربي)</b>", None))
        sections.extend(regional_blocks)
    if global_blocks:
        sections.append(("━━━━━━━━━━━━━━━\n🌐 <b>أخبار عالمية</b>", None))
        sections.extend(global_blocks)

    chunks: list[tuple[str, list[Article]]] = []
    current_text = ""
    current_articles: list[Article] = []
    for part, art in sections:
        candidate = f"{current_text}\n\n{part}" if current_text else part
        if len(candidate) <= TELEGRAM_MAX_LEN:
            current_text = candidate
            if art is not None:
                current_articles.append(art)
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
            current_articles = [art] if art is not None else []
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
