from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import fitz

from csb_events_table import classify_and_parse_tables
from models import DocumentRecord, ExtractionResult, FigureRecord, ImageRecord, PageRecord, TableRecord
from table_extractor import extract_page_tables


SOURCE_NAME = "csb"
DOCUMENT_ID_NAMESPACE = uuid.UUID("f2e00e2c-30d7-4fd7-97e5-95e6f900b2bc")
FIGURE_CAPTION_RE = re.compile(r"^\s*(?:Figure|Fig\.)\s*\d+", re.IGNORECASE)
FIGURE_RENDER_SCALE = 3.0
REPEATED_IMAGE_MIN_OCCURRENCES = 3
REPEATED_IMAGE_MIN_PAGE_RATIO = 0.35
REPEATED_EDGE_MIN_PAGE_RATIO = 0.15
REPEATED_EDGE_MIN_CONSISTENCY = 0.8
COMMON_DOCUMENT_GRAPHIC_MIN_DOCUMENTS = 3
TINY_IMAGE_MIN_DIMENSION = 12
TINY_IMAGE_MIN_AREA = 2_000
LOW_VARIANCE_THRESHOLD = 1.0
RAW_FIGURE_BBOX_OVERLAP_THRESHOLD = 0.7
FIGURE_DUPLICATE_PHASH_DISTANCE = 2


class ExtractionError(RuntimeError):
    pass


