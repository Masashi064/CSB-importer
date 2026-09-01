from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from csb_events_table import (  # noqa: E402
    classify_and_parse_tables,
    looks_like_accidental_release_events,
    parse_accidental_release_events,
    parse_date_cell,
    parse_decimal_cell,
    parse_int_cell,
    reconcile_totals,
    split_city_state,
)
from models import TableRecord  # noqa: E402

HEADERS = [
    "Number",
    "Incident Date",
    "Company",
    "City",
    "State",
    "Fatality",
    "Serious Injury",
    "Substantial Property Damage ($ Million)",
]


def make_table(rows: list[list[str | None]], *, title: str | None = "Accidental Release Events") -> TableRecord:
    return TableRecord(
        document_id="doc-1",
        page_number=4,
        table_index=0,
        table_type="generic",
        extraction_method="tesseract_ocr",
        headers=list(HEADERS),
        rows=rows,
        title=title,
    )


# A representative slice matching the real CSB volume 1 / volume 4 layouts: blank fatality and
# injury cells, a decimal damage value, a large damage value, a full state name, a state
# abbreviation, a header row repeated mid-table, a broken row, and the source Total row.
REPRESENTATIVE_ROWS: list[list[str | None]] = [
    ["1", "2020-04-10", "Valero Meraux Refinery", "Meraux", "Louisiana", None, "1", "5.15"],
    ["2", "2020-04-11", "LACC", "Westlake", "Louisiana", None, "1", None],
    ["7", "2023-01-30", "Northrop Grumman", "Magna", "UT", "2", None, None],
    ["16", "2023-05-15", "Marathon Petroleum", "Texas City", "Texas", "1", None, "829"],
    ["23", "2023-04-08", "Flint Hills Resources Refinery", "Rosemount", "Minnesota", None, None, "2.235"],
    HEADERS,  # header row mistakenly repeated mid-table (OCR duplication) -- must be rejected
    [None, None, None, "Some City", "Some State", None, None, None],  # broken: no date, no company
    # Total row consistent with the 5 sample incidents above (this is a representative slice,
    # not the full real 26-row table, so the total is derived from these rows, not Volume 1's
    # real published total): fatality 2+1=3, serious injury 1+1=2, damage 5.15+829+2.235=836.385.
    ["Total", None, None, None, None, "3", "2", "836.385"],
]


class ClassificationTests(unittest.TestCase):
    def test_recognizes_table_from_title_and_columns(self) -> None:
        table = make_table(REPRESENTATIVE_ROWS)
        self.assertTrue(looks_like_accidental_release_events(table))

    def test_does_not_rely_on_title_alone(self) -> None:
        unrelated = TableRecord(
            document_id="doc-1",
            page_number=9,
            table_index=0,
            table_type="generic",
            extraction_method="pymupdf_vector",
            headers=["Equipment", "Damage", "Status"],
            rows=[["Heat Exchanger E-101", "Severe fire damage", "Destroyed"]],
            title="Accidental Release Events",  # misleading title, wrong columns
        )
        self.assertFalse(looks_like_accidental_release_events(unrelated))

    def test_recognizes_from_columns_even_with_no_or_mangled_title(self) -> None:
        table = make_table(REPRESENTATIVE_ROWS, title="Accdental Relese Evnts")
        self.assertTrue(looks_like_accidental_release_events(table))

    def test_rejects_unrelated_table_with_similar_column_count(self) -> None:
        table = TableRecord(
            document_id="doc-1",
            page_number=12,
            table_index=1,
            table_type="generic",
            extraction_method="pymupdf_vector",
            headers=["Parameter", "Value"],
            rows=[["Pressure", "150 psig"], ["Temperature", "320F"]],
            title=None,
        )
        self.assertFalse(looks_like_accidental_release_events(table))


class CellParsingTests(unittest.TestCase):
    def test_blank_numeric_cells_become_none_not_zero(self) -> None:
        self.assertIsNone(parse_int_cell(None))
        self.assertIsNone(parse_int_cell(""))
        self.assertEqual(parse_int_cell("2"), 2)

    def test_decimal_damage_values_preserved(self) -> None:
        self.assertEqual(parse_decimal_cell("2.235"), 2.235)
        self.assertEqual(parse_decimal_cell("5.15"), 5.15)

    def test_large_damage_values_preserved(self) -> None:
        self.assertEqual(parse_decimal_cell("930"), 930.0)
        self.assertEqual(parse_decimal_cell("1006"), 1006.0)

    def test_iso_date_parses_and_keeps_raw(self) -> None:
        iso, raw = parse_date_cell("2020-04-10")
        self.assertEqual(iso, "2020-04-10")
        self.assertEqual(raw, "2020-04-10")

    def test_unparseable_date_keeps_raw_without_iso(self) -> None:
        iso, raw = parse_date_cell("not a date")
        self.assertIsNone(iso)
        self.assertEqual(raw, "not a date")


