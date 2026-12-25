from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import strategic_weekly as sw


def _make_item(
    idx: int,
    *,
    institution: str = "Foreign Affairs",
    institution_ar: str = "فورين أفيرز",
    ctype: sw.ContentType = "strategic_analysis",
    author: str = "Jane Doe",
    regional: bool = True,
    days_ago: float = 1.0,
) -> sw.StrategicArticle:
    title = f"Strategic study {idx} from {institution}"
    return sw.StrategicArticle(
        key=sw.bot.title_key(title),
        title=title,
        institution=institution,
        institution_ar=institution_ar,
        perspective_note="Institutional policy lens.",
        author=author,
        link=f"https://example.org/study-{idx}",
        snippet="A substantive strategic analysis examining regional deterrence, economic shifts, and diplomatic scenarios.",
        published=datetime.now(timezone.utc) - timedelta(days=days_ago),
        content_type=ctype,
        is_direct_link=True,
        regional_hint=regional,
    )


class StrategicWeeklyTest(unittest.TestCase):
    def test_content_type_inference_and_priority_ordering(self) -> None:
        self.assertEqual(
            sw.infer_content_type("Special Report: Red Sea Security", "https://crisisgroup.org/reports/red-sea", []),
            "research_report",
        )
        self.assertEqual(
            sw.infer_content_type("Policy Brief: Egypt Debt", "https://timep.org/policy-brief/egypt", []),
            "policy_brief",
        )
        self.assertEqual(
            sw.infer_content_type("Opinion: My take on diplomacy", "https://foreignpolicy.com/opinion/x", []),
            "opinion",
        )

        report = _make_item(1, institution="International Crisis Group", ctype="research_report", days_ago=5.0)
        opinion = _make_item(2, institution="Foreign Policy", ctype="opinion", days_ago=0.1)
        now = datetime.now(timezone.utc)
        self.assertGreater(
            sw.score_strategic_article(report, now=now),
            sw.score_strategic_article(opinion, now=now) + 50.0,
        )

    def test_format_strategic_messages_includes_all_required_metadata_and_comparative_angles(self) -> None:
        arts = [
            _make_item(1, institution="International Crisis Group", institution_ar="مجموعة الأزمات الدولية", ctype="research_report", author="Analyst One"),
            _make_item(2, institution="INSS", institution_ar="معهد دراسات الأمن القومي الإسرائيلي (INSS)", ctype="policy_brief", author=""),
        ]
        digest = sw.StrategicDigest(
            big_picture_ar="أسبوع حافل بتقديرات متباينة حول مستقبل الردع الإقليمي ومسارات التهدئة.",
            comparative_angles=[
                sw.ComparativeAngle(
                    dossier_ar="إيران وإسرائيل",
                    comparison_ar="يركز INSS على سيناريوهات الردع العسكري، بينما تدفع Crisis Group نحو مسار خفض التصعيد الدبلوماسي.",
                    study_ids=[1, 2],
                )
            ],
            studies=[
                sw.StrategicStudy(
                    id=1,
                    dossier_ar="غزة والأمن الإقليمي",
                    content_type="research_report",
                    author_if_known="Analyst One",
                    main_thesis_ar="يرى التقرير أن غياب أفق سياسي يطيل أمد التوتر.",
                    scenario_or_assessment_ar="يرجّح استمرار الهشاشة الأمنية خلال الربع القادم.",
                    perspective_framing_ar="منظور منظمة مستقلة تركز على منع النزاعات والحلول الدبلوماسية.",
                ),
                sw.StrategicStudy(
                    id=2,
                    dossier_ar="إيران والردع",
                    content_type="policy_brief",
                    author_if_known="",
                    main_thesis_ar="يقدّر المعهد أن التوازنات الإقليمية تشهد إعادة تشكيل.",
                    scenario_or_assessment_ar="يطرح سيناريو تصعيد محدود أو احتواء مشروط.",
                    perspective_framing_ar="يعكس تقديرات المؤسسة الأمنية الإسرائيلية.",
                ),
            ],
        )

        chunks, selected = sw.format_strategic_messages(digest, arts, tz_offset_hours=3)
        self.assertEqual(len(selected), 2)
        text = "\n".join(c[0] for c in chunks)
        self.assertIn("النشرة الأسبوعية للدراسات والقراءة الاستراتيجية", text)
        self.assertIn("مراكز الأبحاث ليست محايدة بالضرورة", text)
        self.assertIn("مقارنة الزوايا وتباين التقديرات", text)
        self.assertIn("🏛 <b>المؤسسة:</b> مجموعة الأزمات الدولية (International Crisis Group)", text)
        self.assertIn("🏛 <b>المؤسسة:</b> معهد دراسات الأمن القومي الإسرائيلي (INSS)", text)
        self.assertNotIn("(INSS) (INSS)", text)
        self.assertEqual(sw.extract_author({"author": "hschaub"}), "")
        self.assertEqual(sw.extract_author({"author": "Nate Swanson"}), "Nate Swanson")
        self.assertIn("✍️ <b>الكاتب:</b> Analyst One", text)
        self.assertIn("✍️ <b>الكاتب:</b> غير مذكور في الخلاصة", text)
        self.assertIn("[ورقة بحثية / تقرير]", text)
        self.assertIn("[موجز سياسات]", text)
        self.assertIn("💡 <b>الفكرة الرئيسية:</b>", text)
        self.assertIn("🔭 <b>التقدير / السيناريو:</b>", text)
        self.assertIn("🧭 <b>المنظور المؤسسي:</b>", text)

    def test_strategic_seen_state_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "strategic_seen.json"
            with mock.patch.object(sw, "STRATEGIC_STATE_PATH", tmp_path):
                sw.save_strategic_seen(
                    {
                        "abc123": {
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "title": "Sample Study",
                            "institution": "CSIS",
                        }
                    }
                )
                reloaded = sw.load_strategic_seen(retention_days=30)
        self.assertIn("abc123", reloaded)
        self.assertEqual(reloaded["abc123"]["institution"], "CSIS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