def discover_pdfs(input_path: Path) -> list[Path]:
    if not input_path.exists():
        raise FileNotFoundError(f"Input path does not exist: {input_path}")

    if input_path.is_file():
        if input_path.suffix.lower() != ".pdf":
            raise ValueError(f"Input file is not a PDF: {input_path}")
        return [input_path]

    if input_path.is_dir():
        return sorted(path for path in input_path.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")

    raise ValueError(f"Input path is neither a file nor a directory: {input_path}")


def extract_pdf(pdf_path: Path, output_root: Path = Path("output")) -> ExtractionResult:
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF does not exist: {pdf_path}")
    if not pdf_path.is_file():
        raise ValueError(f"PDF path is not a file: {pdf_path}")

    pdf_hash = sha256_file(pdf_path)
    document_id = deterministic_document_id(pdf_hash)

    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise ExtractionError(f"Could not open PDF {pdf_path}: {exc}") from exc

    try:
        if doc.is_encrypted:
            raise ExtractionError(f"PDF is encrypted and cannot be read without a password: {pdf_path}")

        metadata = dict(doc.metadata or {})
        title = clean_metadata_value(metadata.get("title"))
        document = DocumentRecord(
            document_id=document_id,
            filename=pdf_path.name,
            title=title,
            page_count=doc.page_count,
            source=SOURCE_NAME,
            sha256=pdf_hash,
            metadata=metadata,
        )

        output_dir = document_output_dir(output_root, pdf_path, document_id)
        pages_dir = output_dir / "pages"
        images_dir = output_dir / "images"
        raw_images_dir = output_dir / "raw_images"
        figures_dir = output_dir / "figures"
        pages_dir.mkdir(parents=True, exist_ok=True)
        images_dir.mkdir(parents=True, exist_ok=True)
        raw_images_dir.mkdir(parents=True, exist_ok=True)
        figures_dir.mkdir(parents=True, exist_ok=True)

        write_json(output_dir / "document.json", document.to_dict())

        result = ExtractionResult(document=document, output_dir=str(output_dir))
        print(f"Processing {pdf_path.name} ({doc.page_count} pages)")
        ocr_warning_shown = False

        for page_index in range(doc.page_count):
            page_number = page_index + 1
            print(f"  page {page_number}/{doc.page_count}")
            page_errors: list[str] = []
            page_text = ""
            image_records: list[ImageRecord] = []
            figure_records: list[FigureRecord] = []
            table_records: list[TableRecord] = []

            try:
                page = doc.load_page(page_index)
            except Exception as exc:
                message = f"Could not load page: {exc}"
                page_errors.append(message)
                result.page_errors.append({"page_number": page_number, "error": message})
                write_page_record(pages_dir, PageRecord(document_id, page_number, "", [], [], page_errors))
                continue

            try:
                page_text = normalize_text(page.get_text("text"))
            except Exception as exc:
                message = f"Could not extract text: {exc}"
                page_errors.append(message)
                result.page_errors.append({"page_number": page_number, "error": message})

            try:
                image_records = extract_page_images(doc, page, document_id, page_number, images_dir, raw_images_dir)
            except Exception as exc:
                message = f"Could not extract images: {exc}"
                page_errors.append(message)
                result.page_errors.append({"page_number": page_number, "error": message})

            try:
                figure_records = extract_page_figures(page, document_id, page_number, figures_dir)
            except Exception as exc:
                message = f"Could not extract rendered figures: {exc}"
                page_errors.append(message)
                result.page_errors.append({"page_number": page_number, "error": message})

            try:
                image_candidates = [
                    {
                        "path": raw_images_dir / image.filename,
                        "width": image.width,
                        "height": image.height,
                        "bbox": image.bbox,
                        "filename": image.filename,
                    }
                    for image in image_records
                ]
                table_records, ocr_unavailable = extract_page_tables(page, document_id, page_number, image_candidates)
                table_records, table_warnings = classify_and_parse_tables(table_records, document_label=pdf_path.name)
                for warning in table_warnings:
                    print(f"  {warning}")
                if ocr_unavailable and not ocr_warning_shown:
                    message = (
                        f"WARNING: Table extraction: OCR unavailable (Tesseract not installed); "
                        f"image-embedded tables will be skipped. document={pdf_path.name} page={page_number}"
                    )
                    print(f"  {message}")
                    ocr_warning_shown = True
            except Exception as exc:
                message = f"Could not extract tables: {exc}"
                page_errors.append(message)
                result.page_errors.append({"page_number": page_number, "error": message})
                result.table_extraction_failures += 1
                table_records = []

            page_record = PageRecord(
                document_id=document_id,
                page_number=page_number,
                text=page_text,
                images=image_records,
                figures=figure_records,
                tables=table_records,
                extraction_errors=page_errors,
            )
            write_page_record(pages_dir, page_record)

            result.pages_processed += 1
            result.images_extracted += len(image_records)
            result.figures_extracted += len(figure_records)
            result.tables_detected += len(table_records)
            result.text_characters += len(page_text)
            result.unique_image_hashes.update(image.sha256 for image in image_records)
            result.image_dimensions.extend(
                (image.width, image.height)
                for image in image_records
                if image.width is not None and image.height is not None
            )

        print(
            f"Finished {pdf_path.name}: "
            f"{result.pages_processed} pages, {result.images_extracted} raw images, "
            f"{result.figures_extracted} rendered figures, {result.tables_detected} tables detected"
            + (f", {result.table_extraction_failures} table extraction failures" if result.table_extraction_failures else "")
        )
        return result
    finally:
        doc.close()


def extract_page_images(
    doc: fitz.Document,
    page: fitz.Page,
    document_id: str,
    page_number: int,
    images_dir: Path,
    raw_images_dir: Path | None = None,
) -> list[ImageRecord]:
    records: list[ImageRecord] = []

    placements = image_placements_by_xref(page)

    for image_index, image_info in enumerate(page.get_images(full=True), start=1):
        xref = image_info[0] if len(image_info) > 0 else None
        smask = image_info[1] if len(image_info) > 1 else None
        width = image_info[2] if len(image_info) > 2 else None
        height = image_info[3] if len(image_info) > 3 else None
        bits = image_info[4] if len(image_info) > 4 else None
        colorspace = image_info[5] if len(image_info) > 5 else None

        if xref is None:
            continue
        placement = placements[xref].pop(0) if placements.get(xref) else None

        extracted = doc.extract_image(xref)
        image_bytes = extracted.get("image")
        if not image_bytes:
            raise ExtractionError(f"Image xref {xref} on page {page_number} had no extractable bytes")

        file_format = normalize_extension(extracted.get("ext") or "bin")
        image_hash = hashlib.sha256(image_bytes).hexdigest()
        filename = f"page-{page_number:03d}-image-{image_index:02d}.{file_format}"
        image_path = images_dir / filename
        image_path.write_bytes(image_bytes)
        if raw_images_dir is not None:
            raw_image_path = raw_images_dir / filename
            raw_image_path.write_bytes(image_bytes)

        records.append(
            ImageRecord(
                document_id=document_id,
                page_number=page_number,
                image_index=image_index,
                filename=filename,
                width=width,
                height=height,
                file_format=file_format,
                xref=xref,
                sha256=image_hash,
                smask=smask,
                colorspace=colorspace,
                bits_per_component=bits,
                bbox=rect_to_list(placement["bbox"]) if placement else None,
                pixel_area=pixel_area(width, height),
                aspect_ratio=aspect_ratio(width, height),
                placement_edge=placement_edge(placement["bbox"], page.rect) if placement else None,
            )
        )

    return records


def image_placements_by_xref(page: fitz.Page) -> dict[int, list[dict[str, Any]]]:
    placements: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for image in page.get_image_info(hashes=True, xrefs=True):
        xref = image.get("xref")
        if xref is None:
            continue
        placements[xref].append({"bbox": fitz.Rect(image["bbox"])})
    return placements


def extract_page_figures(
    page: fitz.Page,
    document_id: str,
    page_number: int,
    figures_dir: Path,
    render_scale: float = FIGURE_RENDER_SCALE,
) -> list[FigureRecord]:
    image_occurrences = visible_image_occurrences(page)
    captions = caption_blocks(page)
    records: list[FigureRecord] = []
    used_caption_bboxes: set[tuple[float, float, float, float]] = set()

    for caption in captions:
        image_group = images_for_caption(image_occurrences, caption["bbox"])
        if not image_group:
            continue

        bbox = union_rect([image["bbox"] for image in image_group] + [caption["bbox"]])
        bbox = expand_and_clip_rect(bbox, page.rect, padding=8)
        figure_index = len(records) + 1
        filename = f"page-{page_number:03d}-figure-{figure_index:02d}.png"
        image_path = figures_dir / filename
        rendered = page.get_pixmap(matrix=fitz.Matrix(render_scale, render_scale), clip=bbox, alpha=False)
        rendered.save(image_path)

        source_refs = [
            {
                "xref": image.get("xref"),
                "bbox": rect_to_list(image["bbox"]),
                "width": image.get("width"),
                "height": image.get("height"),
                "has_mask": image.get("has_mask"),
                "digest": image.get("digest"),
            }
            for image in image_group
        ]
        records.append(
            FigureRecord(
                document_id=document_id,
                page_number=page_number,
                figure_index=figure_index,
                filename=filename,
                bbox=rect_to_list(bbox),
                caption=caption["text"],
                source_image_refs=source_refs,
                render_scale=render_scale,
                width=rendered.width,
                height=rendered.height,
                sha256=sha256_file(image_path),
                pixel_area=pixel_area(rendered.width, rendered.height),
                aspect_ratio=aspect_ratio(rendered.width, rendered.height),
            )
        )
        used_caption_bboxes.add(rect_key(caption["bbox"]))

    # Some pages have clear figure-like image blocks but captions are split or omitted.
    for group in uncaptained_image_groups(image_occurrences):
        if any(rects_overlap(group_bbox(group), record_bbox) for record_bbox in (fitz.Rect(record.bbox) for record in records)):
            continue
        nearby_caption = nearest_caption_below(captions, group_bbox(group), used_caption_bboxes)
        if nearby_caption is None:
            continue

        crop_pieces = [image["bbox"] for image in group] + [nearby_caption["bbox"]]
        bbox = expand_and_clip_rect(union_rect(crop_pieces), page.rect, padding=8)
        figure_index = len(records) + 1
        filename = f"page-{page_number:03d}-figure-{figure_index:02d}.png"
        image_path = figures_dir / filename
        rendered = page.get_pixmap(matrix=fitz.Matrix(render_scale, render_scale), clip=bbox, alpha=False)
        rendered.save(image_path)
        records.append(
            FigureRecord(
                document_id=document_id,
                page_number=page_number,
                figure_index=figure_index,
                filename=filename,
                bbox=rect_to_list(bbox),
                caption=nearby_caption["text"],
                source_image_refs=[
                    {
                        "xref": image.get("xref"),
                        "bbox": rect_to_list(image["bbox"]),
                        "width": image.get("width"),
                        "height": image.get("height"),
                        "has_mask": image.get("has_mask"),
                        "digest": image.get("digest"),
                    }
                    for image in group
                ],
                render_scale=render_scale,
                width=rendered.width,
                height=rendered.height,
                sha256=sha256_file(image_path),
                pixel_area=pixel_area(rendered.width, rendered.height),
                aspect_ratio=aspect_ratio(rendered.width, rendered.height),
            )
        )

    return records


def visible_image_occurrences(page: fitz.Page) -> list[dict[str, Any]]:
    images = []
    for image in page.get_image_info(hashes=True, xrefs=True):
        bbox = fitz.Rect(image["bbox"])
        if is_page_chrome_or_fragment(bbox, image):
            continue
        digest = image.get("digest")
        images.append(
            {
                "bbox": bbox,
                "xref": image.get("xref"),
                "width": image.get("width"),
                "height": image.get("height"),
                "has_mask": image.get("has-mask"),
                "digest": digest.hex() if isinstance(digest, bytes) else digest,
            }
        )
    return images


def is_page_chrome_or_fragment(bbox: fitz.Rect, image: dict[str, Any]) -> bool:
    width = image.get("width") or 0
    height = image.get("height") or 0
    if width == 285 and height == 131 and bbox.y0 > 680:
        return True
    if min(width, height) < 20:
        return True
    if bbox.get_area() < 400:
        return True
    return False


def caption_blocks(page: fitz.Page) -> list[dict[str, Any]]:
    captions = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        text = normalize_text(" ".join(span["text"] for line in block["lines"] for span in line["spans"])).strip()
        if FIGURE_CAPTION_RE.match(text):
            captions.append({"bbox": fitz.Rect(block["bbox"]), "text": text})
    return sorted(captions, key=lambda item: (item["bbox"].y0, item["bbox"].x0))


def images_for_caption(images: list[dict[str, Any]], caption_bbox: fitz.Rect) -> list[dict[str, Any]]:
    candidates = []
    for image in images:
        bbox = image["bbox"]
        horizontal_overlap = overlap_length(bbox.x0, bbox.x1, caption_bbox.x0, caption_bbox.x1)
        overlap_ratio = horizontal_overlap / max(1.0, min(bbox.width, caption_bbox.width))
        vertical_gap = caption_bbox.y0 - bbox.y1
        caption_inside_image_tail = bbox.y0 <= caption_bbox.y0 <= bbox.y1 + 12
        if overlap_ratio >= 0.2 and (-30 <= vertical_gap <= 90 or caption_inside_image_tail):
            candidates.append((abs(vertical_gap), image))

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0])
    nearest = candidates[0][1]
    group = [image for _, image in candidates if same_visual_group(nearest["bbox"], image["bbox"])]
    return sorted(group, key=lambda item: (item["bbox"].y0, item["bbox"].x0))


