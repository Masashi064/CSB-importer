from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import fitz  # noqa: E402

import pdf_extractor  # noqa: E402
import table_extractor  # noqa: E402
from table_extractor import (  # noqa: E402
    assemble_table_record,
    is_plausible_table,
    normalize_cell,
)


class NormalizeCellTests(unittest.TestCase):
    def test_collapses_whitespace(self) -> None:
        self.assertEqual(normalize_cell("  Home   Market\nFoods  "), "Home Market Foods")

    def test_empty_and_none_become_none(self) -> None:
        self.assertIsNone(normalize_cell(""))
        self.assertIsNone(normalize_cell("   "))
        self.assertIsNone(normalize_cell(None))


class IsOcrTableCandidateTests(unittest.TestCase):
    """Regression coverage for the pixel-vs-point unit bug: a table image's raster pixel
    dimensions were being compared directly against the PDF page's point dimensions, so a
    perfectly ordinary table image (more pixels than the page has points, as any image above
    72 DPI will have) could look like >90% page coverage on both axes and get wrongly discarded
    as a full-bleed background image -- which is exactly what silently dropped Volume 3's entire
    Accidental Release Events table."""

    def test_high_pixel_density_table_image_is_not_mistaken_for_full_bleed(self) -> None:
        # A modest ~half-page table (in bbox/point space) rendered at a normal embedded-image
        # pixel density comfortably exceeds the page's point dimensions in pixel count.
        page_rect = fitz.Rect(0, 0, 612, 792)
        bbox = [74.25, 143.28, 532.84, 532.98]  # ~458x390 points -- clearly not full-bleed
        self.assertTrue(table_extractor.is_ocr_table_candidate(932, 792, page_rect, bbox))

    def test_genuine_full_bleed_image_is_still_excluded(self) -> None:
        page_rect = fitz.Rect(0, 0, 612, 792)
        bbox = [0, 0, 612, 792]  # covers the entire page in point space
        self.assertFalse(table_extractor.is_ocr_table_candidate(1800, 2400, page_rect, bbox))

    def test_missing_bbox_does_not_exclude_on_full_bleed_grounds(self) -> None:
        page_rect = fitz.Rect(0, 0, 612, 792)
        self.assertTrue(table_extractor.is_ocr_table_candidate(932, 792, page_rect, None))

    def test_too_small_image_is_still_rejected(self) -> None:
        page_rect = fitz.Rect(0, 0, 612, 792)
        self.assertFalse(table_extractor.is_ocr_table_candidate(100, 50, page_rect, [0, 0, 100, 50]))


class StrayGlyphFilterTests(unittest.TestCase):
    """A stray '|' (Tesseract misreading a faint column gridline as a pipe character) sitting
    between two real words shrinks what should be one large inter-column gap into two small
    ones, which can fuse unrelated columns together (see infer_column_bands_from_rows). These
    tokens must never reach row/column clustering."""

    def _ocr_data(self, tokens: list[tuple[str, int]]) -> dict:
        return {
            "text": [t for t, _ in tokens],
            "conf": [str(c) for _, c in tokens],
            "left": [float(i * 50) for i in range(len(tokens))],
            "top": [0.0] * len(tokens),
            "width": [40.0] * len(tokens),
            "height": [20.0] * len(tokens),
            "block_num": [0] * len(tokens),
            "par_num": [0] * len(tokens),
            "line_num": [0] * len(tokens),
        }

    def test_isolated_pipe_and_underscore_tokens_are_dropped(self) -> None:
        tokens = [("Southwestern", 90), ("|", 85), ("Energy", 90), ("_", 80), ("Ohio", 90)]
        with mock.patch.object(table_extractor.pytesseract, "image_to_data", return_value=self._ocr_data(tokens)):
            words = table_extractor._ocr_pass(mock.Mock(), "dark_on_light")
        self.assertEqual([w["text"] for w in words], ["Southwestern", "Energy", "Ohio"])

    def test_real_words_are_not_affected(self) -> None:
        tokens = [("Texas", 90), ("City,", 90), ("2020-04-10", 90)]
        with mock.patch.object(table_extractor.pytesseract, "image_to_data", return_value=self._ocr_data(tokens)):
            words = table_extractor._ocr_pass(mock.Mock(), "dark_on_light")
        self.assertEqual([w["text"] for w in words], ["Texas", "City,", "2020-04-10"])


