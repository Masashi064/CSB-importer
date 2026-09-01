from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from incident_detector import IncidentDetectionError, detect_incidents  # noqa: E402
from supabase_importer import build_incident_row  # noqa: E402


class IncidentDetectorTests(unittest.TestCase):
    def test_detects_inclusive_ranges_and_ignores_numbered_body_steps(self) -> None:
        pages = [
            {"page_number": 1, "text": "Incident Reports\nTable of Contents\n1. First ........ 3"},
            {"page_number": 2, "text": "Summary"},
            {"page_number": 3, "text": "Incident Reports\n1. First Facility\nApril 10, 2020\nIncident Summary"},
            {"page_number": 4, "text": "Incident Reports\n1. a body step\n2. another body step"},
            {"page_number": 5, "text": "Incident Reports\n2. Second Facility\nMay 4, 2021\nIncident Summary"},
            {"page_number": 6, "text": "Probable Cause"},
        ]
        incidents = detect_incidents(pages)
        self.assertEqual(
            [(item.article_number, item.title, item.start_page, item.end_page) for item in incidents],
            [(1, "First Facility", 3, 4), (2, "Second Facility", 5, 6)],
        )

    def test_rejects_noncontiguous_article_numbers(self) -> None:
        pages = [
            {"page_number": 1, "text": "Incident Reports\n1. First\nApril 10, 2020\n"},
            {"page_number": 2, "text": "Incident Reports\n3. Third\nMay 4, 2021\n"},
        ]
        with self.assertRaises(IncidentDetectionError):
            detect_incidents(pages)

    def test_volume_one_boundaries_and_deterministic_ids(self) -> None:
        pages_dir = ROOT / "output" / "csb_incident_reports_volume_one_2025-01-14_rev_1" / "pages"
        if not pages_dir.exists():
            self.skipTest("Volume 1 extracted pages are not available")
        import json

        pages = [json.loads(path.read_text()) for path in sorted(pages_dir.glob("page-*.json"))]
        incidents = detect_incidents(pages)
        self.assertEqual(len(pages), 52)
        self.assertEqual(len(incidents), 26)
        self.assertEqual((incidents[0].title, incidents[0].start_page, incidents[0].end_page), ("Valero Meraux Refinery", 5, 6))
        self.assertEqual((incidents[-1].title, incidents[-1].start_page, incidents[-1].end_page), ("BASF TOTALEnergies", 50, 52))
        first = build_incident_row("c85dba63-b140-533f-b82f-212e40df6ed6", incidents[0])
        second = build_incident_row("c85dba63-b140-533f-b82f-212e40df6ed6", incidents[0])
        self.assertEqual(first["id"], second["id"])


if __name__ == "__main__":
    unittest.main()
