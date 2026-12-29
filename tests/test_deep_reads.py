from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import bot


class DeepReadsAndColumnistsTest(unittest.TestCase):
    def test_extract_author_handles_rss_fields_and_rejects_cms_slugs(self) -> None:
        self.assertEqual(
            bot.extract_author({"author": "By Christina Goldbaum and Saad Alnassife"}),
            "Christina Goldbaum and Saad Alnassife",
        )
        self.assertEqual(
            bot.extract_author({"authors": [{"name": "Gideon Rachman"}, {"name": "Martin Wolf"}]}),
            "Gideon Rachman, Martin Wolf",
        )
        self.assertEqual(bot.extract_author({"author": "admin"}), "")
        self.assertEqual(bot.extract_author({"author": "staff_writer_01"}), "")
        self.assertEqual(bot.extract_author({"author": "FRANCE 24"}, source_name="France 24"), "")

    def test_infer_content_kind_detects_nyt_investigations_and_opinions(self) -> None:
        kind_inv = bot.infer_content_kind(
            title="Hezbollah Rebuilt With Aid of Ousted Assad’s Regime’s Arms in Syria",
            snippet="A Times investigation found that Hezbollah used the wreckage of the regime to rebuild.",
            link="https://www.nytimes.com/2026/12/29/world/middleeast/hezbollah-rebuilding-syria.html",
            feed_url="https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml",
        )
        self.assertEqual(kind_inv, "longform")

        kind_rep = bot.infer_content_kind(
            title="Hezbollah Has New Arms Smugglers. Here’s How We Met Them.",
            snippet="We spent months meeting with jumpy weapons traders in Syria.",
            link="https://www.nytimes.com/2026/12/29/world/middleeast/hezbollah-syria-reporting.html",
            feed_url="https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml",
        )
        self.assertEqual(kind_rep, "longform")

        kind_op = bot.infer_content_kind(
            title="Why the Middle East Balance of Power Is Shifting",
            snippet="A column on regional diplomacy.",
            link="https://www.ft.com/content/12345",
            feed_url="https://www.ft.com/opinion?format=rss",
        )
        self.assertEqual(kind_op, "opinion")

        kind_mag = bot.infer_content_kind(
            title="The New Geopolitics of the Red Sea",
            snippet="An essay on maritime security.",
            link="https://www.foreignaffairs.com/middle-east/new-geopolitics",
            feed_url="https://www.foreignaffairs.com/rss.xml",
            default_kind="longform",
        )
        self.assertEqual(kind_mag, "longform")

    def test_longform_and_priority_columnist_outrank_routine_wire_news(self) -> None:
        now = datetime.now(timezone.utc)
        nyt_investigation = bot.Article(
            key="k1",
            title="Hezbollah Rebuilt With Aid of Ousted Assad’s Regime’s Arms in Syria",
            source="New York Times",
            link="https://www.nytimes.com/2026/12/29/world/middleeast/hezbollah-rebuilding-syria.html",
            snippet="A Times investigation found that Hezbollah used the wreckage of the Assad regime to smuggle arms and rebuild its capabilities across Syria and Lebanon.",
            published=now - timedelta(hours=8),
            is_direct_link=True,
            regional_hint=True,
            watch_files=("سوريا ولبنان والعراق والنقاط الساخنة",),
            author="Christina Goldbaum and Saad Alnassife",
            content_kind="longform",
        )
        ft_column = bot.Article(
            key="k2",
            title="Opinion: Europe and the Middle East face a new strategic test",
            source="Financial Times",
            link="https://www.ft.com/content/opinion-test",
            snippet="Gideon Rachman argues that shifting alliances in the Levant and Gulf require a rethinking of Western strategy.",
            published=now - timedelta(hours=10),
            is_direct_link=True,
            regional_hint=True,
            author="Gideon Rachman",
            content_kind="opinion",
        )
        wire_alert = bot.Article(
            key="k3",
            title="Official says talks will resume next week",
            source="Reuters",
            link="https://news.google.com/rss/articles/wire1",
            snippet="",
            published=now - timedelta(minutes=15),
            is_direct_link=False,
            regional_hint=True,
            content_kind="news",
        )
        priority = ["Christina Goldbaum", "Gideon Rachman"]
        s_inv = bot.compute_article_score(nyt_investigation, now=now, lookback_hours=36, priority_authors=priority)
        s_col = bot.compute_article_score(ft_column, now=now, lookback_hours=36, priority_authors=priority)
        s_wire = bot.compute_article_score(wire_alert, now=now, lookback_hours=14, priority_authors=priority)

        self.assertGreater(s_inv, s_wire + 30.0)
        self.assertGreater(s_col, s_wire + 25.0)

    def test_select_balanced_candidates_reserves_deep_slots_over_breaking_news(self) -> None:
        now = datetime.now(timezone.utc)
        deep_articles = [
            bot.Article(
                key=f"deep-{i}",
                title=f"Investigation {i}",
                source=f"Paper{i % 6}",
                link=f"https://example.com/deep/{i}",
                snippet="Detailed investigative reporting on regional dynamics.",
                published=now - timedelta(hours=12),
                is_direct_link=True,
                regional_hint=(i % 2 == 0),
                author="Thomas Friedman",
                content_kind="longform" if i % 2 == 0 else "opinion",
            )
            for i in range(25)
        ]
        breaking_articles = [
            bot.Article(
                key=f"news-{i}",
                title=f"Breaking news update {i}",
                source=f"Wire{i % 10}",
                link=f"https://example.com/news/{i}",
                snippet="Short breaking wire update.",
                published=now - timedelta(minutes=i),
                is_direct_link=True,
                regional_hint=True,
                content_kind="news",
            )
            for i in range(60)
        ]
        cfg = {
            "max_per_source": 10,
            "max_candidates_for_ai": 40,
            "max_deep_candidates": 25,
            "max_regional_candidates": 25,
            "max_global_candidates": 15,
            "priority_authors": ["Thomas Friedman"],
        }
        selected = bot.select_balanced_candidates(deep_articles + breaking_articles, cfg)
        self.assertEqual(len(selected), 40)
        deep_selected = [a for a in selected if a.content_kind in bot.DEEP_CONTENT_KINDS]
        self.assertEqual(len(deep_selected), 25)

    def test_lifestyle_fluff_is_penalized(self) -> None:
        now = datetime.now(timezone.utc)
        fluff = bot.Article(
            key="fluff",
            title="Inside Henry Jacques, the French perfumer entrusted with rare fragrances",
            source="The National",
            link="https://www.thenationalnews.com/lifestyle/perfumer",
            snippet="A profile of a French haute perfumery house.",
            published=now - timedelta(hours=1),
            is_direct_link=True,
            regional_hint=True,
            content_kind="longform",
        )
        investigation = bot.Article(
            key="inv",
            title="Hezbollah Rebuilt With Aid of Ousted Assad’s Regime’s Arms in Syria",
            source="New York Times",
            link="https://www.nytimes.com/2026/12/29/world/middleeast/hezbollah-rebuilding-syria.html",
            snippet="A Times investigation found Hezbollah rebuilt using Syrian arms stashes.",
            published=now - timedelta(hours=6),
            is_direct_link=True,
            regional_hint=True,
            watch_files=("سوريا ولبنان والعراق والنقاط الساخنة",),
            author="Christina Goldbaum",
            content_kind="longform",
        )
        self.assertGreater(
            bot.compute_article_score(investigation, now=now, lookback_hours=36),
            bot.compute_article_score(fluff, now=now, lookback_hours=36) + 25.0,
        )

    def test_investigation_exempt_from_background_explainer_penalty(self) -> None:
        now = datetime.now(timezone.utc)
        explainer = bot.Article(
            key="exp",
            title="Who is behind the regional trade corridor: What we know",
            source="BBC",
            link="https://bbc.co.uk/explainer-trade",
            snippet="A brief overview of the corridor's history.",
            published=now - timedelta(hours=2),
            is_direct_link=True,
            regional_hint=True,
            content_kind="news",
        )
        investigative_who = bot.Article(
            key="inv_who",
            title="Who is behind the clandestine arms network: A Times Investigation",
            source="New York Times",
            link="https://www.nytimes.com/2026/12/29/world/middleeast/arms-investigation.html",
            snippet="We spent months tracking weapons smugglers across the border.",
            published=now - timedelta(hours=2),
            is_direct_link=True,
            regional_hint=True,
            content_kind="longform",
        )
        s_exp = bot.compute_article_score(explainer, now=now, lookback_hours=14)
        s_inv = bot.compute_article_score(investigative_who, now=now, lookback_hours=36)
        self.assertGreater(s_inv, s_exp + 30.0)

    def test_format_digest_splits_news_and_deep_reads_into_two_messages(self) -> None:
        now = datetime.now(timezone.utc)
        arts = [
            bot.Article(
                key="k1",
                title="Hezbollah Rebuilt With Aid of Ousted Assad’s Regime’s Arms in Syria",
                source="New York Times",
                link="https://www.nytimes.com/2026/12/29/world/middleeast/hezbollah-rebuilding-syria.html",
                snippet="A Times investigation.",
                published=now,
                is_direct_link=True,
                regional_hint=True,
                author="Christina Goldbaum",
                content_kind="longform",
            ),
            bot.Article(
                key="k2",
                title="Why Gulf Sovereign Funds Are Reshaping Global Tech",
                source="Financial Times",
                link="https://www.ft.com/content/gulf-tech",
                snippet="Opinion column.",
                published=now,
                is_direct_link=True,
                regional_hint=True,
                author="Gideon Rachman",
                content_kind="opinion",
            ),
            bot.Article(
                key="k3",
                title="Egypt central bank holds rates steady",
                source="Reuters",
                link="https://reuters.com/egypt-rates",
                snippet="Breaking news.",
                published=now,
                is_direct_link=True,
                regional_hint=True,
                content_kind="news",
            ),
        ]
        digest = bot.NewsDigest(
            headline_ar="تطورات وتحقيقات بارزة اليوم",
            items=[
                bot.DigestItem(
                    id=1,
                    category="deep_read",
                    story_type="investigation",
                    importance_score=10,
                    tag_ar="تحقيق",
                    summary_ar="تحقيق لنيويورك تايمز يكشف تفاصيل إعادة تسليح حزب الله في سوريا.",
                ),
                bot.DigestItem(
                    id=2,
                    category="deep_read",
                    story_type="column_opinion",
                    importance_score=8,
                    tag_ar="رأي",
                    summary_ar="يرى الكاتب أن صناديق الخليج تعيد رسم خريطة الاستثمار التكنولوجي.",
                ),
                bot.DigestItem(
                    id=3,
                    category="regional",
                    watch_file="مصر: سياسة واقتصاد",
                    story_type="new_development",
                    importance_score=7,
                    tag_ar="مصر",
                    summary_ar="ثبّت البنك المركزي المصري أسعار الفائدة.",
                ),
            ],
        )
        chunks, selected = bot.format_digest_messages(
            digest,
            arts,
            tz_offset_hours=3,
            watch_files_order=["مصر: سياسة واقتصاد"],
        )
        self.assertEqual(len(selected), 3)
        # Must produce 2 distinct Telegram messages: Message 1 = News, Message 2 = Deep Reads
        self.assertEqual(len(chunks), 2)
        news_msg, news_arts = chunks[0]
        deep_msg, deep_arts = chunks[1]

        self.assertIn("🌍 <b>أخبار إقليمية", news_msg)
        self.assertNotIn("مختارات التقارير المطولة", news_msg)
        self.assertEqual([a.key for a in news_arts], ["k3"])

        self.assertIn("📖 <b>مختارات التقارير المطولة والمقالات</b>", deep_msg)
        self.assertIn("✍️ <i>Christina Goldbaum</i>", deep_msg)
        self.assertIn("🕵️ تحقيق استقصائي", deep_msg)
        self.assertIn("✍️ <i>Gideon Rachman</i>", deep_msg)
        self.assertIn("✍️ مقال رأي / عمود", deep_msg)
        self.assertNotIn("أخبار إقليمية", deep_msg)
        self.assertEqual([a.key for a in deep_arts], ["k1", "k2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
