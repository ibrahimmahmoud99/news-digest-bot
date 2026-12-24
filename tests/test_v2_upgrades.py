from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import bot


def _art(
    idx: int,
    *,
    source: str = "WSJ",
    snippet: str = "Detailed summary text",
    direct: bool = True,
    regional: bool = True,
    minutes_ago: int = 10,
) -> bot.Article:
    title = f"Story {idx} from {source}"
    return bot.Article(
        key=bot.title_key(title),
        title=title,
        source=source,
        link=f"https://example.com/{idx}",
        snippet=snippet,
        published=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        is_direct_link=direct,
        regional_hint=regional,
    )


class V2UpgradesTest(unittest.TestCase):
    def test_extract_snippet_falls_back_to_content_encoded(self) -> None:
        entry = {
            "summary": "",
            "content": [{"value": "<p>Full <b>RSS</b> content paragraph.</p>"}],
        }
        snippet = bot.extract_snippet(entry, "Some Title", is_gnews=False, max_snippet_chars=200)
        self.assertEqual(snippet, "Full RSS content paragraph.")

    def test_extract_snippet_strips_google_news_title_echo(self) -> None:
        entry = {"summary": "<a href='x'>Egypt signs energy deal</a> - Reuters"}
        snippet = bot.extract_snippet(entry, "Egypt signs energy deal", is_gnews=True)
        self.assertEqual(snippet, "")

    def test_select_balanced_candidates_prefers_snippet_direct_articles_per_source(self) -> None:
        # 5 newer snippet-less Google News stubs + 3 slightly older direct RSS articles with snippets
        gnews_stubs = [
            _art(i, source="WSJ", snippet="", direct=False, regional=False, minutes_ago=i)
            for i in range(5)
        ]
        direct_rich = [
            _art(10 + i, source="WSJ", snippet="Rich WSJ snippet", direct=True, regional=False, minutes_ago=60 + i)
            for i in range(3)
        ]
        cfg = {
            "max_per_source": 4,
            "max_candidates_for_ai": 20,
            "max_regional_candidates": 10,
            "max_global_candidates": 10,
        }
        selected = bot.select_balanced_candidates(gnews_stubs + direct_rich, cfg)
        self.assertEqual(len(selected), 4)
        self.assertEqual(sum(1 for a in selected if a.snippet), 3)
        self.assertEqual(sum(1 for a in selected if a.is_direct_link), 3)

    def test_format_digest_renders_quick_take_top_story_and_tags(self) -> None:
        arts = [
            _art(1, source="Al-Monitor", regional=True),
            _art(2, source="BBC", regional=True),
            _art(3, source="Financial Times", regional=False),
        ]
        digest = bot.NewsDigest(
            headline_ar="تطورات دبلوماسية واقتصادية بارزة اليوم",
            quick_take_ar=[
                "مباحثات إقليمية جديدة في القاهرة",
                "تحرك اقتصادي مؤثر في الأسواق",
                "تصعيد دبلوماسي دولي",
            ],
            top_story_id=1,
            items=[
                bot.DigestItem(
                    id=1,
                    category="regional",
                    tag_ar="مصر",
                    summary_ar="ملخص الخبر الأهم في النشرة.",
                    why_it_matters_ar="يعكس تحولاً مهماً في الملف الإقليمي.",
                ),
                bot.DigestItem(
                    id=2,
                    category="regional",
                    tag_ar="المشرق",
                    summary_ar="ملخص خبر إقليمي آخر.",
                ),
                bot.DigestItem(
                    id=3,
                    category="global",
                    tag_ar="اقتصاد",
                    summary_ar="ملخص خبر عالمي.",
                ),
            ],
        )

        chunks, selected = bot.format_digest_messages(digest, arts, tz_offset_hours=3)
        self.assertEqual(len(selected), 3)
        full_text = "\n".join(text for text, _ in chunks)

        self.assertIn("⚡ <b>في 15 ثانية:</b>", full_text)
        self.assertIn("• مباحثات إقليمية جديدة في القاهرة", full_text)
        self.assertIn("🔥 <b>الخبر الأهم</b>", full_text)
        self.assertIn("💡 <b>لماذا يهم؟</b> يعكس تحولاً مهماً في الملف الإقليمي.", full_text)
        self.assertIn("🏷 <i>Al-Monitor</i> · <b>[مصر]</b>", full_text)
        self.assertIn("🏷 <i>BBC</i> · <b>[المشرق]</b>", full_text)
        self.assertIn("🏷 <i>Financial Times</i> · <b>[اقتصاد]</b>", full_text)
        # Top story should not be duplicated in the regional numbered list.
        self.assertEqual(full_text.count("Story 1 from Al-Monitor"), 1)
        self.assertIn("<b>1. Story 2 from BBC</b>", full_text)

    def test_feed_health_tracking_and_admin_alerts(self) -> None:
        health: dict[str, dict] = {}
        stats_fail = bot.FetchStats(
            total_feeds=2,
            ok_feeds=1,
            failed_feeds=["Broken (RSS)"],
            empty_feeds=[],
            elapsed_s=1.0,
            feed_outcomes={
                "https://ok.example/rss": ("OK (RSS)", "ok", ""),
                "https://bad.example/rss": ("Broken (RSS)", "failed", "HTTP 500"),
            },
        )
        for _ in range(3):
            health = bot.update_feed_health(health, stats_fail, now_iso="2026-12-24T12:00:00+00:00")

        unhealthy = bot.get_unhealthy_feeds(health, threshold=3)
        self.assertEqual(len(unhealthy), 1)
        self.assertEqual(unhealthy[0]["label"], "Broken (RSS)")
        self.assertEqual(unhealthy[0]["consecutive_failures"], 3)

        alert = bot.format_admin_alert("degraded-headlines-only", unhealthy, threshold=3)
        assert alert is not None
        self.assertIn("degraded-headlines-only", alert)
        self.assertIn("Broken (RSS)", alert)

        # Persist and reload feed health
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "feed_health.json"
            with mock.patch.object(bot, "FEED_HEALTH_PATH", tmp_path):
                bot.save_feed_health(health)
                reloaded = bot.load_feed_health()
        self.assertEqual(reloaded["https://bad.example/rss"]["consecutive_failures"], 3)

        # Recovery resets counter to 0 and clears alert
        stats_ok = bot.FetchStats(
            total_feeds=2,
            ok_feeds=2,
            failed_feeds=[],
            empty_feeds=[],
            elapsed_s=1.0,
            feed_outcomes={
                "https://ok.example/rss": ("OK (RSS)", "ok", ""),
                "https://bad.example/rss": ("Broken (RSS)", "ok", ""),
            },
        )
        recovered = bot.update_feed_health(health, stats_ok, now_iso="2026-12-24T18:00:00+00:00")
        self.assertEqual(bot.get_unhealthy_feeds(recovered, threshold=3), [])
        self.assertIsNone(bot.format_admin_alert("ok", [], threshold=3))

    def test_send_admin_alert_noop_without_env_and_nonfatal_on_error(self) -> None:
        with mock.patch.dict(os.environ, {"ADMIN_CHAT_ID": "", "TELEGRAM_BOT_TOKEN": "tok"}, clear=False):
            self.assertFalse(bot.send_admin_alert("test"))

        with (
            mock.patch.dict(os.environ, {"ADMIN_CHAT_ID": "999", "TELEGRAM_BOT_TOKEN": "tok"}, clear=False),
            mock.patch.object(bot, "_post_telegram_message", side_effect=RuntimeError("boom")),
        ):
            self.assertFalse(bot.send_admin_alert("test"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
