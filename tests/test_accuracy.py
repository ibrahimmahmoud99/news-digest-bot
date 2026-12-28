from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from digest import gemini_client, scoring, state
from digest.models import Article
from digest.state import title_key


def _make_article(idx: int, *, regional: bool, source: str = "Reuters", minutes_ago: int = 0) -> Article:
    title = f"{'Regional' if regional else 'Global'} story {idx} from {source}"
    return Article(
        key=title_key(title),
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
        pattern = scoring.compile_regional_pattern(["oman", "arab", "middle east", "iran"])
        assert pattern is not None

        # False positives that substring matching used to hit
        self.assertIsNone(pattern.search("A woman won the marathon in a Roman domain"))
        self.assertIsNone(pattern.search("Central command issued a parable about Ukraine"))

        # True positives
        self.assertIsNotNone(pattern.search("Oman mediates new maritime talks"))
        self.assertIsNotNone(pattern.search("Arab League meets on Middle East truce"))
        self.assertIsNotNone(pattern.search("Iran and regional powers discuss energy"))

    def test_separate_regional_and_global_candidate_quotas(self) -> None:
        articles: list[Article] = []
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
        selected = scoring.select_balanced_candidates(articles, cfg)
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
        selected = scoring.select_balanced_candidates(articles, cfg)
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
            with mock.patch.object(state, "STATE_PATH", tmp_seen):
                loaded = state.load_seen(retention_days=7)

        self.assertIn("legacy_hash", loaded)
        self.assertIn("recent_hash", loaded)
        self.assertIn("old_hash", loaded)

        recent = state.get_recent_sent_titles(loaded, hours=36, limit=20)
        self.assertEqual(recent, ["(Reuters) Egypt and Qatar discuss ceasefire"])

    def test_recent_sent_titles_included_in_gemini_prompt(self) -> None:
        valid = '{"headline_ar": "عنوان", "items": [{"id": 1, "category": "regional", "summary_ar": "ملخص"}]}'
        resp = mock.Mock(status_code=200, ok=True, text="")
        resp.json.return_value = {"output_text": valid}

        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False),
            mock.patch.object(gemini_client.requests, "post", return_value=resp) as post,
        ):
            gemini_client.summarize_with_gemini(
                [_make_article(1, regional=True)],
                {"model": "test-model", "fallback_models": []},
                recent_sent_titles=["(Reuters) Egypt and Qatar discuss ceasefire"],
            )

        sent_prompt = post.call_args.kwargs["json"]["input"]
        self.assertIn("Already sent in recent briefings", sent_prompt)
        self.assertIn("(Reuters) Egypt and Qatar discuss ceasefire", sent_prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
