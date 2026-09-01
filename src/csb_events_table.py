from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Any

from models import TableRecord

TABLE_TYPE = "accidental_release_events"

# Ordered so a more specific phrase ("serious injury") is checked before a shorter one that
# could otherwise steal the match (kept simple: each field's keywords are only tried against
# columns not already claimed by an earlier field).
HEADER_KEYWORDS: dict[str, list[str]] = {
    # "incident" is included on its own because OCR of the real CSB table images was observed to
    # reliably read the "Incident Date" header as "Incident ate" (dropping the D of "Date"); no
    # other column header contains "incident", so it is a safe fallback signal.
    "incident_date": ["incident date", "date", "incident"],
    "serious_injury": ["serious injury", "serious injuries"],
    "fatality": ["fatality", "fatalities"],
    "substantial_property_damage_musd": ["property damage", "substantial property", "damage"],
    "number": ["number", "no."],
    "company": ["company"],
    "city": ["city"],
    "state": ["state"],
}
REQUIRED_FIELDS = {"incident_date", "company"}
STRUCTURE_FIELDS = {"city", "state", "fatality", "serious_injury", "substantial_property_damage_musd", "number"}
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

# Real CSB table images render City and State as two narrow, adjacent columns; the OCR column
# detector (table_extractor.infer_column_bands_from_rows) occasionally fails to find a large
# enough gap between them and merges both into a single detected column, whose header text then
# contains both "city" and "state" keywords. map_headers's first-claim-wins matching then assigns
# that one column to "city" and leaves "state" unmapped, so every state value would otherwise be
# silently lost. Since the values in this closed-form column are always either a full US state
# name or a two-letter USPS code, a merged "City State" cell can be split back apart
# deterministically by matching a known state name/abbreviation as its trailing token(s).
US_STATE_NAMES = [
    "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut",
    "Delaware", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa",
    "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan",
    "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada",
    "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina",
    "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island",
    "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah", "Vermont",
    "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming",
    "District of Columbia",
]
# Longest names first so "West Virginia" is tried before a shorter name could match part of it.
US_STATE_NAMES_BY_LENGTH = sorted(US_STATE_NAMES, key=len, reverse=True)
US_STATE_ABBREVIATIONS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
}

# OCR of these table images occasionally attaches stray artifacts to an otherwise-correct word:
# a leading curly-quote glyph (e.g. "'Suncor Energy"), a trailing colon or comma (e.g. "Tyson
# Foods:", "Point Comfort Texas,"), or a fused pipe/underscore from a misread gridline (e.g.
# "2023-02-11_|"). None of these characters are ever legitimate at the edge of a company, city,
# state, or number cell in this table, so they are safe to strip unconditionally from both ends.
OCR_JUNK_EDGE_RE = re.compile(r"^[\s'‘’\"|_~,:.]+|[\s'‘’\"|_~,:.]+$")


