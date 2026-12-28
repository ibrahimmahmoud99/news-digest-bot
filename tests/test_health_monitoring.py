from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot
from digest import state as digest_state


class HealthMonitoringTest(unittest.TestCase):
    def test_feed_health_tracks_consecutive_failures_and_recovery(self) -> None:
        health: dict[str, dict] = {}
        stats_fail = bot.FetchStats(
            total_feeds=2,
            ok_feeds=1,
            failed_feeds=["Broken (RSS)"],
            empty_feeds=[],
            elapsed_s=1.2,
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

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "feed_health.json"
            with mock.patch.object(digest_state, "FEED_HEALTH_PATH", tmp_path):
                bot.save_feed_health(health)
                reloaded = bot.load_feed_health()
        self.assertEqual(reloaded["https://bad.example/rss"]["consecutive_failures"], 3)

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

    def test_run_history_retention_and_fallback_detection(self) -> None:
        stats = bot.FetchStats(total_feeds=34, ok_feeds=33, failed_feeds=["X (RSS)"], empty_feeds=[], elapsed_s=9.5)
        rec_primary = bot.build_run_record(
            status="ok",
            mode="live",
            fetch_stats=stats,
            unhealthy_feeds=[],
            candidates=140,
            selected=12,
            primary_model="gemini-3.5-flash-lite",
            used_model="gemini-3.5-flash-lite",
            gemini_elapsed_s=4.2,
            total_elapsed_s=14.1,
        )
        self.assertFalse(rec_primary["used_fallback"])

        rec_fallback = bot.build_run_record(
            status="ok",
            mode="live",
            fetch_stats=stats,
            unhealthy_feeds=[],
            candidates=140,
            selected=12,
            primary_model="gemini-3.5-flash-lite",
            used_model="gemini-3.6-flash",
            gemini_elapsed_s=6.5,
            total_elapsed_s=17.0,
        )
        self.assertTrue(rec_fallback["used_fallback"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "run_history.json"
            with mock.patch.object(digest_state, "RUN_HISTORY_PATH", tmp_path):
                bot.save_run_history([rec_primary] * 5 + [rec_fallback], limit=3)
                loaded = bot.load_run_history()
        self.assertEqual(len(loaded), 3)
        self.assertTrue(loaded[-1]["used_fallback"])

    def test_github_step_summary_renders_fallback_and_unhealthy_feeds(self) -> None:
        stats = bot.FetchStats(total_feeds=34, ok_feeds=33, failed_feeds=["Bad (RSS)"], empty_feeds=[], elapsed_s=10.0)
        unhealthy = [{"url": "https://bad.example/rss", "label": "Bad (RSS)", "consecutive_failures": 3, "consecutive_empty": 0}]
        record = bot.build_run_record(
            status="ok",
            mode="dry-run",
            fetch_stats=stats,
            unhealthy_feeds=unhealthy,
            candidates=140,
            selected=12,
            primary_model="gemini-3.5-flash-lite",
            used_model="gemini-3.6-flash",
            gemini_elapsed_s=5.0,
            total_elapsed_s=15.2,
            now_iso="2026-12-24T20:00:00+00:00",
        )
        md = bot.render_github_step_summary(record, [record], unhealthy, threshold=3)
        self.assertIn("مركز مراقبة صحة News Digest Bot", md)
        self.assertIn("33 / 34", md)
        self.assertIn("140", md)
        self.assertIn("نموذج احتياطي", md)
        self.assertIn("Bad (RSS)", md)

        with tempfile.TemporaryDirectory() as tmp_dir:
            summary_file = Path(tmp_dir) / "summary.md"
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}, clear=False):
                self.assertTrue(bot.write_github_step_summary(md))
            self.assertIn("مركز مراقبة صحة News Digest Bot", summary_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