class SplitCityStateTests(unittest.TestCase):
    """Real CSB table images sometimes render City and State close enough together that OCR
    column detection merges them into a single column (see Volumes 1, 2, and 4). Since the
    merged cell's trailing token(s) are always a full US state name or two-letter code, they can
    be split back apart deterministically."""

    def test_splits_full_state_name(self) -> None:
        self.assertEqual(split_city_state("Meraux Louisiana"), ("Meraux", "Louisiana"))

    def test_splits_multi_word_state_name(self) -> None:
        self.assertEqual(split_city_state("Watford North Dakota"), ("Watford", "North Dakota"))

    def test_splits_state_abbreviation(self) -> None:
        self.assertEqual(split_city_state("Burns Harbor IN"), ("Burns Harbor", "IN"))

    def test_multi_word_city_is_preserved(self) -> None:
        self.assertEqual(split_city_state("Point Comfort Texas"), ("Point Comfort", "Texas"))

    def test_strips_ocr_junk_before_splitting(self) -> None:
        self.assertEqual(split_city_state("Point Comfort Texas,"), ("Point Comfort", "Texas"))

    def test_state_only_cell_yields_no_city(self) -> None:
        self.assertEqual(split_city_state("New Mexico"), (None, "New Mexico"))

    def test_no_recognizable_state_leaves_value_entirely_in_city(self) -> None:
        self.assertEqual(split_city_state("Rockton"), ("Rockton", None))

    def test_none_and_empty_input(self) -> None:
        self.assertEqual(split_city_state(None), (None, None))
        self.assertEqual(split_city_state("   "), (None, None))


class ParseAccidentalReleaseEventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.table = make_table(REPRESENTATIVE_ROWS)
        self.parsed = parse_accidental_release_events(self.table)

    def test_five_legitimate_incidents_are_kept(self) -> None:
        self.assertEqual(len(self.parsed["rows"]), 5)

    def test_blank_cells_are_none_not_zero(self) -> None:
        valero = next(row for row in self.parsed["rows"] if row["company"] == "Valero Meraux Refinery")
        self.assertIsNone(valero["fatality"])
        self.assertEqual(valero["serious_injury"], 1)
        self.assertEqual(valero["substantial_property_damage_musd"], 5.15)

    def test_state_abbreviation_is_preserved_not_normalized(self) -> None:
        northrop = next(row for row in self.parsed["rows"] if row["company"] == "Northrop Grumman")
        self.assertEqual(northrop["state"], "UT")

    def test_full_state_name_is_preserved(self) -> None:
        valero = next(row for row in self.parsed["rows"] if row["company"] == "Valero Meraux Refinery")
        self.assertEqual(valero["state"], "Louisiana")

    def test_total_row_is_not_treated_as_an_incident(self) -> None:
        companies = [row["company"] for row in self.parsed["rows"]]
        self.assertNotIn("Total", companies)
        self.assertNotIn(None, [row["company"] for row in self.parsed["rows"]])

    def test_total_row_becomes_summary(self) -> None:
        self.assertIsNotNone(self.parsed["summary"])
        self.assertEqual(self.parsed["summary"]["fatality"], 3)
        self.assertEqual(self.parsed["summary"]["serious_injury"], 2)
        self.assertEqual(self.parsed["summary"]["substantial_property_damage_musd"], 836.385)

    def test_header_row_repeated_mid_table_is_rejected_not_parsed(self) -> None:
        reasons = [item["reason"] for item in self.parsed["rejected_rows"]]
        self.assertIn("header_row_repeated", reasons)

    def test_row_missing_date_and_company_is_rejected(self) -> None:
        reasons = [item["reason"] for item in self.parsed["rejected_rows"]]
        self.assertIn("missing_incident_date_and_company", reasons)

    def test_legitimate_incident_with_all_optional_fields_blank_is_kept(self) -> None:
        lacc = next(row for row in self.parsed["rows"] if row["company"] == "LACC")
        self.assertIsNone(lacc["fatality"])
        self.assertIsNone(lacc["substantial_property_damage_musd"])
        self.assertEqual(lacc["city"], "Westlake")


class MergedCityStateColumnTests(unittest.TestCase):
    """When OCR merges the City and State header cells into one column (no separate "State"
    header survives), map_headers has nowhere to put "state" and parse_accidental_release_events
    must recover it from the merged "city" column instead of silently losing it."""

    def setUp(self) -> None:
        headers = list(HEADERS)
        headers[3] = "City State"  # merged header text, as real OCR produced for Volumes 1/2/4
        headers[4] = None
        rows = [
            ["1", "2020-04-10", "Valero Meraux Refinery", "Meraux Louisiana", None, None, "1", "5.15"],
            ["2", "2020-12-03", "Formosa Plastics Corporation", "Point Comfort Texas,", None, None, "1", None],
        ]
        from dataclasses import replace

        self.table = replace(make_table(rows, title="Accidental Release Events"), headers=headers)
        self.parsed = parse_accidental_release_events(self.table)

    def test_still_recognized_as_the_table(self) -> None:
        self.assertTrue(looks_like_accidental_release_events(self.table))

    def test_city_and_state_are_recovered_from_the_merged_column(self) -> None:
        valero = next(row for row in self.parsed["rows"] if row["company"] == "Valero Meraux Refinery")
        self.assertEqual(valero["city"], "Meraux")
        self.assertEqual(valero["state"], "Louisiana")

    def test_ocr_trailing_comma_does_not_break_the_split(self) -> None:
        formosa = next(row for row in self.parsed["rows"] if "Formosa" in row["company"])
        self.assertEqual(formosa["city"], "Point Comfort")
        self.assertEqual(formosa["state"], "Texas")