def _strip_ocr_junk(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = OCR_JUNK_EDGE_RE.sub("", text)
    return cleaned or None


def split_city_state(value: str | None) -> tuple[str | None, str | None]:
    """Split a merged "City State" OCR cell back into (city, state).

    Only trusted to find a state that exactly matches the closed set of US state names/
    abbreviations; anything else is left entirely in `city` rather than guessed at.
    """
    text = _strip_ocr_junk(value)
    if not text:
        return None, None

    for name in US_STATE_NAMES_BY_LENGTH:
        if len(text) < len(name):
            continue
        candidate = text[len(text) - len(name):]
        if candidate.lower() != name.lower():
            continue
        boundary = len(text) - len(name)
        if boundary > 0 and not text[boundary - 1].isspace():
            continue
        city = _strip_ocr_junk(text[:boundary])
        return city, candidate

    tokens = text.split()
    if len(tokens) >= 1 and tokens[-1].upper() in US_STATE_ABBREVIATIONS:
        city = _strip_ocr_junk(" ".join(tokens[:-1]))
        return city, tokens[-1]

    return text, None


def map_headers(headers: list[str | None] | None) -> dict[int, str]:
    """Map column index -> canonical field name using fuzzy, order-independent header matching."""
    mapping: dict[int, str] = {}
    if not headers:
        return mapping
    claimed: set[str] = set()
    for field, keywords in HEADER_KEYWORDS.items():
        for index, raw in enumerate(headers):
            if index in mapping or not raw:
                continue
            if any(keyword in raw.lower() for keyword in keywords):
                mapping[index] = field
                claimed.add(field)
                break
    return mapping


def looks_like_accidental_release_events(table: TableRecord) -> bool:
    """Title is a strong signal but never sufficient alone; column structure must also match
    (Requirement 5), so an unrelated table that happens to be titled similarly is not misread,
    and a real table whose title OCR'd poorly is still recognized from its columns."""
    header_map = map_headers(table.headers)
    matched_fields = set(header_map.values())
    if not REQUIRED_FIELDS.issubset(matched_fields):
        return False
    structure_strength = len(matched_fields & STRUCTURE_FIELDS)
    if structure_strength < 3:
        return False
    title_match = bool(table.title) and "accidental release events" in table.title.lower()
    return title_match or len(matched_fields) >= 6


def parse_int_cell(value: str | None) -> int | None:
    if value is None:
        return None
    cleaned = _strip_ocr_junk(value.replace(",", "")) or ""
    if not cleaned or not re.fullmatch(r"-?\d+", cleaned):
        return None
    return int(cleaned)


def parse_decimal_cell(value: str | None) -> float | None:
    if value is None:
        return None
    cleaned = _strip_ocr_junk(value.replace(",", "").replace("$", "")) or ""
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_date_cell(value: str | None) -> tuple[str | None, str | None]:
    """Returns (iso_date_or_None, raw_value_or_None). The raw value is always preserved."""
    if value is None:
        return None, None
    cleaned = value.strip()
    if not cleaned:
        return None, None
    match = DATE_RE.match(cleaned)
    if match:
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day).isoformat(), cleaned
        except ValueError:
            return None, cleaned
    try:
        return date.fromisoformat(cleaned).isoformat(), cleaned
    except ValueError:
        return None, cleaned


def _row_value(raw_row: list[str | None], header_map: dict[int, str], field: str) -> str | None:
    for index, mapped_field in header_map.items():
        if mapped_field == field and index < len(raw_row):
            return raw_row[index]
    return None


def _is_total_row(raw_row: list[str | None], header_map: dict[int, str]) -> bool:
    # Checks every cell, not just the columns mapped to "company"/"number": OCR column-banding
    # can land the "Total" label under whichever column it happens to be positioned near in the
    # source image, so anchoring only to specific fields would miss it.
    del header_map
    return any(cell and re.search(r"\btotal\b", cell, re.IGNORECASE) for cell in raw_row)


def _is_header_echo_row(raw_row: list[str | None], header_map: dict[int, str]) -> bool:
    company = _row_value(raw_row, header_map, "company") or ""
    return company.strip().lower() == "company"