class IsPlausibleTableTests(unittest.TestCase):
    def test_rejects_single_meaningful_cell(self) -> None:
        self.assertFalse(is_plausible_table(None, [["Only one value"], [None]]))

    def test_rejects_single_column(self) -> None:
        self.assertFalse(is_plausible_table(["Heading"], [["A"], ["B"], ["C"]]))

    def test_rejects_almost_entirely_empty_grid(self) -> None:
        rows = [[None, None, None, None] for _ in range(10)]
        rows[0][0] = "one value"
        self.assertFalse(is_plausible_table(None, rows))

    def test_accepts_a_real_looking_table(self) -> None:
        rows = [["A", "10"], ["B", "20"]]
        self.assertTrue(is_plausible_table(["Name", "Value"], rows))


class AssembleTableRecordTests(unittest.TestCase):
    def test_normal_table_with_header(self) -> None:
        record = assemble_table_record(
            document_id="doc-1",
            page_number=24,
            table_index=0,
            raw_rows=[["Name", "Value"], ["A", "10"], ["B", "20"]],
            extraction_method="pymupdf_vector",
            header_names=["Name", "Value"],
            header_is_first_row=True,
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.headers, ["Name", "Value"])
        self.assertEqual(record.rows, [["A", "10"], ["B", "20"]])

    def test_empty_cells_do_not_break_serialization(self) -> None:
        record = assemble_table_record(
            document_id="doc-1",
            page_number=1,
            table_index=0,
            raw_rows=[["Name", "Value", "Note"], ["A", "", "  "], ["B", "20", None]],
            extraction_method="pymupdf_vector",
            header_names=["Name", "Value", "Note"],
            header_is_first_row=True,
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.rows, [["A", None, None], ["B", "20", None]])
        # to_dict() must not raise on the None cells (JSON-serializable shape).
        as_dict = record.to_dict()
        self.assertEqual(as_dict["rows"][0], ["A", None, None])

    def test_no_header_table_is_preserved_without_fabricating_one(self) -> None:
        record = assemble_table_record(
            document_id="doc-1",
            page_number=5,
            table_index=0,
            raw_rows=[["Pressure", "150 psig"], ["Temperature", "320F"]],
            extraction_method="pymupdf_vector",
            header_names=None,
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertIsNone(record.headers)
        self.assertEqual(record.rows, [["Pressure", "150 psig"], ["Temperature", "320F"]])

    def test_implausible_table_returns_none(self) -> None:
        record = assemble_table_record(
            document_id="doc-1",
            page_number=1,
            table_index=0,
            raw_rows=[["just some running prose text"]],
            extraction_method="pymupdf_vector",
            header_names=None,
        )
        self.assertIsNone(record)


class ExtractionFailureIsolationTests(unittest.TestCase):
    """Requirement: a table extraction exception must not terminate the document import."""

    def test_vector_extraction_exception_is_caught_and_returns_no_tables(self) -> None:
        page = mock.Mock()
        page.find_tables.side_effect = RuntimeError("boom")
        records = table_extractor.extract_vector_tables(page, "doc-1", 1)
        self.assertEqual(records, [])

    def test_ocr_unavailable_is_reported_without_raising(self) -> None:
        with mock.patch.object(
            table_extractor, "ocr_table_from_image", side_effect=table_extractor.TesseractUnavailableError("no tesseract")
        ):
            records, ocr_unavailable = table_extractor.extract_ocr_tables(
                "doc-1",
                1,
                fitz.Rect(0, 0, 600, 800),
                [{"path": Path("does-not-matter.png"), "width": 1000, "height": 500, "bbox": None}],
            )
        self.assertEqual(records, [])
        self.assertTrue(ocr_unavailable)

    def test_extract_pdf_survives_a_table_extraction_exception(self) -> None:
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Just a page of ordinary prose text.")
        with _tmp_pdf(doc) as pdf_path, mock.patch.object(
            pdf_extractor, "extract_page_tables", side_effect=RuntimeError("simulated table extractor crash")
        ):
            result = pdf_extractor.extract_pdf(pdf_path, output_root=pdf_path.parent / "output")

        self.assertEqual(result.pages_processed, 1)
        self.assertEqual(result.tables_detected, 0)
        self.assertEqual(result.table_extraction_failures, 1)
        self.assertEqual(len(result.page_errors), 1)
        self.assertIn("Could not extract tables", result.page_errors[0]["error"])


class _tmp_pdf:
    """Minimal context manager: saves an in-memory fitz.Document to a temp file and cleans up."""

    def __init__(self, doc: fitz.Document) -> None:
        self._doc = doc
        self._dir = None

    def __enter__(self) -> Path:
        import tempfile

        self._dir = tempfile.mkdtemp()
        path = Path(self._dir) / "sample.pdf"
        self._doc.save(path)
        self._doc.close()
        return path

    def __exit__(self, *exc_info: object) -> None:
        import shutil

        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
