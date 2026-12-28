from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from digest import state, telegram
from digest.models import Article
from digest.state import title_key


def _make_article(idx: int) -> Article:
    title = f"Test article {idx}"
    return Article(
        key=title_key(title),
        title=title,
        source="Reuters",
        link=f"https://example.com/{idx}",
        snippet=f"Snippet for article {idx}",
        published=datetime.now(timezone.utc),
        is_direct_link=True,
        regional_hint=True,
    )


class PartialSendTest(unittest.TestCase):
    def test_first_chunk_persisted_and_not_resent_when_second_chunk_fails(self) -> None:
        art1 = _make_article(1)
        art2 = _make_article(2)
        art3 = _make_article(3)

        chunks = [
            ("Message 1", [art1, art2]),
            ("Message 2", [art3]),
        ]

        def fake_post(url: str, chat_id: str, text: str, part_idx: int, total_parts: int) -> None:
            if part_idx == 2:
                raise RuntimeError("Telegram API error on part 2/2: 500 Internal Server Error")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_seen = Path(tmp_dir) / "seen.json"
            seen: dict[str, dict[str, str]] = {}
            env = {
                "TELEGRAM_BOT_TOKEN": "dummy-token",
                "TELEGRAM_CHAT_ID": "123456",
            }
            with (
                mock.patch.object(state, "STATE_PATH", tmp_seen),
                mock.patch.object(telegram, "_post_telegram_message", side_effect=fake_post),
                mock.patch.dict(os.environ, env, clear=False),
            ):
                with self.assertRaisesRegex(RuntimeError, "part 2/2"):
                    telegram.send_telegram_chunks(chunks, seen)

                # Reload seen.json from disk as the next run would.
                self.assertTrue(tmp_seen.exists(), "seen.json was not written after chunk 1 succeeded")
                saved_on_disk = json.loads(tmp_seen.read_text(encoding="utf-8"))
                self.assertIn(art1.key, saved_on_disk)
                self.assertIn(art2.key, saved_on_disk)
                self.assertNotIn(art3.key, saved_on_disk)

                # Simulate next run filtering: only art3 should remain unseen.
                reloaded_seen = state.load_seen(retention_days=7)
                unseen_next_run = [a for a in (art1, art2, art3) if a.key not in reloaded_seen]
                self.assertEqual([a.key for a in unseen_next_run], [art3.key])


if __name__ == "__main__":
    unittest.main(verbosity=2)
