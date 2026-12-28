from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import bot
from digest import state as digest_state


def _make_article(idx: int, *, regional: bool, source: str = "Reuters", minutes_ago: int = 0) -> bot.Article:
    title = f"{'Regional' if regional else 'Global'} story {idx} from {source}"
    return bot.Article(
        key=bot.title_key(title),
        title=title,
        source=source,
        link=f"https://example.com/{idx}",
        snippet=f"Snippet {idx}",
        published=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        is_direct_link=True,
        regional_hint=regional,
    )


class AccuracyUpgradesTest(unittest.TestCase):
    def test_regional_keyword_word_boundaries_avoid_false_positives(self) -> None:
        pattern = bot.compile_regional_pattern(["oman", "arab", "middle east", "iran"])
        assert pattern is not None

        # False positives that substring matching used to hit
        self.assertIsNone(pattern.search("A woman won the marathon in a Roman domain"))
        self.assertIsNone(pattern.search("Central command issued a parable about Ukraine"))

        # True positives
        self.assertIsNotNone(pattern.search("Oman mediates new maritime talks"))
        self.assertIsNotNone(pattern.search("Arab League meets on Middle East truce"))
        self.assertIsNotNone(pattern.search("Iran and regional powers discuss energy"))

    def test_separate_regional_and_global_candidate_quotas(self) -> None:
        # 120 regional + 60 global across multiple sources
        articles: list[bot.Article] = []
        for i in range(120):
            articles.append(_make_article(i, regional=True, source=f"RegSrc{i % 20}", minutes_ago=i))
        for i in range(60):
            articles.append(_make_article(1000 + i, regional=False, source=f"GlbSrc{i % 15}", minutes_ago=i))

        cfg = {
            "max_per_source": 10,
            "max_candidates_for_ai": 140,
            "max_regional_candidates": 90,
            "max_global_candidates": 50,
        }
        selected = bot.select_balanced_candidates(articles, cfg)
        reg_count = sum(1 for a in selected if a.regional_hint)
        glob_count = sum(1 for a in selected if not a.regional_hint)

        self.assertEqual(len(selected), 140)
        self.assertEqual(reg_count, 90)
        self.assertEqual(glob_count, 50)

    def test_candidate_quota_spillover_when_one_bucket_is_small(self) -> None:
        articles = [_make_article(i, regional=True, source=f"R{i % 10}") for i in range(20)] + [
            _make_article(100 + i, regional=False, source=f"G{i % 20}") for i in range(100)
        ]
        cfg = {
            "max_per_source": 10,
            "max_candidates_for_ai": 100,
            "max_regional_candidates": 60,
            "max_global_candidates": 40,
        }
        selected = bot.select_balanced_candidates(articles, cfg)
        self.assertEqual(len(selected), 100)
        self.assertEqual(sum(1 for a in selected if a.regional_hint), 20)
        self.assertEqual(sum(1 for a in selected if not a.regional_hint), 80)

    def test_seen_backward_compatibility_and_recent_sent_titles(self) -> None:
        now = datetime.now(timezone.utc)
        raw_seen = {
            "legacy_hash": (now - timedelta(hours=5)).isoformat(),
            "recent_hash": {
                "ts": (now - timedelta(hours=6)).isoformat(),
                "title": "Egypt and Qatar discuss ceasefire",
                "source": "Reuters",
            },
            "old_hash": {
                "ts": (now - timedelta(hours=60)).isoformat(),
                "title": "Old story outside 36h window",
                "source": "BBC",
            },
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_seen = Path(tmp_dir) / "seen.json"
            tmp_seen.write_text(json.dumps(raw_seen), encoding="utf-8")
            with mock.patch.object(digest_state, "STATE_PATH", tmp_seen):
                loaded = bot.load_seen(retention_days=7)

        self.assertIn("legacy_hash", loaded)
        self.assertIn("recent_hash", loaded)
        self.assertIn("old_hash", loaded)

        recent = bot.get_recent_sent_titles(loaded, hours=36, limit=20)
        self.assertEqual(recent, ["(Reuters) Egypt and Qatar discuss ceasefire"])

    def test_recent_sent_titles_included_in_gemini_prompt(self) -> None:
        valid = '{"headline_ar": "عنوان", "items": [{"id": 1, "category": "regional", "summary_ar": "ملخص"}]}'
        resp = mock.Mock(status_code=200, ok=True, text="")
        resp.json.return_value = {"output_text": valid}

        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False),
            mock.patch.object(bot.requests, "post", return_value=resp) as post,
        ):
            bot.summarize_with_gemini(
                [_make_article(1, regional=True)],
                {"model": "test-model", "fallback_models": []},
                recent_sent_titles=["(Reuters) Egypt and Qatar discuss ceasefire"],
            )

        sent_prompt = post.call_args.kwargs["json"]["input"]
        self.assertIn("Already sent in recent briefings", sent_prompt)
        self.assertIn("(Reuters) Egypt and Qatar discuss ceasefire", sent_prompt)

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
        gnews_stubs = [
            bot.Article(
                key=bot.title_key(f"Stub {i}"),
                title=f"Stub {i}",
                source="WSJ",
                link=f"https://news.google.com/{i}",
                snippet="",
                published=datetime.now(timezone.utc) - timedelta(minutes=i),
                is_direct_link=False,
                regional_hint=False,
            )
            for i in range(5)
        ]
        direct_rich = [
            bot.Article(
                key=bot.title_key(f"Rich {i}"),
                title=f"Rich {i}",
                source="WSJ",
                link=f"https://wsj.com/{i}",
                snippet="Rich WSJ snippet",
                published=datetime.now(timezone.utc) - timedelta(minutes=60 + i),
                is_direct_link=True,
                regional_hint=False,
            )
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

    def test_watch_files_matching_and_grouped_formatting(self) -> None:
        cfg = {
            "watch_files": [
                {"name": "إيران وإسرائيل", "max": 3, "keywords": ["iran", "hormuz"]},
                {"name": "مصر: سياسة واقتصاد", "max": 3, "keywords": ["egypt", "suez"]},
            ]
        }
        patterns = bot.compile_watch_file_patterns(cfg)
        self.assertEqual(len(patterns), 2)
        self.assertTrue(patterns[0][2].search("Iran warns on Strait of Hormuz shipping"))
        self.assertTrue(patterns[1][2].search("Egypt boosts Suez Canal revenues"))

        arts = [
            _make_article(1, regional=True, source="Ahram Online"),
            _make_article(2, regional=True, source="Reuters"),
            _make_article(3, regional=False, source="BBC"),
        ]
        digest = bot.NewsDigest(
            headline_ar="ملخص النشرة",
            items=[
                bot.DigestItem(id=1, category="regional", watch_file="مصر: سياسة واقتصاد", summary_ar="ملخص مصر"),
                bot.DigestItem(id=2, category="regional", watch_file="إيران وإسرائيل", summary_ar="ملخص إيران"),
                bot.DigestItem(id=3, category="global", watch_file="", summary_ar="ملخص عالمي"),
            ],
        )
        chunks, selected = bot.format_digest_messages(
            digest,
            arts,
            tz_offset_hours=3,
            watch_files_order=["إيران وإسرائيل", "مصر: سياسة واقتصاد"],
        )
        self.assertEqual(len(selected), 3)
        full_text = "\n".join(text for text, _ in chunks)
        self.assertIn("📌 <b>إيران وإسرائيل</b>", full_text)
        self.assertIn("📌 <b>مصر: سياسة واقتصاد</b>", full_text)
        # Configured order should be respected: Iran before Egypt
        self.assertLess(
            full_text.index("📌 <b>إيران وإسرائيل</b>"),
            full_text.index("📌 <b>مصر: سياسة واقتصاد</b>"),
        )

    def test_select_balanced_candidates_interleaves_sources_round_robin(self) -> None:
        # 5 rapid updates from OutletA + 1 slightly older article each from Reuters and The Guardian
        articles = [
            _make_article(i, regional=True, source="OutletA", minutes_ago=i)
            for i in range(5)
        ] + [
            _make_article(10, regional=True, source="Reuters", minutes_ago=30),
            _make_article(11, regional=True, source="The Guardian", minutes_ago=40),
        ]
        cfg = {
            "max_per_source": 5,
            "max_candidates_for_ai": 20,
            "max_regional_candidates": 20,
            "max_global_candidates": 10,
        }
        selected = bot.select_balanced_candidates(articles, cfg)
        top3_sources = {a.source for a in selected[:3]}
        self.assertEqual(top3_sources, {"OutletA", "Reuters", "The Guardian"})

    def test_format_digest_renders_quick_take_top_story_and_tags_with_watch_files(self) -> None:
        arts = [
            _make_article(1, regional=True, source="Al-Monitor"),
            _make_article(2, regional=True, source="The National"),
            _make_article(3, regional=False, source="Financial Times"),
        ]
        digest = bot.NewsDigest(
            headline_ar="تطورات دبلوماسية واقتصادية بارزة",
            quick_take_ar=[
                "تحرك مصري في ملف المياه",
                "تطورات أمنية في المشرق",
                "هدنة تجارية دولية",
            ],
            top_story_id=1,
            items=[
                bot.DigestItem(
                    id=1,
                    category="regional",
                    watch_file="مصر: سياسة واقتصاد",
                    tag_ar="مصر",
                    summary_ar="ملخص الخبر الأهم.",
                    why_it_matters_ar="يمثل تحولاً محورياً في الملف الإقليمي.",
                ),
                bot.DigestItem(
                    id=2,
                    category="regional",
                    watch_file="السعودية واليمن",
                    tag_ar="طيران",
                    summary_ar="ملخص خبر إقليمي.",
                ),
                bot.DigestItem(
                    id=3,
                    category="global",
                    tag_ar="اقتصاد",
                    summary_ar="ملخص خبر عالمي.",
                ),
            ],
        )
        chunks, selected = bot.format_digest_messages(
            digest,
            arts,
            tz_offset_hours=3,
            watch_files_order=["السعودية واليمن", "مصر: سياسة واقتصاد"],
        )
        self.assertEqual(len(selected), 3)
        full_text = "\n".join(text for text, _ in chunks)
        self.assertIn("⚡ <b>في 15 ثانية:</b>", full_text)
        self.assertIn("• تحرك مصري في ملف المياه", full_text)
        self.assertIn("🔥 <b>الخبر الأهم</b>", full_text)
        self.assertIn("💡 <b>لماذا يهم؟</b> يمثل تحولاً محورياً في الملف الإقليمي.", full_text)
        self.assertIn("🏷 <i>Al-Monitor</i> · <b>[مصر]</b>", full_text)
        self.assertIn("📌 <b>السعودية واليمن</b>", full_text)
        self.assertIn("🏷 <i>Financial Times</i> · <b>[اقتصاد]</b>", full_text)
        # Top story should not be duplicated under regional watch_files
        self.assertEqual(full_text.count("Regional story 1 from Al-Monitor"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
