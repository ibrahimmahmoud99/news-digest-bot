from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import bot
from digest import state as digest_state


def _art(idx: int, source: str, *, snippet: str = "Detailed snippet", score: float = 75.0) -> bot.Article:
    title = f"Story {idx} from {source}"
    return bot.Article(
        key=bot.title_key(title),
        title=title,
        source=source,
        link=f"https://example.com/{idx}",
        snippet=snippet,
        published=datetime.now(timezone.utc),
        is_direct_link=True,
        regional_hint=True,
        quality_score=score,
    )


class SourceMetricsAndAIReviewTest(unittest.TestCase):
    def test_source_metrics_tracks_fetch_duplicates_selection_and_quality(self) -> None:
        fetch_stats = bot.FetchStats(
            total_feeds=2,
            ok_feeds=2,
            failed_feeds=[],
            empty_feeds=[],
            elapsed_s=3.0,
            source_fetch_stats={
                "Reuters": {"feeds_total": 1, "feeds_ok": 1, "raw_recent": 10, "dup_seen": 2, "dup_in_run": 1},
                "BBC": {"feeds_total": 1, "feeds_ok": 1, "raw_recent": 8, "dup_seen": 0, "dup_in_run": 0},
            },
        )
        arts = [
            _art(1, "Reuters", score=84.0),
            _art(2, "Reuters", snippet="", score=50.0),
            _art(3, "BBC", score=78.0),
        ]
        digest = bot.NewsDigest(
            headline_ar="عنوان",
            items=[
                bot.DigestItem(
                    id=1,
                    category="regional",
                    importance_score=9,
                    summary_ar="ملخص",
                    related_ids=[3],
                )
            ],
        )

        metrics = bot.update_source_metrics({}, fetch_stats, arts, digest=digest)
        self.assertEqual(metrics["Reuters"]["fetch_success_rate"], 100.0)
        self.assertEqual(metrics["Reuters"]["duplicate_rate"], 30.0)
        self.assertEqual(metrics["Reuters"]["selected_primary"], 1)
        self.assertEqual(metrics["Reuters"]["high_impact_selected"], 1)
        self.assertEqual(metrics["Reuters"]["selection_rate"], 50.0)
        self.assertEqual(metrics["BBC"]["selected_merged"], 1)
        self.assertEqual(metrics["BBC"]["selection_rate"], 100.0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "source_metrics.json"
            with mock.patch.object(digest_state, "SOURCE_METRICS_PATH", tmp_path):
                bot.save_source_metrics(metrics)
                reloaded = bot.load_source_metrics()
        self.assertEqual(reloaded["Reuters"]["avg_quality_score"], 67.0)

    def test_review_digest_with_ai_parses_review_and_is_nonfatal_on_errors(self) -> None:
        valid_review = (
            '{"overall_score": 8, "top_stories_coverage": 9, "no_fluff": 8, '
            '"ordering_logic": 8, "summary_clarity": 9, "regional_balance": 7, '
            '"global_relevance_ar": 8, "strengths_ar": ["ملخصات واضحة"], '
            '"improvements_ar": ["زيادة تغطية الخليج"]}'
        )
        ok_resp = mock.Mock(status_code=200, ok=True, text="")
        ok_resp.json.return_value = {"output_text": valid_review}

        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False),
            mock.patch.object(bot.requests, "post", return_value=ok_resp) as post,
        ):
            res = bot.review_digest_with_ai(
                "Sample digest text",
                {"model": "test-model", "fallback_models": []},
                articles=[_art(1, "Reuters", score=88.0), _art(2, "BBC", score=72.0)],
                selected_ids={1},
            )
        assert res is not None
        review, used_model, _ = res
        self.assertEqual(used_model, "test-model")
        self.assertEqual(review.overall_score, 8)
        self.assertEqual(review.regional_balance, 7)
        sent_input = post.call_args.kwargs["json"]["input"]
        self.assertIn("INPUT 1: FINAL SENT BRIEFING", sent_input)
        self.assertIn("INPUT 2: CANDIDATE POOL", sent_input)
        self.assertIn("[SELECTED]", sent_input)
        self.assertIn("[SKIPPED]", sent_input)
        self.assertIn("INPUT 3: SOURCE & REGIONAL STATS", sent_input)

        # Non-fatal when API returns 503
        bad_resp = mock.Mock(status_code=503, ok=False, text="overloaded")
        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "dummy"}, clear=False),
            mock.patch.object(bot.requests, "post", return_value=bad_resp),
        ):
            self.assertIsNone(bot.review_digest_with_ai("Sample", {"model": "test-model", "fallback_models": []}))

    def test_step_summary_renders_ai_review_and_source_metrics(self) -> None:
        stats = bot.FetchStats(total_feeds=34, ok_feeds=34, failed_feeds=[], empty_feeds=[], elapsed_s=10.0)
        review_dict = {
            "overall_score": 8,
            "top_stories_coverage": 9,
            "no_fluff": 8,
            "ordering_logic": 8,
            "summary_clarity": 9,
            "regional_balance": 7,
            "global_relevance_ar": 8,
            "strengths_ar": ["ملخصات دقيقة ومباشرة"],
            "improvements_ar": ["تعميق أخبار الاقتصاد"],
        }
        rec = bot.build_run_record(
            status="ok",
            mode="dry-run",
            fetch_stats=stats,
            unhealthy_feeds=[],
            candidates=140,
            selected=10,
            primary_model="gemini-3.5-flash-lite",
            used_model="gemini-3.5-flash-lite",
            gemini_elapsed_s=6.0,
            total_elapsed_s=18.0,
            editorial_review=review_dict,
        )
        metrics = {
            "Reuters": {
                "fetch_success_rate": 100.0,
                "duplicate_rate": 15.0,
                "selection_rate": 40.0,
                "selected_primary": 2,
                "selected_merged": 1,
                "high_impact_selected": 2,
                "avg_quality_score": 82.5,
            }
        }
        md = bot.render_github_step_summary(rec, [rec], [], source_metrics=metrics)
        self.assertIn("مراجعة الجودة التحريرية", md)
        self.assertIn("8/10", md)
        self.assertIn("تعميق أخبار الاقتصاد", md)
        self.assertIn("جودة المصادر", md)
        self.assertIn("Reuters", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
