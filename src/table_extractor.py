from __future__ import annotations

import re
from pathlib import Path
from statistics import median
from typing import Any

import fitz

from models import TableRecord

try:
    import pytesseract
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - Pillow is a hard dependency elsewhere; guards pytesseract only
    pytesseract = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]


class TesseractUnavailableError(RuntimeError):
    """Raised when OCR-based table extraction cannot run because Tesseract is not installed."""


# Below this fraction of non-empty cells, a detected grid is more likely a text-layout
# artifact than a real table (Requirement 9: avoid false positives without excessive heuristics).
MIN_FILLED_CELL_RATIO = 0.15
MIN_OCR_IMAGE_WIDTH = 300
MIN_OCR_IMAGE_HEIGHT = 100
FULL_BLEED_COVERAGE_RATIO = 0.9
MIN_OCR_WORD_CONFIDENCE = 40.0

# A "word" that is nothing but separator/rule glyphs (most commonly a stray "|" where Tesseract
# mistook a faint column gridline crossing a text row for a pipe character) carries no cell
# content, but if left in as a normal word it sits between two real cells with small gaps on
# both sides -- shrinking what should be one large inter-column gap into two small ones. Column
# detection (_word_spans) then fails to see a gap at all and fuses the two real columns into one
# band for every row, which cascades through infer_column_bands_from_rows and can merge most of
# a table's columns from a single bad row. These tokens are dropped before any row/column
# clustering happens rather than cleaned up afterwards, so they can never poison a gap.
STRAY_GLYPH_RE = re.compile(r"^[|_~]+$")


def normalize_cell(value: Any) -> str | None:
    """Collapse whitespace and turn genuinely empty cells into None rather than "" or a placeholder."""
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def is_plausible_table(headers: list[str | None] | None, rows: list[list[str | None]]) -> bool:
    """Reject obvious false positives: single-cell blobs, one column, or almost entirely empty grids."""
    all_rows: list[list[str | None]] = ([headers] if headers else []) + list(rows)
    if len(all_rows) < 2:
        return False
    column_count = max((len(row) for row in all_rows), default=0)
    if column_count < 2:
        return False
    total_cells = sum(len(row) for row in all_rows)
    if total_cells == 0:
        return False
    filled_cells = sum(1 for row in all_rows for cell in row if cell not in (None, ""))
    if filled_cells <= 1:
        return False
    if filled_cells / total_cells < MIN_FILLED_CELL_RATIO:
        return False
    return True


def assemble_table_record(
    *,
    document_id: str,
    page_number: int,
    table_index: int,
    raw_rows: list[list[Any]],
    extraction_method: str,
    header_names: list[Any] | None = None,
    header_is_first_row: bool = False,
    title: str | None = None,
    bbox: list[float] | None = None,
    metadata: dict[str, Any] | None = None,
) -> TableRecord | None:
    """Normalize raw extracted rows into a TableRecord, or return None if the table is implausible.

    This is the single place that decides header handling and validation, shared by every
    extraction method (vector, OCR) so the header/no-header and empty-cell rules stay consistent.
    """
    normalized_rows = [[normalize_cell(cell) for cell in row] for row in raw_rows]
    normalized_rows = [row for row in normalized_rows if any(cell is not None for cell in row)]

    headers: list[str | None] | None = None
    data_rows = normalized_rows
    if header_names:
        candidate_headers = [normalize_cell(name) for name in header_names]
        if any(candidate_headers):
            headers = candidate_headers
            if header_is_first_row and data_rows and data_rows[0] == headers:
                data_rows = data_rows[1:]

    if not is_plausible_table(headers, data_rows):
        return None

    return TableRecord(
        document_id=document_id,
        page_number=page_number,
        table_index=table_index,
        table_type="generic",
        extraction_method=extraction_method,
        headers=headers,
        rows=data_rows,
        title=normalize_cell(title),
        bbox=bbox,
        metadata=metadata or {},
    )


def extract_vector_tables(page: fitz.Page, document_id: str, page_number: int, start_index: int = 0) -> list[TableRecord]:
    """Detect tables drawn with real vector/text structure (ruled lines, aligned text columns)."""
    try:
        found = page.find_tables()
    except Exception:
        return []

    records: list[TableRecord] = []
    for table in found.tables:
        try:
            raw_rows = table.extract()
        except Exception:
            continue
        if not raw_rows:
            continue

        header = getattr(table, "header", None)
        header_names = list(header.names) if header is not None and header.names else None
        header_is_first_row = bool(header is not None and not getattr(header, "external", True))

        record = assemble_table_record(
            document_id=document_id,
            page_number=page_number,
            table_index=start_index + len(records),
            raw_rows=raw_rows,
            extraction_method="pymupdf_vector",
            header_names=header_names,
            header_is_first_row=header_is_first_row,
            bbox=[round(value, 2) for value in table.bbox] if getattr(table, "bbox", None) else None,
            metadata={"column_count": len(raw_rows[0]) if raw_rows else 0},
        )
        if record is not None:
            records.append(record)
    return records


