from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import bot


def _art(
    idx: int,
    *,
    title: str,
    source: str,
    snippet: str = "",
    link: str = "",
    direct: bool = True,
    regional: bool = True,
    watch_files: tuple[str, ...] = (),
    hours_ago: float = 1.0,
) -> bot.Article:
    return bot.Article(
        key=bot.title_key(title),
        title=title,
        source=source,
        link=link or f"https://example.com/article-{idx}",
        snippet=snippet,
        published=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        is_direct_link=direct,
        regional_hint=regional,
        watch_files=watch_files,
    )


class NewsScoringAndEventMergeTest(unittest.TestCase):
    def test_high_impact_substantive_report_outranks_newer_live_blog_blurb(self) -> None:
        now = datetime.now(timezone.utc)
        substantive = _art(
            1,
            title="Egypt central bank and IMF reach $3 billion currency agreement",
            source="Reuters",
            snippet="A detailed report explaining the new monetary policy framework, inflation targets, and investment commitments between Cairo and the IMF.",
            direct=True,
            watch_files=("مصر: سياسة واقتصاد",),
            hours_ago=6.0,
        )
        live_blog = _art(
            2,
            title="In photos: Local street festival opens",
            source="Middle East Eye",
            snippet="Short note",
            link="https://www.middleeasteye.net/live-blog/live-blog-update/photo-note",
            direct=True,
            watch_files=(),
            hours_ago=0.1,
        )
        s_high = bot.compute_article_score(substantive, now=now)
        s_low = bot.compute_article_score(live_blog, now=now)
        self.assertGreater(s_high, s_low + 25.0)

    def test_importance_score_orders_items_within_section(self) -> None:
        arts = [
            _art(1, title="Minor diplomatic note", source="BBC", regional=False),
            _art(2, title="Major global trade tariff treaty signed", source="Financial Times", regional=False),
        ]
        digest = bot.NewsDigest(
            headline_ar="نشرة تجريبية",
            items=[
                bot.DigestItem(id=1, category="global", importance_score=4, summary_ar="خبر عادي"),
                bot.DigestItem(id=2, category="global", importance_score=9, summary_ar="خبر عالي الأهمية"),
            ],
        )
        chunks, _ = bot.format_digest_messages(digest, arts, tz_offset_hours=3)
        text = chunks[0][0]
        self.assertLess(
            text.index("Major global trade tariff treaty signed"),
            text.index("Minor diplomatic note"),
        )

    def test_strict_event_merge_renders_additions_links_and_marks_all_as_seen(self) -> None:
        arts = [
            _art(1, title="Egypt and Turkey ministers meet in Cairo on trade and Gaza", source="Al-Monitor", regional=True),
            _art(2, title="Cairo hosts Turkish delegation for strategic talks", source="Reuters", regional=True),
            _art(3, title="Egypt-Turkey meeting focuses on Red Sea security", source="The National", regional=True),
            # Same outlet as primary -> must be ignored by guardrail
            _art(4, title="Duplicate Al-Monitor angle", source="Al-Monitor", regional=True),
        ]
        digest = bot.NewsDigest(
            headline_ar="اجتماع مصري تركي في القاهرة",
            items=[
                bot.DigestItem(
                    id=1,
                    category="regional",
                    watch_file="مصر: سياسة واقتصاد",
                    importance_score=9,
                    tag_ar="دبلوماسية",
                    summary_ar="اجتمع مسؤولون مصريون وأتراك في القاهرة لبحث التجارة وأمن المنطقة.",
                    related_ids=[2, 3, 4],
                    source_additions_ar=[
                        "Reuters: أضافت تفاصيل عن ملفات التعاون الاقتصادي.",
                        "The National: أشارت إلى مناقشة أمن البحر الأحمر.",
                    ],
                )
            ],
        )
        chunks, selected = bot.format_digest_messages(
            digest,
            arts,
            tz_offset_hours=3,
            watch_files_order=["مصر: سياسة واقتصاد"],
        )
        # Primary story count stays 1, while chunk_articles includes primary + 2 distinct merged outlets for seen.json
        self.assertEqual(len(selected), 1)
        chunk_text, chunk_articles = chunks[0]
        self.assertEqual([a.source for a in chunk_articles], ["Al-Monitor", "Reuters", "The National"])
        self.assertIn("🏷 <i>Al-Monitor</i> + <b>2 مصادر أخرى</b> · <b>[دبلوماسية]</b>", chunk_text)
        self.assertIn("🧩 <b>ما أضافته المصادر:</b>", chunk_text)
        self.assertIn("Reuters: أضافت تفاصيل عن ملفات التعاون الاقتصادي.", chunk_text)
        self.assertIn("🔗 المصادر:", chunk_text)
        self.assertIn(">Al-Monitor</a> · <a href=", chunk_text)
        self.assertIn(">Reuters</a>", chunk_text)
        self.assertIn(">The National</a>", chunk_text)

    def test_story_type_excludes_background_and_renders_badges(self) -> None:
        arts = [
            _art(1, title="New ceasefire deal announced", source="Reuters", regional=True),
            _art(2, title="Minister clarifies ceasefire timeline", source="BBC", regional=True),
            _art(3, title="Analysis: What the ceasefire means for regional energy", source="Financial Times", regional=True),
            _art(4, title="Explainer: What we know about the conflict history", source="Al Jazeera", regional=True),
        ]
        digest = bot.NewsDigest(
            headline_ar="نشرة التطورات",
            items=[
                bot.DigestItem(id=1, category="regional", story_type="new_development", summary_ar="إعلان اتفاق جديد."),
                bot.DigestItem(id=2, category="regional", story_type="follow_up", summary_ar="تصريح جديد حول الاتفاق."),
                bot.DigestItem(id=3, category="regional", story_type="deep_analysis", summary_ar="قراءة معمقة للاتفاق."),
                bot.DigestItem(id=4, category="regional", story_type="background", summary_ar="خلفية تاريخية."),
            ],
        )
        chunks, selected = bot.format_digest_messages(digest, arts, tz_offset_hours=3)
        self.assertEqual(len(selected), 3)
        text = chunks[0][0]
        self.assertNotIn("🆕 تطور جديد", text)
        self.assertIn("🔄 متابعة", text)
        self.assertIn("📖 تقرير مطول / تحليل", text)
        self.assertNotIn("Explainer: What we know", text)

        # Explainer title should receive lower quality score than breaking news
        now = datetime.now(timezone.utc)
        self.assertGreater(
            bot.compute_article_score(arts[0], now=now),
            bot.compute_article_score(arts[3], now=now),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