def same_visual_group(anchor: fitz.Rect, bbox: fitz.Rect) -> bool:
    vertical_overlap = overlap_length(anchor.y0, anchor.y1, bbox.y0, bbox.y1)
    horizontal_overlap = overlap_length(anchor.x0, anchor.x1, bbox.x0, bbox.x1)
    close_vertical = abs(anchor.y0 - bbox.y0) < 90 or abs(anchor.y1 - bbox.y1) < 90
    close_horizontal = abs(anchor.x0 - bbox.x0) < 90 or abs(anchor.x1 - bbox.x1) < 90
    return vertical_overlap > 0 or horizontal_overlap > 0 or (close_vertical and close_horizontal)


def uncaptained_image_groups(images: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    for image in sorted(images, key=lambda item: (item["bbox"].y0, item["bbox"].x0)):
        for group in groups:
            if same_visual_group(group_bbox(group), image["bbox"]):
                group.append(image)
                break
        else:
            groups.append([image])
    return groups


def nearest_caption_below(
    captions: list[dict[str, Any]],
    bbox: fitz.Rect,
    used_caption_bboxes: set[tuple[float, float, float, float]],
) -> dict[str, Any] | None:
    matches = []
    for caption in captions:
        if rect_key(caption["bbox"]) in used_caption_bboxes:
            continue
        horizontal_overlap = overlap_length(bbox.x0, bbox.x1, caption["bbox"].x0, caption["bbox"].x1)
        if horizontal_overlap <= 0:
            continue
        vertical_gap = caption["bbox"].y0 - bbox.y1
        if -30 <= vertical_gap <= 120:
            matches.append((abs(vertical_gap), caption))
    if not matches:
        return None
    return sorted(matches, key=lambda item: item[0])[0][1]


def group_bbox(group: list[dict[str, Any]]) -> fitz.Rect:
    return union_rect([image["bbox"] for image in group])


def union_rect(rects: list[fitz.Rect]) -> fitz.Rect:
    rect = fitz.Rect(rects[0])
    for next_rect in rects[1:]:
        rect.include_rect(next_rect)
    return rect


def expand_and_clip_rect(rect: fitz.Rect, page_rect: fitz.Rect, padding: float) -> fitz.Rect:
    expanded = fitz.Rect(rect.x0 - padding, rect.y0 - padding, rect.x1 + padding, rect.y1 + padding)
    return expanded & page_rect


def overlap_length(first_start: float, first_end: float, second_start: float, second_end: float) -> float:
    return max(0.0, min(first_end, second_end) - max(first_start, second_start))


def rects_overlap(first: fitz.Rect, second: fitz.Rect) -> bool:
    return not (first.x1 <= second.x0 or second.x1 <= first.x0 or first.y1 <= second.y0 or second.y1 <= first.y0)


def intersection_area(first: fitz.Rect, second: fitz.Rect) -> float:
    intersection = first & second
    if intersection.is_empty:
        return 0.0
    return intersection.get_area()


def rect_to_list(rect: fitz.Rect) -> list[float]:
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def rect_key(rect: fitz.Rect) -> tuple[float, float, float, float]:
    return tuple(rect_to_list(rect))


def build_extraction_report(results: list[ExtractionResult], output_root: Path = Path("output")) -> dict[str, Any]:
    filter_summary = classify_gallery_candidates(results, output_root)
    documents = []
    totals = {
        "pdfs_processed": len(results),
        "pages_processed": 0,
        "characters_of_text_extracted": 0,
        "images_extracted": 0,
        "rendered_figures_extracted": 0,
        "raw_images_excluded": 0,
        "raw_images_remaining": 0,
        "rendered_figures_excluded": 0,
        "rendered_figures_remaining": 0,
        "unique_image_hashes": 0,
    }
    global_hashes: Counter[str] = Counter()

    for result in results:
        image_records = load_image_records(Path(result.output_dir) / "pages")
        figure_records = load_figure_records(Path(result.output_dir) / "pages")
        hash_counts = Counter(image["sha256"] for image in image_records)
        global_hashes.update(hash_counts)
        dimensions = [
            (image.get("width"), image.get("height"))
            for image in image_records
            if image.get("width") is not None and image.get("height") is not None
        ]
        low_text_pages = find_low_text_pages(Path(result.output_dir) / "pages")

        summary = result.to_summary()
        summary.update(
            {
                "number_of_images_extracted": len(image_records),
                "number_of_rendered_figures_extracted": len(figure_records),
                "raw_images_excluded": sum(1 for image in image_records if image.get("excluded")),
                "raw_images_remaining": sum(1 for image in image_records if not image.get("excluded")),
                "rendered_figures_excluded": sum(1 for figure in figure_records if figure.get("excluded")),
                "rendered_figures_remaining": sum(1 for figure in figure_records if not figure.get("excluded")),
                "number_of_unique_image_hashes": len(hash_counts),
                "most_frequently_repeated_image_hashes": [
                    {"sha256": image_hash, "count": count}
                    for image_hash, count in hash_counts.most_common(10)
                    if count > 1
                ],
                "smallest_image_dimensions": min(dimensions, key=lambda item: item[0] * item[1]) if dimensions else None,
                "largest_image_dimensions": max(dimensions, key=lambda item: item[0] * item[1]) if dimensions else None,
                "pages_with_unexpectedly_little_text": low_text_pages,
            }
        )
        documents.append(summary)

        totals["pages_processed"] += result.pages_processed
        totals["characters_of_text_extracted"] += result.text_characters
        totals["images_extracted"] += len(image_records)
        totals["rendered_figures_extracted"] += len(figure_records)
        totals["raw_images_excluded"] += summary["raw_images_excluded"]
        totals["raw_images_remaining"] += summary["raw_images_remaining"]
        totals["rendered_figures_excluded"] += summary["rendered_figures_excluded"]
        totals["rendered_figures_remaining"] += summary["rendered_figures_remaining"]

    totals["unique_image_hashes"] = len(global_hashes)
    totals["most_frequently_repeated_image_hashes"] = [
        {"sha256": image_hash, "count": count}
        for image_hash, count in global_hashes.most_common(20)
        if count > 1
    ]

    report = {"source": SOURCE_NAME, "documents": documents, "totals": totals, "filtering": filter_summary}
    output_root.mkdir(parents=True, exist_ok=True)
    write_json(output_root / "extraction-report.json", report)
    write_markdown_report(output_root / "extraction-report.md", report)
    write_filter_report(output_root / "filter-report.md", report)
    write_gallery_preview(output_root, report)
    return report


def classify_gallery_candidates(results: list[ExtractionResult], output_root: Path) -> dict[str, Any]:
    summary = {
        "rules": {
            "repeated_image": {
                "min_occurrences_per_document": REPEATED_IMAGE_MIN_OCCURRENCES,
                "min_page_occurrence_ratio": REPEATED_IMAGE_MIN_PAGE_RATIO,
            },
            "repeated_edge_graphic": {
                "min_occurrences_per_document": REPEATED_IMAGE_MIN_OCCURRENCES,
                "min_page_occurrence_ratio": REPEATED_EDGE_MIN_PAGE_RATIO,
                "min_edge_consistency_ratio": REPEATED_EDGE_MIN_CONSISTENCY,
            },
            "too_small": {
                "min_dimension_lt": TINY_IMAGE_MIN_DIMENSION,
                "pixel_area_lt": TINY_IMAGE_MIN_AREA,
            },
            "common_document_graphic": {
                "min_documents_with_same_hash": COMMON_DOCUMENT_GRAPHIC_MIN_DOCUMENTS,
                "requires_front_matter_or_edge_placement": True,
            },
            "mask_or_solid_fragment": {
                "grayscale_stddev_lte": LOW_VARIANCE_THRESHOLD,
                "requires_near_black_or_white": True,
            },
            "covered_by_rendered_figure": {
                "same_page_only": True,
                "source_xref_match_or_bbox_overlap_gte": RAW_FIGURE_BBOX_OVERLAP_THRESHOLD,
                "preferred_candidate": "rendered_figure",
            },
            "duplicate_figure": {
                "same_page_only": True,
                "perceptual_hash_hamming_distance_lte": FIGURE_DUPLICATE_PHASH_DISTANCE,
            },
        },
        "excluded_by_reason": Counter(),
        "gallery_candidates_before_deduplication": 0,
        "duplicates_excluded": 0,
        "final_gallery_candidates": 0,
        "covered_by_rendered_figure": 0,
        "duplicate_figure": 0,
        "per_document": {},
    }

    global_hash_documents = collect_global_hash_documents(output_root, results)

    for result in results:
        document_dir = Path(result.output_dir)
        pages_dir = document_dir / "pages"
        document = result.document
        pages = load_pages(pages_dir)
        for page in pages:
            for image in page.get("images", []):
                image_hash = image.get("sha256")
                if image_hash:
                    global_hash_documents[image_hash].add(document.document_id)

    for result in results:
        document_dir = Path(result.output_dir)
        pages_dir = document_dir / "pages"
        document = result.document
        pages = load_pages(pages_dir)

        # Existing output may have stale filter state. Reset current records before computing fresh rules.
        for page in pages:
            for image in page.get("images", []):
                image_hash = image.get("sha256")
                if image_hash:
                    global_hash_documents[image_hash].add(document.document_id)

        save_pages(pages_dir, pages)

    for result in results:
        document_dir = Path(result.output_dir)
        pages_dir = document_dir / "pages"
        document = result.document
        pages = load_pages(pages_dir)
        hash_counts = Counter(
            image.get("sha256")
            for page in pages
            for image in page.get("images", [])
            if image.get("sha256")
        )
        edge_counts: Counter[tuple[str, str]] = Counter()
        for page in pages:
            for image in page.get("images", []):
                image_hash = image.get("sha256")
                edge = image.get("placement_edge")
                if image_hash and edge:
                    edge_counts[(image_hash, edge)] += 1

        doc_reason_counts: Counter[str] = Counter()
        raw_before = raw_excluded = figures_before = figures_excluded = 0

        for page in pages:
            for image in page.get("images", []):
                raw_before += 1
                reasons = classify_raw_image(
                    image,
                    document.page_count,
                    hash_counts,
                    edge_counts,
                    global_hash_documents,
                    document_dir,
                )
                occurrence_count = hash_counts.get(image.get("sha256"), 1)
                page_ratio = occurrence_count / document.page_count if document.page_count else 0
                image["occurrence_count"] = occurrence_count
                image["page_occurrence_ratio"] = round(page_ratio, 4)
                image["pixel_area"] = pixel_area(image.get("width"), image.get("height"))
                image["aspect_ratio"] = aspect_ratio(image.get("width"), image.get("height"))
                image["edge_occurrence_ratio"] = edge_occurrence_ratio(image, edge_counts, occurrence_count)
                image["excluded"] = bool(reasons)
                image["exclusion_reasons"] = reasons
                image["exclusion_reason"] = reasons[0] if reasons else None
                image.pop("covered_by_figure", None)
                image.pop("figure_bbox_overlap_ratio", None)
                if reasons:
                    for reason in reasons:
                        doc_reason_counts[reason] += 1
                        summary["excluded_by_reason"][reason] += 1

            for figure in page.get("figures", []):
                figures_before += 1
                figure["pixel_area"] = pixel_area(figure.get("width"), figure.get("height"))
                figure["aspect_ratio"] = aspect_ratio(figure.get("width"), figure.get("height"))
                figure["excluded"] = False
                figure["exclusion_reasons"] = []
                figure["exclusion_reason"] = None
                figure.pop("duplicate_of", None)

        gallery_before_dedupe = sum(
            1
            for page in pages
            for image in page.get("images", [])
            if not image.get("excluded")
        ) + sum(
            1
            for page in pages
            for figure in page.get("figures", [])
            if not figure.get("excluded")
        )
        dedupe_counts = deduplicate_gallery_candidates(document_dir, pages)
        for reason, count in dedupe_counts.items():
            doc_reason_counts[reason] += count
            summary["excluded_by_reason"][reason] += count
        summary["gallery_candidates_before_deduplication"] += gallery_before_dedupe
        summary["duplicates_excluded"] += sum(dedupe_counts.values())
        summary["covered_by_rendered_figure"] += dedupe_counts.get("covered_by_rendered_figure", 0)
        summary["duplicate_figure"] += dedupe_counts.get("duplicate_figure", 0)

        save_pages(pages_dir, pages)
        raw_excluded = sum(1 for page in pages for image in page.get("images", []) if image.get("excluded"))
        figures_excluded = sum(1 for page in pages for figure in page.get("figures", []) if figure.get("excluded"))
        final_gallery_candidates = sum(
            1
            for page in pages
            for image in page.get("images", [])
            if not image.get("excluded")
        ) + sum(
            1
            for page in pages
            for figure in page.get("figures", [])
            if not figure.get("excluded")
        )
        summary["final_gallery_candidates"] += final_gallery_candidates
        summary["per_document"][document.filename] = {
            "raw_images_before_filtering": raw_before,
            "raw_images_excluded": raw_excluded,
            "raw_images_remaining": raw_before - raw_excluded,
            "rendered_figures_before_filtering": figures_before,
            "rendered_figures_excluded": figures_excluded,
            "rendered_figures_remaining": figures_before - figures_excluded,
            "gallery_candidates_before_deduplication": gallery_before_dedupe,
            "duplicates_excluded": sum(dedupe_counts.values()),
            "final_gallery_candidates": final_gallery_candidates,
            "excluded_by_reason": dict(sorted(doc_reason_counts.items())),
        }

    summary["excluded_by_reason"] = dict(sorted(summary["excluded_by_reason"].items()))
    return summary


def collect_global_hash_documents(output_root: Path, current_results: list[ExtractionResult]) -> dict[str, set[str]]:
    current_output_dirs = {str(Path(result.output_dir).resolve()) for result in current_results}
    global_hash_documents: dict[str, set[str]] = defaultdict(set)

    for document_dir in sorted(path for path in output_root.iterdir() if path.is_dir()):
        if str(document_dir.resolve()) in current_output_dirs:
            continue
        document_json = document_dir / "document.json"
        pages_dir = document_dir / "pages"
        if not document_json.exists() or not pages_dir.exists():
            continue
        try:
            document = json.loads(document_json.read_text(encoding="utf-8"))
            document_id = document["document_id"]
            pages = load_pages(pages_dir)
        except Exception:
            continue
        for page in pages:
            for image in page.get("images", []):
                image_hash = image.get("sha256")
                if image_hash:
                    global_hash_documents[image_hash].add(document_id)

    return global_hash_documents

def deduplicate_gallery_candidates(document_dir: Path, pages: list[dict[str, Any]]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for page in pages:
        included_figures = [figure for figure in page.get("figures", []) if not figure.get("excluded")]
        included_images = [image for image in page.get("images", []) if not image.get("excluded")]

        for later in duplicate_figures(document_dir, included_figures):
            mark_excluded(later, "duplicate_figure")
            counts["duplicate_figure"] += 1

        included_figures = [figure for figure in included_figures if not figure.get("excluded")]
        for image in included_images:
            if any(raw_image_covered_by_figure(image, figure) for figure in included_figures):
                mark_excluded(image, "covered_by_rendered_figure")
                counts["covered_by_rendered_figure"] += 1

    return counts


def duplicate_figures(document_dir: Path, figures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: list[tuple[dict[str, Any], str | None]] = []
    duplicates = []
    for figure in sorted(figures, key=lambda item: item.get("figure_index", 0)):
        phash = perceptual_hash(document_dir / "figures" / figure["filename"])
        figure["perceptual_hash"] = phash
        for previous, previous_hash in seen:
            if figures_are_duplicates(figure, phash, previous, previous_hash):
                figure["duplicate_of"] = previous["filename"]
                duplicates.append(figure)
                break
        else:
            seen.append((figure, phash))
    return duplicates


def figures_are_duplicates(
    figure: dict[str, Any],
    figure_hash: str | None,
    previous: dict[str, Any],
    previous_hash: str | None,
) -> bool:
    if figure.get("sha256") and figure.get("sha256") == previous.get("sha256"):
        return True
    if not figure_hash or not previous_hash:
        return False
    if hamming_distance(figure_hash, previous_hash) > FIGURE_DUPLICATE_PHASH_DISTANCE:
        return False
    bbox_overlap = intersection_area(fitz.Rect(figure["bbox"]), fitz.Rect(previous["bbox"])) / max(
        1.0, min(fitz.Rect(figure["bbox"]).get_area(), fitz.Rect(previous["bbox"]).get_area())
    )
    return bbox_overlap >= 0.9


def raw_image_covered_by_figure(image: dict[str, Any], figure: dict[str, Any]) -> bool:
    image_xref = image.get("xref")
    source_refs = figure.get("source_image_refs", [])
    if image_xref is not None and any(ref.get("xref") == image_xref for ref in source_refs):
        image["covered_by_figure"] = figure["filename"]
        return True

    if not image.get("bbox"):
        return False
    image_bbox = fitz.Rect(image["bbox"])
    figure_bbox = fitz.Rect(figure["bbox"])
    overlap_ratio = intersection_area(image_bbox, figure_bbox) / max(1.0, image_bbox.get_area())
    if overlap_ratio >= RAW_FIGURE_BBOX_OVERLAP_THRESHOLD:
        image["covered_by_figure"] = figure["filename"]
        image["figure_bbox_overlap_ratio"] = round(overlap_ratio, 4)
        return True
    return False


def mark_excluded(item: dict[str, Any], reason: str) -> None:
    item["excluded"] = True
    reasons = item.setdefault("exclusion_reasons", [])
    if reason not in reasons:
        reasons.append(reason)
    item["exclusion_reason"] = reasons[0] if reasons else reason


def classify_raw_image(
    image: dict[str, Any],
    page_count: int,
    hash_counts: Counter[str],
    edge_counts: Counter[tuple[str, str]],
    global_hash_documents: dict[str, set[str]],
    document_dir: Path,
) -> list[str]:
    reasons: list[str] = []
    image_hash = image.get("sha256")
    occurrence_count = hash_counts.get(image_hash, 1)
    page_ratio = occurrence_count / page_count if page_count else 0

    if occurrence_count >= REPEATED_IMAGE_MIN_OCCURRENCES and page_ratio >= REPEATED_IMAGE_MIN_PAGE_RATIO:
        reasons.append("repeated_image")
    elif is_repeated_edge_graphic(image, occurrence_count, page_ratio, edge_counts):
        reasons.append("repeated_edge_graphic")

    if is_common_document_graphic(image, global_hash_documents):
        reasons.append("common_document_graphic")

    area = pixel_area(image.get("width"), image.get("height")) or 0
    min_dimension = min(image.get("width") or 0, image.get("height") or 0)
    if min_dimension < TINY_IMAGE_MIN_DIMENSION or area < TINY_IMAGE_MIN_AREA:
        reasons.append("too_small")

    if is_mask_or_solid_fragment(document_dir / "raw_images" / image["filename"]):
        reasons.append("mask_or_solid_fragment")

    return reasons


def is_common_document_graphic(image: dict[str, Any], global_hash_documents: dict[str, set[str]]) -> bool:
    image_hash = image.get("sha256")
    if not image_hash:
        return False
    if len(global_hash_documents.get(image_hash, set())) < COMMON_DOCUMENT_GRAPHIC_MIN_DOCUMENTS:
        return False

    page_number = image.get("page_number") or 0
    edge = image.get("placement_edge")
    return page_number <= 3 or edge not in (None, "body")


def is_repeated_edge_graphic(
    image: dict[str, Any],
    occurrence_count: int,
    page_ratio: float,
    edge_counts: Counter[tuple[str, str]],
) -> bool:
    edge = image.get("placement_edge")
    image_hash = image.get("sha256")
    if not edge or edge == "body" or not image_hash:
        return False
    edge_ratio = edge_counts.get((image_hash, edge), 0) / occurrence_count if occurrence_count else 0
    return (
        occurrence_count >= REPEATED_IMAGE_MIN_OCCURRENCES
        and page_ratio >= REPEATED_EDGE_MIN_PAGE_RATIO
        and edge_ratio >= REPEATED_EDGE_MIN_CONSISTENCY
    )


def edge_occurrence_ratio(
    image: dict[str, Any],
    edge_counts: Counter[tuple[str, str]],
    occurrence_count: int,
) -> float | None:
    edge = image.get("placement_edge")
    image_hash = image.get("sha256")
    if not edge or not image_hash or not occurrence_count:
        return None
    return round(edge_counts.get((image_hash, edge), 0) / occurrence_count, 4)


def is_mask_or_solid_fragment(path: Path) -> bool:
    try:
        from PIL import Image, ImageStat
    except ImportError:
        return False

    try:
        with Image.open(path) as image:
            grayscale = image.convert("L")
            stat = ImageStat.Stat(grayscale)
            mean = stat.mean[0]
            stddev = stat.stddev[0]
            return stddev <= LOW_VARIANCE_THRESHOLD and (mean <= 2 or mean >= 253)
    except Exception:
        return False


def perceptual_hash(path: Path) -> str | None:
    try:
        from PIL import Image
    except ImportError:
        return None

    try:
        with Image.open(path) as image:
            grayscale = image.convert("L").resize((9, 8))
            pixels = list(grayscale.getdata())
    except Exception:
        return None

    bits = []
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits.append("1" if pixels[offset + col] > pixels[offset + col + 1] else "0")
    return f"{int(''.join(bits), 2):016x}"


def hamming_distance(first_hash: str, second_hash: str) -> int:
    return (int(first_hash, 16) ^ int(second_hash, 16)).bit_count()


def load_pages(pages_dir: Path) -> list[dict[str, Any]]:
    pages = []
    for page_file in sorted(pages_dir.glob("page-*.json")):
        with page_file.open("r", encoding="utf-8") as handle:
            pages.append(json.load(handle))
    return pages


def save_pages(pages_dir: Path, pages: list[dict[str, Any]]) -> None:
    for page in pages:
        write_json(pages_dir / f"page-{page['page_number']:03d}.json", page)


def load_image_records(pages_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for page_file in sorted(pages_dir.glob("page-*.json")):
        with page_file.open("r", encoding="utf-8") as handle:
            page = json.load(handle)
        records.extend(page.get("images", []))
    return records


def load_figure_records(pages_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for page_file in sorted(pages_dir.glob("page-*.json")):
        with page_file.open("r", encoding="utf-8") as handle:
            page = json.load(handle)
        records.extend(page.get("figures", []))
    return records


def find_low_text_pages(pages_dir: Path, threshold: int = 100) -> list[dict[str, Any]]:
    pages = []
    for page_file in sorted(pages_dir.glob("page-*.json")):
        with page_file.open("r", encoding="utf-8") as handle:
            page = json.load(handle)
        text_length = len(page.get("text", ""))
        if text_length < threshold:
            pages.append({"page_number": page["page_number"], "text_characters": text_length})
    return pages


def write_markdown_report(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# CSB Extraction Report",
        "",
        "## Totals",
        "",
        f"- PDFs processed: {report['totals']['pdfs_processed']}",
        f"- Pages processed: {report['totals']['pages_processed']}",
        f"- Text characters extracted: {report['totals']['characters_of_text_extracted']}",
        f"- Images extracted: {report['totals']['images_extracted']}",
        f"- Rendered figures extracted: {report['totals']['rendered_figures_extracted']}",
        f"- Unique image hashes: {report['totals']['unique_image_hashes']}",
        "",
        "## Documents",
        "",
    ]

    for doc in report["documents"]:
        lines.extend(
            [
                f"### {doc['filename']}",
                "",
                f"- Document ID: `{doc['document_id']}`",
                f"- Page count: {doc['page_count']}",
                f"- Text characters: {doc['characters_of_text_extracted']}",
                f"- Images extracted: {doc['number_of_images_extracted']}",
                f"- Rendered figures extracted: {doc['number_of_rendered_figures_extracted']}",
                f"- Unique image hashes: {doc['number_of_unique_image_hashes']}",
                f"- Smallest image dimensions: {doc['smallest_image_dimensions']}",
                f"- Largest image dimensions: {doc['largest_image_dimensions']}",
                f"- Page errors: {len(doc['page_errors'])}",
                f"- Pages with little text: {len(doc['pages_with_unexpectedly_little_text'])}",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


def write_filter_report(path: Path, report: dict[str, Any]) -> None:
    filtering = report["filtering"]
    lines = [
        "# CSB Filter Report",
        "",
        "## Rules Used",
        "",
        "- `repeated_image`: exclude when the same raw image hash appears at least "
        f"{REPEATED_IMAGE_MIN_OCCURRENCES} times in a document and appears on at least "
        f"{REPEATED_IMAGE_MIN_PAGE_RATIO:.0%} of that document's pages.",
        "- `repeated_edge_graphic`: exclude repeated hashes with lower page coverage when they appear "
        "consistently at the same page edge. This is a secondary signal, not a position-only rule.",
        "- `too_small`: exclude raw images where the smaller dimension is below "
        f"{TINY_IMAGE_MIN_DIMENSION}px or total pixel area is below {TINY_IMAGE_MIN_AREA}px.",
        "- `common_document_graphic`: exclude exact-hash graphics that appear in at least "
        f"{COMMON_DOCUMENT_GRAPHIC_MIN_DOCUMENTS} documents when they occur in front matter or at a page edge.",
        "- `mask_or_solid_fragment`: exclude near-solid black or white extracted image files with grayscale "
        f"standard deviation <= {LOW_VARIANCE_THRESHOLD}.",
        "- Rendered figures are preserved by default. No current figure-specific exclusion rule is applied.",
        "",
        "The tiny-image threshold is intentionally conservative. In the four CSB volumes, the only images below "
        "this cutoff were 224x5 decorative line fragments; narrow but meaningful diagrams were much larger.",
        "",
        "## Totals",
        "",
        f"- Raw images before filtering: {report['totals']['images_extracted']}",
        f"- Raw images excluded: {report['totals']['raw_images_excluded']}",
        f"- Raw images remaining: {report['totals']['raw_images_remaining']}",
        f"- Rendered figures before filtering: {report['totals']['rendered_figures_extracted']}",
        f"- Rendered figures excluded: {report['totals']['rendered_figures_excluded']}",
        f"- Rendered figures remaining: {report['totals']['rendered_figures_remaining']}",
        f"- Gallery candidates before deduplication: {filtering['gallery_candidates_before_deduplication']}",
        f"- Duplicates excluded: {filtering['duplicates_excluded']}",
        f"- Final gallery candidates: {filtering['final_gallery_candidates']}",
        "",
        "## By Exclusion Reason",
        "",
    ]
    if filtering["excluded_by_reason"]:
        for reason, count in filtering["excluded_by_reason"].items():
            lines.append(f"- {reason}: {count}")
    else:
        lines.append("- None")

    lines.extend(["", "## Per Volume", ""])
    for doc in report["documents"]:
        lines.extend(
            [
                f"### {doc['filename']}",
                "",
                f"- Raw images before filtering: {doc['number_of_images_extracted']}",
                f"- Raw images excluded: {doc['raw_images_excluded']}",
                f"- Raw images remaining: {doc['raw_images_remaining']}",
                f"- Rendered figures before filtering: {doc['number_of_rendered_figures_extracted']}",
                f"- Rendered figures excluded: {doc['rendered_figures_excluded']}",
                f"- Rendered figures remaining: {doc['rendered_figures_remaining']}",
                f"- Gallery candidates before deduplication: {report['filtering']['per_document'][doc['filename']]['gallery_candidates_before_deduplication']}",
                f"- Duplicates excluded: {report['filtering']['per_document'][doc['filename']]['duplicates_excluded']}",
                f"- Final gallery candidates: {report['filtering']['per_document'][doc['filename']]['final_gallery_candidates']}",
                "",
            ]
        )

    lines.extend(
        [
            "## Examples of Excluded Repeated Graphics",
            "",
            "- The 285x131 CSB footer/logo image appears once on every physical page across the four volumes and is excluded as `repeated_image`.",
            "- Reused CSB cover/front-matter graphics are excluded as `common_document_graphic` when the same exact hash appears across at least three volumes.",
            "- The 224x5 cover-line fragment appears once per volume cover and is excluded as `too_small`.",
            "- Several solid black PNG mask artifacts are excluded as `mask_or_solid_fragment` while their rendered figure crops remain included.",
            "- Raw embedded image components covered by a rendered figure crop are excluded as `covered_by_rendered_figure` for the user-facing gallery.",
            "",
            "## Uncertain Cases",
            "",
            "- Cover and front-matter graphics are not broadly excluded unless they hit the tiny or repetition rules.",
            "- Rendered figures are currently kept even when one source image reference is an excluded mask or repeated raw object.",
            "",
            "## Recommended Next Improvements",
            "",
            "- Add optional perceptual hashing only if future source PDFs contain slightly re-rasterized repeated logos not caught by SHA-256.",
            "- Add a review index of excluded items with thumbnails before applying these rules to new document sources.",
            "- Add explicit figure-level exclusion only after observing false positives in rendered figure crops.",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_gallery_preview(output_root: Path, report: dict[str, Any]) -> None:
    cards = []
    for document_dir in sorted(path for path in output_root.iterdir() if path.is_dir()):
        pages_dir = document_dir / "pages"
        if not pages_dir.exists():
            continue
        document_json = document_dir / "document.json"
        document_label = document_dir.name
        if document_json.exists():
            try:
                document_label = json.loads(document_json.read_text(encoding="utf-8")).get("filename") or document_label
            except json.JSONDecodeError:
                pass

        for page in load_pages(pages_dir):
            for figure in page.get("figures", []):
                if not figure.get("excluded"):
                    cards.append(gallery_card(document_dir, document_label, page["page_number"], "rendered figure", figure))
            for image in page.get("images", []):
                if not image.get("excluded"):
                    cards.append(gallery_card(document_dir, document_label, page["page_number"], "raw image", image))

    css = """
body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 24px; background: #f7f7f5; color: #222; }
h1 { font-size: 24px; margin: 0 0 8px; }
.summary { margin: 0 0 24px; color: #555; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 14px; }
.card { background: #fff; border: 1px solid #ddd; border-radius: 6px; padding: 10px; }
.thumb { width: 100%; height: 170px; object-fit: contain; background: #eee; border: 1px solid #e1e1df; }
.meta { font-size: 12px; line-height: 1.35; margin-top: 8px; overflow-wrap: anywhere; }
.caption { color: #444; margin-top: 6px; }
.type { font-weight: 700; text-transform: uppercase; letter-spacing: 0; font-size: 11px; color: #555; }
"""
    html_text = [
        "<!doctype html>",
        "<html>",
        "<head>",
        '<meta charset="utf-8">',
        "<title>CSB Gallery Preview</title>",
        f"<style>{css}</style>",
        "</head>",
        "<body>",
        "<h1>CSB Gallery Preview</h1>",
        f'<p class="summary">Included gallery candidates only. Cards shown: {len(cards)}. '
        f"Raw included: {report['totals']['raw_images_remaining']}. "
        f"Rendered figures included: {report['totals']['rendered_figures_remaining']}.</p>",
        '<div class="grid">',
        *cards,
        "</div>",
        "</body>",
        "</html>",
    ]
    (output_root / "gallery-preview.html").write_text("\n".join(html_text), encoding="utf-8")


def gallery_card(
    document_dir: Path,
    document_label: str,
    page_number: int,
    item_type: str,
    item: dict[str, Any],
) -> str:
    if item_type == "rendered figure":
        relative_path = f"{document_dir.name}/figures/{item['filename']}"
        caption = item.get("caption")
    else:
        relative_path = f"{document_dir.name}/raw_images/{item['filename']}"
        caption = None
    size = ""
    if item.get("width") and item.get("height"):
        size = f"{item['width']}x{item['height']}"
    return "\n".join(
        [
            '<div class="card">',
            f'<a href="{html.escape(relative_path)}"><img class="thumb" src="{html.escape(relative_path)}" alt=""></a>',
            '<div class="meta">',
            f'<div class="type">{html.escape(item_type)}</div>',
            f"<div>{html.escape(document_label)}</div>",
            f"<div>Page {page_number} - {html.escape(item['filename'])}</div>",
            f"<div>{html.escape(size)}</div>" if size else "",
            f'<div class="caption">{html.escape(caption)}</div>' if caption else "",
            "</div>",
            "</div>",
        ]
    )


def write_page_record(pages_dir: Path, page_record: PageRecord) -> None:
    write_json(pages_dir / f"page-{page_record.page_number:03d}.json", page_record.to_dict())


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def deterministic_document_id(pdf_hash: str) -> str:
    return str(uuid.uuid5(DOCUMENT_ID_NAMESPACE, f"{SOURCE_NAME}:{pdf_hash}"))


def document_output_dir(output_root: Path, pdf_path: Path, document_id: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", pdf_path.stem).strip("-").lower()
    candidate = output_root / (slug or document_id)
    existing_document = candidate / "document.json"
    if existing_document.exists():
        try:
            existing = json.loads(existing_document.read_text(encoding="utf-8"))
            if existing.get("document_id") not in (None, document_id):
                return output_root / f"{slug}-{document_id[:8]}"
        except json.JSONDecodeError:
            return output_root / f"{slug}-{document_id[:8]}"
    return candidate


def clean_metadata_value(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = normalize_text(str(value)).strip()
    return cleaned or None


def normalize_text(text: str) -> str:
    return text.replace("\x00", "")


def normalize_extension(extension: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", extension.lower()) or "bin"


def pixel_area(width: int | None, height: int | None) -> int | None:
    if width is None or height is None:
        return None
    return int(width * height)


def aspect_ratio(width: int | None, height: int | None) -> float | None:
    if width is None or height in (None, 0):
        return None
    return round(width / height, 4)


def placement_edge(bbox: fitz.Rect, page_rect: fitz.Rect) -> str:
    margin = 90
    vertical_margin = 120
    near_left = bbox.x0 <= page_rect.x0 + margin
    near_right = bbox.x1 >= page_rect.x1 - margin
    near_top = bbox.y0 <= page_rect.y0 + vertical_margin
    near_bottom = bbox.y1 >= page_rect.y1 - vertical_margin

    if near_bottom and near_left:
        return "bottom_left"
    if near_bottom and near_right:
        return "bottom_right"
    if near_top and near_left:
        return "top_left"
    if near_top and near_right:
        return "top_right"
    if near_bottom:
        return "bottom"
    if near_top:
        return "top"
    if near_left:
        return "left"
    if near_right:
        return "right"
    return "body"