def is_ocr_table_candidate(
    width: int | None, height: int | None, page_rect: fitz.Rect, bbox: list[float] | None = None
) -> bool:
    if not width or not height:
        return False
    if width < MIN_OCR_IMAGE_WIDTH or height < MIN_OCR_IMAGE_HEIGHT:
        return False
    # A near full-bleed image (cover art, full-page background) is very unlikely to be a data
    # table. This must compare the image's placement on the page (`bbox`, in PDF points, the same
    # unit as `page_rect`) rather than its raster pixel dimensions: a table image commonly has
    # more pixels than the page has points (e.g. a modest half-page table rendered at a couple
    # hundred DPI), so comparing pixels to points directly produces coverage ratios well over 1.0
    # for perfectly ordinary, non-full-bleed table images and would wrongly discard them. Without
    # a bbox there is no reliable way to make this comparison, so the image is not excluded on
    # this basis alone (a false negative here only costs one wasted OCR attempt, whereas a false
    # positive silently drops a real table).
    if bbox:
        image_rect = fitz.Rect(bbox)
        if (
            image_rect.width / page_rect.width > FULL_BLEED_COVERAGE_RATIO
            and image_rect.height / page_rect.height > FULL_BLEED_COVERAGE_RATIO
        ):
            return False
    return True


def _ocr_pass(image: "Image.Image", polarity: str) -> list[dict[str, Any]]:
    # --psm 4 ("assume a single column of text of variable sizes") segments this kind of dense,
    # tightly-row-packed table into clean per-row text lines far more reliably than the default
    # automatic page segmentation, which was observed to merge adjacent rows on real CSB tables.
    data = pytesseract.image_to_data(image, config="--psm 4", output_type=pytesseract.Output.DICT)
    words: list[dict[str, Any]] = []
    for i in range(len(data.get("text", []))):
        text = (data["text"][i] or "").strip()
        if not text or STRAY_GLYPH_RE.match(text):
            continue
        try:
            confidence = float(data["conf"][i])
        except (TypeError, ValueError):
            confidence = -1.0
        if confidence < MIN_OCR_WORD_CONFIDENCE:
            continue
        words.append(
            {
                "text": text,
                "left": float(data["left"][i]),
                "top": float(data["top"][i]),
                "width": float(data["width"][i]),
                "height": float(data["height"][i]),
                "polarity": polarity,
                # Tesseract's own line segmentation, used to group words into rows -- more
                # reliable than re-deriving line breaks from raw word bounding boxes, whose
                # reported heights can be inflated for marginal reads.
                "line_key": (data["block_num"][i], data["par_num"][i], data["line_num"][i]),
            }
        )
    return words


def ocr_words(image_path: Path) -> list[dict[str, Any]]:
    """OCR the image twice -- once as-is, once color-inverted -- and keep only high-confidence
    words from each. Real table exports commonly style the header row as light text on a dark
    fill and the body as dark text on a light fill; Tesseract reads whichever polarity matches
    well and produces low-confidence noise for the other, so this recovers both reliably without
    needing to know in advance which rows are which. Each word is tagged with which pass found
    it ("dark_on_light" / "light_on_dark"), which is later used to separate header/title text
    from data rows far more reliably than a position-only guess.
    """
    if pytesseract is None or Image is None or ImageOps is None:
        raise TesseractUnavailableError("pytesseract and/or Pillow are not installed")
    try:
        with Image.open(image_path) as opened:
            rgb = opened.convert("RGB")
            words = _ocr_pass(rgb, "dark_on_light")
            words += _ocr_pass(ImageOps.invert(rgb), "light_on_dark")
    except pytesseract.TesseractNotFoundError as exc:
        raise TesseractUnavailableError("Tesseract binary is not installed or not on PATH") from exc
    except Exception as exc:
        raise TesseractUnavailableError(str(exc)) from exc
    return words


