from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest import mock

import requests

import bot


def _make_article(idx: int) -> bot.Article:
    title = f"Failover article {idx}"
    return bot.Article(
        key=bot.title_key(title),
        title=title,
        source="Reuters",
        link=f"https://example.com/{idx}",
        snippet=f"Snippet {idx}",
        published=datetime.now(timezone.utc),
        is_direct_link=True,
        regional_hint=True,
    )


def _resp(status: int, payload: dict | None = None) -> mock.Mock:
    r = mock.Mock()
    r.status_code = status
    r.ok = 200 <= status < 300
    r.text = "error" if not r.ok else ""
    r.json.return_value = payload or {}
    return r


VALID_DIGEST = '{"headline_ar": "عنوان", "items": [{"id": 1, "category": "regional", "summary_ar": "ملخص"}]}'
CONFIG = {
    "model": "model-a",
    "fallback_models": ["model-b", "model-c"],
    "gemini_rounds": 2,
    "gemini_round_delay_s": 20,
    "gemini_total_budget_s": 240,
}


class GeminiFailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.articles = [_make_article(1)]
        self.env = mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False)
        self.env.start()
        self.sleep = mock.patch.object(bot.time, "sleep")
        self.sleep_mock = self.sleep.start()

    def tearDown(self) -> None:
        self.sleep.stop()
        self.env.stop()

    def test_second_round_succeeds_after_all_models_fail_in_first_round(self) -> None:
        # Mirrors run #16: 503, 503, timeout in round 1 -> success in round 2.
        side_effects = [
            _resp(503),
            _resp(503),
            requests.exceptions.ReadTimeout("Read timed out. (read timeout=45)"),
            _resp(200, {"output_text": VALID_DIGEST}),
        ]
        with mock.patch.object(bot.requests, "post", side_effect=side_effects) as post:
            digest, used_model, _ = bot.summarize_with_gemini(self.articles, CONFIG)

        self.assertEqual(used_model, "model-a")
        self.assertEqual(len(digest.items), 1)
        self.assertEqual(post.call_count, 4)
        self.assertIn(mock.call(20.0), self.sleep_mock.call_args_list)

    def test_raises_after_all_rounds_fail(self) -> None:
        with mock.patch.object(bot.requests, "post", side_effect=[_resp(503)] * 6) as post:
            with self.assertRaisesRegex(RuntimeError, "model-c HTTP 503"):
                bot.summarize_with_gemini(self.articles, CONFIG)
        self.assertEqual(post.call_count, 6)

    def test_non_retryable_error_fails_fast(self) -> None:
        with mock.patch.object(bot.requests, "post", side_effect=[_resp(403)]) as post:
            with self.assertRaisesRegex(RuntimeError, "model-a HTTP 403") as ctx:
                bot.summarize_with_gemini(self.articles, CONFIG)
        self.assertNotIsInstance(ctx.exception, bot.TransientGeminiError)
        self.assertEqual(post.call_count, 1)

    def test_transient_outage_raises_transient_error_and_progressive_delays(self) -> None:
        cfg = {
            "model": "model-a",
            "fallback_models": ["model-b"],
            "gemini_rounds": 3,
            "gemini_round_delays_s": [20, 45],
            "gemini_total_budget_s": 360,
        }
        with mock.patch.object(bot.requests, "post", side_effect=[_resp(503)] * 6) as post:
            with self.assertRaises(bot.TransientGeminiError):
                bot.summarize_with_gemini(self.articles, cfg)
        self.assertEqual(post.call_count, 6)
        self.assertIn(mock.call(20.0), self.sleep_mock.call_args_list)
        self.assertIn(mock.call(45.0), self.sleep_mock.call_args_list)

    def test_fallback_headlines_digest_formats_cleanly_without_summaries(self) -> None:
        arts = [
            bot.Article(
                key=bot.title_key(f"Reg {i}"),
                title=f"Regional Headline {i}",
                source=f"Src{i % 3}",
                link=f"https://example.com/r/{i}",
                snippet="",
                published=datetime.now(timezone.utc),
                is_direct_link=True,
                regional_hint=True,
            )
            for i in range(5)
        ] + [
            bot.Article(
                key=bot.title_key(f"Glb {i}"),
                title=f"Global Headline {i}",
                source=f"G{i}",
                link=f"https://example.com/g/{i}",
                snippet="",
                published=datetime.now(timezone.utc),
                is_direct_link=True,
                regional_hint=False,
            )
            for i in range(3)
        ]
        digest = bot.build_fallback_headlines_digest(arts, {"max_regional": 3, "max_global": 2})
        self.assertIn("تعذّر التلخيص", digest.headline_ar)
        self.assertEqual(len(digest.items), 5)
        self.assertEqual(sum(1 for x in digest.items if x.category == "regional"), 3)
        self.assertEqual(sum(1 for x in digest.items if x.category == "global"), 2)

        chunks, selected = bot.format_digest_messages(digest, arts, tz_offset_hours=3)
        self.assertEqual(len(selected), 5)
        self.assertIn("Regional Headline 0", chunks[0][0])
        self.assertNotIn("\n\n🔗", chunks[0][0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