def parse_accidental_release_events(table: TableRecord) -> dict[str, Any]:
    """Normalize a generic TableRecord recognized as an Accidental Release Events table.

    Returns the normalized incident rows, the source Total row as `summary` (never as an
    incident), rows rejected as broken/non-incident with a reason, and totals calculated from
    the parsed rows for reconciliation against `summary`.
    """
    header_map = map_headers(table.headers)
    rows_out: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None

    for raw_row in table.rows:
        if _is_total_row(raw_row, header_map):
            summary = {
                "fatality": parse_int_cell(_row_value(raw_row, header_map, "fatality")),
                "serious_injury": parse_int_cell(_row_value(raw_row, header_map, "serious_injury")),
                "substantial_property_damage_musd": parse_decimal_cell(
                    _row_value(raw_row, header_map, "substantial_property_damage_musd")
                ),
                "raw_row": raw_row,
            }
            continue

        if _is_header_echo_row(raw_row, header_map):
            rejected.append({"reason": "header_row_repeated", "raw_row": raw_row})
            continue

        company = _strip_ocr_junk(_row_value(raw_row, header_map, "company"))
        incident_date_iso, incident_date_raw = parse_date_cell(_row_value(raw_row, header_map, "incident_date"))

        # Requirement 8: reject only when BOTH identifying fields are missing; a legitimate
        # incident with blank optional fatality/injury/damage must still be kept.
        if not incident_date_iso and not company:
            rejected.append({"reason": "missing_incident_date_and_company", "raw_row": raw_row})
            continue

        if "state" in header_map.values():
            city = _strip_ocr_junk(_row_value(raw_row, header_map, "city"))
            state = _strip_ocr_junk(_row_value(raw_row, header_map, "state"))
        else:
            # OCR merged the City and State columns into one (see split_city_state); recover
            # both from the single "city"-mapped column instead of silently losing state.
            city, state = split_city_state(_row_value(raw_row, header_map, "city"))

        rows_out.append(
            {
                "number": parse_int_cell(_row_value(raw_row, header_map, "number")),
                "incident_date": incident_date_iso,
                "incident_date_raw": incident_date_raw,
                "company": company,
                "city": city,
                "state": state,
                "fatality": parse_int_cell(_row_value(raw_row, header_map, "fatality")),
                "serious_injury": parse_int_cell(_row_value(raw_row, header_map, "serious_injury")),
                "substantial_property_damage_musd": parse_decimal_cell(
                    _row_value(raw_row, header_map, "substantial_property_damage_musd")
                ),
                "raw_row": raw_row,
            }
        )

    calculated_totals = {
        "fatality": sum(row["fatality"] or 0 for row in rows_out),
        "serious_injury": sum(row["serious_injury"] or 0 for row in rows_out),
        "substantial_property_damage_musd": round(
            sum(row["substantial_property_damage_musd"] or 0 for row in rows_out), 3
        ),
    }

    return {
        "rows": rows_out,
        "summary": summary,
        "calculated_totals": calculated_totals,
        "rejected_rows": rejected,
        "header_map": {str(index): field for index, field in header_map.items()},
    }


DAMAGE_TOLERANCE_MUSD = 0.05


def reconcile_totals(parsed: dict[str, Any], *, document: str, page: int | str) -> list[str]:
    """Compare calculated totals against the source Total row; returns warning strings in the
    exact format requested, one per mismatched field. Never raises -- callers should log these
    and continue (Requirement 10: a mismatch is a warning, not an import failure)."""
    summary = parsed.get("summary")
    if not summary:
        return []
    calculated = parsed["calculated_totals"]
    tolerances = {"fatality": 0, "serious_injury": 0, "substantial_property_damage_musd": DAMAGE_TOLERANCE_MUSD}
    warnings: list[str] = []
    for field, tolerance in tolerances.items():
        source_total = summary.get(field)
        if source_total is None:
            continue
        calculated_total = calculated.get(field) or 0
        if abs(calculated_total - source_total) > tolerance:
            warnings.append(
                "WARNING accidental_release_events total mismatch: "
                f"document={document} page={page} field={field} "
                f"source_total={source_total} calculated_total={calculated_total}"
            )
    return warnings


def classify_and_parse_tables(tables: list[TableRecord], *, document_label: str) -> tuple[list[TableRecord], list[str]]:
    """Run the Accidental Release Events classifier over every generically-extracted table on a
    page. Matching tables get table_type + parsed populated; everything else passes through
    unchanged. The raw headers/rows on the TableRecord are never replaced (Requirement 7)."""
    updated: list[TableRecord] = []
    warnings: list[str] = []
    for table in tables:
        if table.table_type == "generic" and looks_like_accidental_release_events(table):
            parsed = parse_accidental_release_events(table)
            warnings.extend(reconcile_totals(parsed, document=document_label, page=table.page_number))
            table = replace(table, table_type=TABLE_TYPE, parsed=parsed)
        updated.append(table)
    return updated, warnings
