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
        "investigation": "🕵️ تحقيق استقصائي",
        "deep_analysis": "📖 تقرير مطول / تحليل",
        "column_opinion": "✍️ مقال رأي / عمود",
        "follow_up": "🔄 متابعة",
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
    deep_read_items: list[tuple[DigestItem, Article]] = []
    regional_items: list[tuple[DigestItem, Article]] = []
    global_items: list[tuple[DigestItem, Article]] = []

    for item, art in valid_items:
        if has_valid_top and item.id == top_id:
            top_story_item = (item, art)
        elif item.category == "deep_read":
            deep_read_items.append((item, art))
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
        safe_author = html.escape(art.author.strip()) if art.author else ""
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
        if safe_author:
            meta_parts.append(f"✍️ <i>{safe_author}</i>")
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

    news_sections: list[tuple[str, list[Article]]] = []
    deep_sections: list[tuple[str, list[Article]]] = []

    top_is_deep = top_story_item is not None and top_story_item[0].category == "deep_read"
    has_news_content = bool(regional_items or global_items or (top_story_item is not None and not top_is_deep))
    has_deep_content = bool(deep_read_items or top_is_deep)

    if has_news_content:
        news_sections.append((header, []))
        if top_story_item is not None and not top_is_deep:
            news_sections.append(("━━━━━━━━━━━━━━━\n🔥 <b>الخبر الأهم</b>", []))
            news_sections.append(_render_block(None, top_story_item[0], top_story_item[1], include_why=True))

        has_watch_files = any(item.watch_file.strip() for item, _ in regional_items)

        if regional_items:
            news_sections.append(("━━━━━━━━━━━━━━━\n🌍 <b>أخبار إقليمية (الشرق الأوسط والعالم العربي)</b>", []))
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
                    news_sections.append((f"📌 <b>{html.escape(name)}</b>", []))
                    for num, (item, art) in enumerate(_sort_by_importance(grouped[name]), start=1):
                        news_sections.append(_render_block(num, item, art))

                if unmatched:
                    news_sections.append(("📌 <b>أخبار إقليمية أخرى</b>", []))
                    for num, (item, art) in enumerate(_sort_by_importance(unmatched), start=1):
                        news_sections.append(_render_block(num, item, art))
            else:
                for num, (item, art) in enumerate(_sort_by_importance(regional_items), start=1):
                    news_sections.append(_render_block(num, item, art))

        if global_items:
            news_sections.append(("━━━━━━━━━━━━━━━\n🌐 <b>أخبار عالمية</b>", []))
            for num, (item, art) in enumerate(_sort_by_importance(global_items), start=1):
                news_sections.append(_render_block(num, item, art))

    if has_deep_content:
        deep_header_parts = [
            "📖 <b>مختارات التقارير المطولة والمقالات</b>",
            f"🕒 {html.escape(date_str)} (UTC{tz_offset_hours:+d})",
        ]
        if not has_news_content:
            deep_header_parts.append("")
            deep_header_parts.append(f"<i>{html.escape(digest.headline_ar.strip())}</i>")
        deep_sections.append(("\n".join(deep_header_parts), []))
        if top_is_deep and top_story_item is not None:
            deep_sections.append(("━━━━━━━━━━━━━━━\n🔥 <b>الخبر الأهم</b>", []))
            deep_sections.append(_render_block(None, top_story_item[0], top_story_item[1], include_why=True))
        if deep_read_items:
            deep_sections.append(("━━━━━━━━━━━━━━━\n📚 <b>أبرز التحقيقات والمقالات</b>", []))
            for num, (item, art) in enumerate(_sort_by_importance(deep_read_items), start=1):
                deep_sections.append(_render_block(num, item, art))

    def _pack_chunks(section_list: list[tuple[str, list[Article]]]) -> list[tuple[str, list[Article]]]:
        packed: list[tuple[str, list[Article]]] = []
        current_text = ""
        current_articles: list[Article] = []
        for part, arts_in_part in section_list:
            candidate = f"{current_text}\n\n{part}" if current_text else part
            if len(candidate) <= TELEGRAM_MAX_LEN:
                current_text = candidate
                if arts_in_part:
                    current_articles.extend(arts_in_part)
            else:
                if current_text:
                    packed.append((current_text, current_articles))
                # If a single block exceeds the limit, strip HTML tags before truncating
                # so Telegram never receives a broken tag.
                if len(part) > TELEGRAM_MAX_LEN:
                    plain = html.escape(clean_html(part))
                    current_text = plain[:TELEGRAM_MAX_LEN - 3].rstrip() + "..."
                else:
                    current_text = part
                current_articles = list(arts_in_part)
        if current_text:
            packed.append((current_text, current_articles))
        return packed

    chunks = _pack_chunks(news_sections) + _pack_chunks(deep_sections)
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