class OcrArtifactCleanupTests(unittest.TestCase):
    """Real OCR output occasionally attaches stray glyphs to otherwise-correct cells (a leading
    curly quote, a trailing colon/comma, a fused pipe from a misread gridline). These must be
    stripped so downstream consumers see the real value, not the artifact."""

    def test_leading_curly_quote_is_stripped_from_company(self) -> None:
        rows = [["9", "2022-12-24", "‘Suncor Energy", "Commerce City", "Colorado", None, "1", "40"]]
        table = make_table(rows)
        parsed = parse_accidental_release_events(table)
        self.assertEqual(parsed["rows"][0]["company"], "Suncor Energy")

    def test_trailing_colon_is_stripped_from_company(self) -> None:
        rows = [["10", "2023-01-07", "Tyson Foods:", "Perry", "Iowa", None, "1", None]]
        table = make_table(rows)
        parsed = parse_accidental_release_events(table)
        self.assertEqual(parsed["rows"][0]["company"], "Tyson Foods")

    def test_fused_trailing_glyphs_do_not_block_number_parsing(self) -> None:
        rows = [["24__|", "2023-05-04", "Polycarbon Industries", "Newburyport", "Massachusetts", "1", None, "48"]]
        table = make_table(rows)
        parsed = parse_accidental_release_events(table)
        self.assertEqual(parsed["rows"][0]["number"], 24)


class ReconciliationTests(unittest.TestCase):
    def test_matching_totals_produce_no_warning(self) -> None:
        table = make_table(REPRESENTATIVE_ROWS)
        parsed = parse_accidental_release_events(table)
        warnings = reconcile_totals(parsed, document="vol1.pdf", page=4)
        self.assertEqual(warnings, [])

    def test_mismatched_total_produces_a_warning_in_the_expected_format(self) -> None:
        rows = [row[:] for row in REPRESENTATIVE_ROWS]
        rows[-1] = ["Total", None, None, None, None, "3", "2", "999"]  # only damage total is wrong
        table = make_table(rows)
        parsed = parse_accidental_release_events(table)
        warnings = reconcile_totals(parsed, document="vol1.pdf", page=4)
        self.assertEqual(len(warnings), 1)
        self.assertIn("WARNING accidental_release_events total mismatch", warnings[0])
        self.assertIn("document=vol1.pdf", warnings[0])
        self.assertIn("page=4", warnings[0])
        self.assertIn("field=substantial_property_damage_musd", warnings[0])
        self.assertIn("source_total=999", warnings[0])

    def test_mismatch_is_a_warning_not_an_exception(self) -> None:
        rows = [row[:] for row in REPRESENTATIVE_ROWS]
        rows[-1] = ["Total", None, None, None, None, "999", "2", "836.385"]  # only fatality total is wrong
        table = make_table(rows)
        parsed = parse_accidental_release_events(table)
        try:
            reconcile_totals(parsed, document="vol1.pdf", page=4)
        except Exception as exc:  # pragma: no cover - the point of the test is that this never happens
            self.fail(f"reconcile_totals raised unexpectedly: {exc}")


class ClassifyAndParseTablesTests(unittest.TestCase):
    def test_raw_headers_and_rows_survive_untouched_alongside_parsed(self) -> None:
        table = make_table(REPRESENTATIVE_ROWS)
        updated, warnings = classify_and_parse_tables([table], document_label="vol1.pdf")
        self.assertEqual(len(updated), 1)
        result = updated[0]
        self.assertEqual(result.table_type, "accidental_release_events")
        self.assertEqual(result.headers, HEADERS)
        self.assertEqual(result.rows, REPRESENTATIVE_ROWS)
        self.assertIsNotNone(result.parsed)
        self.assertEqual(warnings, [])

    def test_non_matching_generic_table_is_left_untouched(self) -> None:
        table = TableRecord(
            document_id="doc-1",
            page_number=24,
            table_index=1,
            table_type="generic",
            extraction_method="pymupdf_vector",
            headers=["Equipment", "Damage", "Status"],
            rows=[["Heat Exchanger E-101", "Severe fire damage", "Destroyed"]],
            title="Table 2. Equipment Damage",
        )
        updated, warnings = classify_and_parse_tables([table], document_label="vol1.pdf")
        self.assertEqual(updated[0].table_type, "generic")
        self.assertIsNone(updated[0].parsed)
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