def cluster_rows(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group OCR words into rows using Tesseract's own line segmentation (falling back to
    vertical-center proximity for words that were not produced by _ocr_pass, e.g. in tests)."""
    if not words:
        return []
    if all("line_key" in word for word in words):
        groups: dict[Any, list[dict[str, Any]]] = {}
        for word in words:
            groups.setdefault(word["line_key"], []).append(word)
        ordered_keys = sorted(groups, key=lambda key: min(w["top"] for w in groups[key]))
        rows = [groups[key] for key in ordered_keys]
    else:
        heights = [word["height"] for word in words if word["height"] > 0]
        tolerance = max(6.0, median(heights) * 0.6) if heights else 8.0
        ordered = sorted(words, key=lambda word: (word["top"], word["left"]))
        rows = []
        row_center: float | None = None
        for word in ordered:
            center = word["top"] + word["height"] / 2
            if rows and row_center is not None and abs(center - row_center) > tolerance:
                rows.append([])
                row_center = None
            if not rows:
                rows.append([])
            rows[-1].append(word)
            centers = [w["top"] + w["height"] / 2 for w in rows[-1]]
            row_center = sum(centers) / len(centers)

    for row in rows:
        row.sort(key=lambda word: word["left"])
    return rows


def infer_column_bands(row: list[dict[str, Any]], page_width: float, gap_ratio: float = 2.2) -> list[tuple[float, float]]:
    """Cluster one row's words into column groups using horizontal gap size, then widen each
    group into a band that also covers the empty space up to its neighbors, so later rows can
    place a word in the correct column purely by x-position even when earlier columns are blank."""
    return _bands_from_spans(_word_spans(row, gap_ratio), page_width)


def infer_column_bands_from_rows(
    rows: list[list[dict[str, Any]]], page_width: float, gap_ratio: float = 2.2
) -> list[tuple[float, float]]:
    """Derive column bands from the union of word extents across many rows rather than a single
    row. A single row can have two genuinely different columns sitting close enough together
    (e.g. a short state name right before a populated Fatality cell) to look like one column;
    across enough rows the true gap shows up somewhere, so the union is far more reliable than
    picking one "best" row."""
    all_spans = sorted((span for row in rows for span in _word_spans(row, gap_ratio)), key=lambda span: span[0])
    merged: list[tuple[float, float]] = []
    for left, right in all_spans:
        # Overlap-only merge here (not the wider per-row gap threshold): spans from different
        # rows should only be considered the same column if they actually overlap in x.
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return _bands_from_spans(merged, page_width)


def _word_spans(row: list[dict[str, Any]], gap_ratio: float = 2.2) -> list[tuple[float, float]]:
    if not row:
        return []
    widths = [word["width"] / max(1, len(word["text"])) for word in row if word["text"]]
    char_width = median(widths) if widths else 8.0
    threshold = max(16.0, char_width * gap_ratio)

    ordered = sorted(row, key=lambda word: word["left"])
    groups: list[list[dict[str, Any]]] = [[ordered[0]]]
    for previous, word in zip(ordered, ordered[1:]):
        gap = word["left"] - (previous["left"] + previous["width"])
        if gap > threshold:
            groups.append([word])
        else:
            groups[-1].append(word)
    return [(min(w["left"] for w in g), max(w["left"] + w["width"] for w in g)) for g in groups]


def _bands_from_spans(spans: list[tuple[float, float]], page_width: float) -> list[tuple[float, float]]:
    if not spans:
        return []
    bands: list[tuple[float, float]] = []
    for index, (left, right) in enumerate(spans):
        band_left = 0.0 if index == 0 else (spans[index - 1][1] + left) / 2
        band_right = page_width if index == len(spans) - 1 else (right + spans[index + 1][0]) / 2
        bands.append((band_left, band_right))
    return bands


def assign_row_to_bands(row: list[dict[str, Any]], bands: list[tuple[float, float]]) -> list[str | None]:
    cells: list[list[str]] = [[] for _ in bands]
    for word in row:
        center = word["left"] + word["width"] / 2
        index = next((i for i, (lo, hi) in enumerate(bands) if lo <= center < hi), None)
        if index is None:
            index = min(range(len(bands)), key=lambda i: abs(center - (bands[i][0] + bands[i][1]) / 2))
        cells[index].append(word["text"])
    return [normalize_cell(" ".join(parts)) if parts else None for parts in cells]


def ocr_table_from_image(image_path: Path) -> dict[str, Any] | None:
    """Best-effort reconstruction of a table's grid from OCR word boxes.

    Returns {"title": str|None, "headers": [...]|None, "rows": [[...], ...]} or None if the
    image does not look like it contains a multi-column grid. Raises TesseractUnavailableError
    if OCR itself cannot run (missing binary) so the caller can distinguish "no table here"
    from "could not check."
    """
    words = ocr_words(image_path)
    if not words:
        return None

    with Image.open(image_path) as opened:
        page_width = float(opened.width)

    data_words = [word for word in words if word["polarity"] == "dark_on_light"]
    header_words = [word for word in words if word["polarity"] == "light_on_dark"]

    data_rows = [row for row in cluster_rows(data_words) if row]
    if not data_rows:
        return None

    # Column bands come from the union of word positions across every data row (always single
    # physical lines), rather than the header, which is frequently wrapped across two or three
    # stacked lines in real tables and would scramble word order if merged naively. Using every
    # row rather than one "best" row avoids two adjacent columns being mistaken for one just
    # because they sat close together in whichever row happened to be picked.
    bands = infer_column_bands_from_rows(data_rows, page_width)
    if len(bands) < 2:
        return None

    header_lines = [line for line in cluster_rows(header_words) if line]
    title = None
    headers: list[str | None] | None = None
    if header_lines:
        scored_lines = [(line, assign_row_to_bands(line, bands)) for line in header_lines]
        title_parts: list[str] = []
        header_lines_by_column: list[list[str | None]] = []
        for line, cells in scored_lines:
            populated = sum(1 for cell in cells if cell)
            # A line that barely lands in any column band (a centered banner like "Accidental
            # Release Events") is the title; anything that spreads across several columns is a
            # (possibly wrapped) piece of the real header row.
            if populated <= 1 and not header_lines_by_column:
                title_parts.append(" ".join(word["text"] for word in sorted(line, key=lambda w: w["left"])))
            else:
                header_lines_by_column.append(cells)
        title = normalize_cell(" ".join(title_parts)) if title_parts else None
        if header_lines_by_column:
            headers = []
            for column_index in range(len(bands)):
                parts = [cells[column_index] for cells in header_lines_by_column if cells[column_index]]
                headers.append(normalize_cell(" ".join(parts)) if parts else None)

    rows = [assign_row_to_bands(row, bands) for row in data_rows]
    return {"title": title, "headers": headers, "rows": rows}


def extract_ocr_tables(
    document_id: str,
    page_number: int,
    page_rect: fitz.Rect,
    image_candidates: list[dict[str, Any]],
    start_index: int = 0,
) -> tuple[list[TableRecord], bool]:
    """image_candidates: [{"path": Path, "width": int, "height": int, "bbox": list[float]|None}, ...]

    Returns (records, ocr_unavailable). ocr_unavailable is True only when Tesseract itself could
    not run, so the caller can log one clear warning instead of a per-image failure.
    """
    records: list[TableRecord] = []
    ocr_unavailable = False
    for candidate in image_candidates:
        if not is_ocr_table_candidate(candidate.get("width"), candidate.get("height"), page_rect, candidate.get("bbox")):
            continue
        try:
            grid = ocr_table_from_image(candidate["path"])
        except TesseractUnavailableError:
            ocr_unavailable = True
            break
        if grid is None:
            continue
        record = assemble_table_record(
            document_id=document_id,
            page_number=page_number,
            table_index=start_index + len(records),
            raw_rows=grid["rows"],
            extraction_method="tesseract_ocr",
            header_names=grid["headers"],
            header_is_first_row=False,
            title=grid["title"],
            bbox=candidate.get("bbox"),
            metadata={"source_image": candidate.get("filename")},
        )
        if record is not None:
            records.append(record)
    return records, ocr_unavailable


def extract_page_tables(
    page: fitz.Page,
    document_id: str,
    page_number: int,
    image_candidates: list[dict[str, Any]],
) -> tuple[list[TableRecord], bool]:
    """Run every table-detection method for one page and return the combined, ordered result.

    Generic vector/text tables are tried first; OCR is only attempted on embedded images that
    are not already covered by a detected vector table, to avoid double-detecting the same
    visual object.
    """
    vector_tables = extract_vector_tables(page, document_id, page_number)
    vector_bboxes = [fitz.Rect(record.bbox) for record in vector_tables if record.bbox]

    remaining_candidates = [
        candidate
        for candidate in image_candidates
        if not candidate.get("bbox") or not _overlaps_any(fitz.Rect(candidate["bbox"]), vector_bboxes)
    ]
    ocr_tables, ocr_unavailable = extract_ocr_tables(
        document_id, page_number, page.rect, remaining_candidates, start_index=len(vector_tables)
    )
    return vector_tables + ocr_tables, ocr_unavailable


def _overlaps_any(rect: fitz.Rect, others: list[fitz.Rect], min_ratio: float = 0.5) -> bool:
    for other in others:
        intersection = rect & other
        if intersection.is_empty:
            continue
        if intersection.get_area() / max(1.0, rect.get_area()) >= min_ratio:
            return True
    return False
