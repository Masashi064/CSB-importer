from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ImageRecord:
    document_id: str
    page_number: int
    image_index: int
    filename: str
    width: int | None
    height: int | None
    file_format: str
    xref: int | None
    sha256: str
    smask: int | None = None
    colorspace: str | None = None
    bits_per_component: int | None = None
    bbox: list[float] | None = None
    excluded: bool = False
    exclusion_reasons: list[str] = field(default_factory=list)
    occurrence_count: int = 1
    page_occurrence_ratio: float = 0.0
    pixel_area: int | None = None
    aspect_ratio: float | None = None
    placement_edge: str | None = None
    edge_occurrence_ratio: float | None = None
    exclusion_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FigureRecord:
    document_id: str
    page_number: int
    figure_index: int
    filename: str
    bbox: list[float]
    caption: str | None
    source_image_refs: list[dict[str, Any]] = field(default_factory=list)
    render_scale: float = 3.0
    width: int | None = None
    height: int | None = None
    sha256: str | None = None
    excluded: bool = False
    exclusion_reasons: list[str] = field(default_factory=list)
    pixel_area: int | None = None
    aspect_ratio: float | None = None
    exclusion_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TableRecord:
    document_id: str
    page_number: int
    table_index: int
    table_type: str
    extraction_method: str
    rows: list[list[str | None]]
    headers: list[str] | None = None
    title: str | None = None
    bbox: list[float] | None = None
    parsed: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PageRecord:
    document_id: str
    page_number: int
    text: str
    images: list[ImageRecord] = field(default_factory=list)
    figures: list[FigureRecord] = field(default_factory=list)
    tables: list[TableRecord] = field(default_factory=list)
    extraction_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["images"] = [image.to_dict() for image in self.images]
        data["figures"] = [figure.to_dict() for figure in self.figures]
        data["tables"] = [table.to_dict() for table in self.tables]
        return data


@dataclass(frozen=True)
class DocumentRecord:
    document_id: str
    filename: str
    title: str | None
    page_count: int
    source: str = "csb"
    sha256: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExtractionResult:
    document: DocumentRecord
    output_dir: str
    pages_processed: int = 0
    images_extracted: int = 0
    figures_extracted: int = 0
    tables_detected: int = 0
    table_extraction_failures: int = 0
    page_errors: list[dict[str, Any]] = field(default_factory=list)
    text_characters: int = 0
    unique_image_hashes: set[str] = field(default_factory=set)
    image_dimensions: list[tuple[int, int]] = field(default_factory=list)

    def to_summary(self) -> dict[str, Any]:
        return {
            "filename": self.document.filename,
            "document_id": self.document.document_id,
            "page_count": self.document.page_count,
            "pages_processed": self.pages_processed,
            "characters_of_text_extracted": self.text_characters,
            "images_extracted": self.images_extracted,
            "figures_extracted": self.figures_extracted,
            "tables_detected": self.tables_detected,
            "table_extraction_failures": self.table_extraction_failures,
            "unique_image_hashes": len(self.unique_image_hashes),
            "page_errors": self.page_errors,
        }
