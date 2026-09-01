from __future__ import annotations

import json
import mimetypes
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from incident_detector import DetectedIncident, detect_incidents
from pdf_extractor import build_extraction_report, deterministic_document_id, document_output_dir, sha256_file


IMPORT_ID_NAMESPACE = uuid.UUID("ef6b9a80-4f76-43b9-8f47-e43b661f9f87")


class SupabaseImportError(RuntimeError):
    pass


@dataclass(frozen=True)
class SupabaseConfig:
    url: str
    service_role_key: str
    pdf_bucket: str
    image_bucket: str


@dataclass
class ImportDocumentResult:
    filename: str
    document_id: str
    pdf_storage_path: str
    pdf_uploaded: bool = False
    document_upserted: bool = False
    pages_upserted: int = 0
    incidents_detected: int = 0
    incidents_upserted: int = 0
    images_uploaded: int = 0
    image_rows_upserted: int = 0
    gallery_candidates: int = 0
    tables_detected: int = 0
    tables_upserted: int = 0
    failures: list[str] = field(default_factory=list)
    verification: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False


def load_supabase_config(env_path: Path = Path(".env"), require_credentials: bool = True) -> SupabaseConfig | None:
    env_values = parse_env_file(env_path)
    url = os.environ.get("SUPABASE_URL") or env_values.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or env_values.get("SUPABASE_SERVICE_ROLE_KEY", "")
    pdf_bucket = os.environ.get("SUPABASE_PDF_BUCKET") or env_values.get("SUPABASE_PDF_BUCKET", "incident-pdfs")
    image_bucket = os.environ.get("SUPABASE_IMAGE_BUCKET") or env_values.get("SUPABASE_IMAGE_BUCKET", "incident-images")

    if require_credentials and (not url or not key):
        raise SupabaseImportError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in .env or the environment for upload."
        )
    if not url or not key:
        return None
    return SupabaseConfig(url=url.rstrip("/"), service_role_key=key, pdf_bucket=pdf_bucket, image_bucket=image_bucket)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class SupabaseClient:
    def __init__(self, config: SupabaseConfig) -> None:
        self.config = config
        self.session = requests.Session()
        self.session.headers.update(
            {
                "apikey": config.service_role_key,
                "Authorization": f"Bearer {config.service_role_key}",
            }
        )
        self._table_columns: dict[str, set[str]] = {}

    def table_columns(self, table: str) -> set[str] | None:
        if table in self._table_columns:
            return self._table_columns[table]
        response = self.session.get(f"{self.config.url}/rest/v1/", timeout=30)
        if not response.ok:
            return None
        try:
            spec = response.json()
        except json.JSONDecodeError:
            return None
        definitions = spec.get("definitions", {})
        table_spec = definitions.get(table)
        if not table_spec:
            return None
        columns = set((table_spec.get("properties") or {}).keys())
        self._table_columns[table] = columns
        return columns

    def upsert(self, table: str, rows: list[dict[str, Any]], conflict_columns: list[str]) -> list[dict[str, Any]]:
        if not rows:
            return []
        columns = self.table_columns(table)
        filtered_rows = [filter_to_columns(row, columns) for row in rows]
        response = self.session.post(
            f"{self.config.url}/rest/v1/{table}",
            params={"on_conflict": ",".join(conflict_columns)},
            headers={
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=representation",
            },
            data=json.dumps(filtered_rows),
            timeout=60,
        )
        if not response.ok:
            raise SupabaseImportError(f"Upsert failed for {table}: {response.status_code} {response.text}")
        return response.json() if response.text else []

    def select(
        self,
        table: str,
        select: str,
        filters: dict[str, Any],
        order: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"select": select}
        for key, value in filters.items():
            params[key] = f"eq.{value}"
        if order:
            params["order"] = order
        if limit is not None:
            params["limit"] = str(limit)
        response = self.session.get(f"{self.config.url}/rest/v1/{table}", params=params, timeout=60)
        if not response.ok:
            raise SupabaseImportError(f"Select failed for {table}: {response.status_code} {response.text}")
        return response.json()

    def count(self, table: str, filters: dict[str, Any]) -> int:
        params: dict[str, Any] = {"select": "*"}
        for key, value in filters.items():
            params[key] = f"eq.{value}"
        response = self.session.head(
            f"{self.config.url}/rest/v1/{table}",
            params=params,
            headers={"Prefer": "count=exact"},
            timeout=60,
        )
        if not response.ok:
            raise SupabaseImportError(f"Count failed for {table}: {response.status_code} {response.text}")
        content_range = response.headers.get("content-range") or response.headers.get("Content-Range")
        if not content_range or "/" not in content_range:
            return 0
        return int(content_range.rsplit("/", 1)[1])

    def upload_file(self, bucket: str, storage_path: str, local_path: Path, content_type: str | None = None) -> None:
        guessed_type = content_type or mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        with local_path.open("rb") as handle:
            response = self.session.post(
                f"{self.config.url}/storage/v1/object/{bucket}/{storage_path}",
                headers={"Content-Type": guessed_type, "x-upsert": "true"},
                data=handle,
                timeout=120,
            )
        if not response.ok:
            raise SupabaseImportError(
                f"Storage upload failed for {bucket}/{storage_path}: {response.status_code} {response.text}"
            )

    def storage_object_exists(self, bucket: str, storage_path: str) -> bool:
        response = self.session.get(f"{self.config.url}/storage/v1/object/info/{bucket}/{storage_path}", timeout=30)
        return response.ok


def import_documents_to_supabase(
    extraction_results: list[Any],
    pdf_paths: list[Path],
    output_root: Path,
    dry_run: bool = False,
) -> list[ImportDocumentResult]:
    build_extraction_report(extraction_results, output_root)
    config = load_supabase_config(require_credentials=not dry_run)
    client = SupabaseClient(config) if config else None
    results = []

    for extraction_result, pdf_path in zip(extraction_results, pdf_paths):
        results.append(import_one_document(extraction_result, pdf_path, output_root, client, config, dry_run=dry_run))

    write_supabase_import_report(output_root / "supabase-import-report.md", results)
    return results


def import_one_document(
    extraction_result: Any,
    pdf_path: Path,
    output_root: Path,
    client: SupabaseClient | None,
    config: SupabaseConfig | None,
    dry_run: bool = False,
) -> ImportDocumentResult:
    document = extraction_result.document
    document_dir = Path(extraction_result.output_dir)
    pages = load_pages(document_dir / "pages")
    pdf_storage_path = f"csb/{document.document_id}/{pdf_path.name}"
    gallery_items = collect_gallery_items(document_dir, pages)
    detected_incidents = detect_incidents(pages)
    table_rows = [
        build_table_row(document.document_id, table)
        for page in pages
        for table in page.get("tables", [])
    ]
    result = ImportDocumentResult(
        filename=document.filename,
        document_id=document.document_id,
        pdf_storage_path=pdf_storage_path,
        gallery_candidates=len(gallery_items),
        incidents_detected=len(detected_incidents),
        tables_detected=len(table_rows),
        dry_run=dry_run,
    )

    print("")
    print(f"{'Dry run: ' if dry_run else ''}Importing {document.filename}")
    print(f"  PDF Storage path: {pdf_storage_path}")
    print(f"  Pages: {len(pages)}")
    print(f"  Incidents detected: {len(detected_incidents)}")
    for incident in detected_incidents[:5]:
        print(f"    {incident.article_number}. {incident.title}: pages {incident.start_page}-{incident.end_page}")
    print(f"  Gallery images: {len(gallery_items)}")
    print(f"  Tables detected: {len(table_rows)}")

    document_row = build_document_row(document, pdf_storage_path)
    page_rows = [build_page_row(document.document_id, page) for page in pages]
    incident_rows = [build_incident_row(document.document_id, incident) for incident in detected_incidents]
    image_rows = [
        build_image_row(document.document_id, item, f"csb/{document.document_id}/page-{item['page_number']:03d}/{item['storage_name']}")
        for item in gallery_items
    ]

    if dry_run:
        print("  Would upload PDF: yes")
        print("  Would upsert document rows: 1")
        print(f"  Would upsert page rows: {len(page_rows)}")
        print(f"  Would upsert incident rows: {len(incident_rows)}")
        print(f"  Would upload gallery images: {len(gallery_items)}")
        print(f"  Would upsert image rows: {len(image_rows)}")
        print(f"  Would upsert table rows: {len(table_rows)}")
        result.pages_upserted = len(page_rows)
        result.incidents_upserted = len(incident_rows)
        result.images_uploaded = len(gallery_items)
        result.image_rows_upserted = len(image_rows)
        result.tables_upserted = len(table_rows)
        return result

    if client is None or config is None:
        raise SupabaseImportError("Supabase client is not configured.")

    try:
        client.upload_file(config.pdf_bucket, pdf_storage_path, pdf_path, content_type="application/pdf")
        result.pdf_uploaded = True
        print("  PDF uploaded: yes")
    except Exception as exc:
        result.failures.append(str(exc))
        print(f"  PDF uploaded: failed: {exc}")

    try:
        client.upsert("documents", [document_row], conflict_columns=["id"])
        result.document_upserted = True
        print("  Document row: upserted")
    except Exception as exc:
        result.failures.append(str(exc))
        print(f"  Document row: failed: {exc}")
        print("  Skipping page and image row upserts because document row is missing.")
        return result

    for batch in batched(page_rows, 100):
        try:
            client.upsert("document_pages", batch, conflict_columns=page_conflict_columns(client))
            result.pages_upserted += len(batch)
        except Exception as exc:
            result.failures.append(str(exc))
            print(f"  Page batch failed: {exc}")
    print(f"  Pages upserted: {result.pages_upserted}/{len(page_rows)}")

    if result.pages_upserted == len(page_rows):
        for batch in batched(incident_rows, 100):
            try:
                client.upsert("incidents", batch, conflict_columns=["id"])
                result.incidents_upserted += len(batch)
            except Exception as exc:
                result.failures.append(str(exc))
                print(f"  Incident batch failed: {exc}")
        print(f"  Incidents upserted: {result.incidents_upserted}/{len(incident_rows)}")
    else:
        message = "Skipping incident upserts because not all document pages were upserted."
        result.failures.append(message)
        print(f"  {message}")

    if result.pages_upserted == len(page_rows):
        for batch in batched(table_rows, 100):
            try:
                client.upsert("document_tables", batch, conflict_columns=["id"])
                result.tables_upserted += len(batch)
            except Exception as exc:
                result.failures.append(str(exc))
                print(f"  Table batch failed: {exc}")
        print(f"  Tables upserted: {result.tables_upserted}/{len(table_rows)}")
    else:
        message = "Skipping table upserts because not all document pages were upserted."
        result.failures.append(message)
        print(f"  {message}")

    for item, image_row in zip(gallery_items, image_rows):
        storage_path = image_row["storage_path"]
        try:
            client.upload_file(config.image_bucket, storage_path, item["local_path"])
            result.images_uploaded += 1
        except Exception as exc:
            result.failures.append(f"{item['local_path']}: {exc}")
            print(f"  Image upload failed {item['local_path']}: {exc}")
            continue
        try:
            client.upsert("document_images", [image_row], conflict_columns=image_conflict_columns(client))
            result.image_rows_upserted += 1
        except Exception as exc:
            result.failures.append(f"{storage_path}: {exc}")
            print(f"  Image row failed {storage_path}: {exc}")
    print(f"  Images uploaded: {result.images_uploaded}/{len(gallery_items)}")
    print(f"  Image rows upserted: {result.image_rows_upserted}/{len(gallery_items)}")

    try:
        result.verification = verify_import(
            client,
            config,
            document_row,
            document.page_count,
            detected_incidents,
            gallery_items,
        )
        print("  Verification:")
        print(f"    documents: {result.verification.get('documents_count')}")
        print(f"    document_pages: {result.verification.get('pages_count')}")
        print(f"    incidents: {result.verification.get('incidents_count')}")
        print(f"    document_images: {result.verification.get('images_count')}")
        print(f"    document_tables: {result.verification.get('tables_count')}")
        print(f"    duplicate pages: {result.verification.get('duplicate_pages')}")
    except Exception as exc:
        result.failures.append(f"verification: {exc}")
        print(f"  Verification failed: {exc}")

    return result


def build_document_row(document: Any, storage_path: str) -> dict[str, Any]:
    publication_year = extract_publication_year(document.filename, document.metadata)
    title = document.title or title_from_filename(document.filename)
    return {
        "id": document.document_id,
        "source_type": "csb",
        "external_id": document.document_id,
        "title": title,
        "filename": document.filename,
        "storage_path": storage_path,
        "page_count": document.page_count,
        "year": publication_year,
        "metadata": {
            "source": document.source,
            "extracted_title": document.title,
            "sha256": document.sha256,
            "pdf_metadata": document.metadata,
            "imported_at": datetime.now(timezone.utc).isoformat(),
        },
    }


def build_page_row(document_id: str, page: dict[str, Any]) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "page_number": page["page_number"],
        "text": page.get("text"),
        "metadata": {
            "extraction_errors": page.get("extraction_errors", []),
            "raw_image_count": len(page.get("images", [])),
            "rendered_figure_count": len(page.get("figures", [])),
        },
    }


def build_incident_row(document_id: str, incident: DetectedIncident) -> dict[str, Any]:
    return {
        "id": deterministic_row_id("incident", document_id, incident.article_number),
        "document_id": document_id,
        "title": incident.title,
        "start_page": incident.start_page,
        "end_page": incident.end_page,
        "metadata": {
            "source": "csb_incident_reports",
            "article_number": incident.article_number,
            "boundary_method": "numbered_article_heading",
        },
    }


def build_table_row(document_id: str, table: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": deterministic_row_id("document_table", document_id, table["page_number"], table["table_index"]),
        "document_id": document_id,
        "page_number": table["page_number"],
        "table_index": table["table_index"],
        "table_type": table.get("table_type", "generic"),
        "title": table.get("title"),
        "headers": table.get("headers"),
        "rows": table.get("rows"),
        "parsed": table.get("parsed"),
        "extraction_method": table.get("extraction_method"),
        "bbox": table.get("bbox"),
        "metadata": table.get("metadata") or {},
    }


def build_image_row(document_id: str, item: dict[str, Any], storage_path: str) -> dict[str, Any]:
    metadata = {
        "candidate_type": item["candidate_type"],
        "filename": item["filename"],
        "source_image_refs": item.get("source_image_refs"),
        "exclusion_reasons": item.get("exclusion_reasons", []),
        "covered_by_figure": item.get("covered_by_figure"),
        "file_format": item.get("file_format"),
        "xref": item.get("xref"),
        "render_scale": item.get("render_scale"),
    }
    return {
        "id": deterministic_row_id(
            "document_image",
            document_id,
            item["candidate_type"],
            item["page_number"],
            item.get("figure_index") or item.get("image_index"),
            item["filename"],
        ),
        "document_id": document_id,
        "page_number": item["page_number"],
        "image_index": item.get("figure_index") or item.get("image_index"),
        "storage_path": storage_path,
        "source_type": item["candidate_type"],
        "caption": item.get("caption"),
        "width": item.get("width"),
        "height": item.get("height"),
        "sha256": item.get("sha256"),
        "perceptual_hash": item.get("perceptual_hash"),
        "bbox": item.get("bbox"),
        "excluded": item.get("excluded", False),
        "exclusion_reason": item.get("exclusion_reason"),
        "metadata": metadata,
    }


def collect_gallery_items(document_dir: Path, pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    for page in pages:
        for figure in page.get("figures", []):
            if figure.get("excluded"):
                continue
            item = dict(figure)
            item["candidate_type"] = "rendered_figure"
            item["local_path"] = document_dir / "figures" / figure["filename"]
            item["storage_name"] = f"figure-{figure['figure_index']:02d}.png"
            items.append(item)
        for image in page.get("images", []):
            if image.get("excluded"):
                continue
            item = dict(image)
            item["candidate_type"] = "raw_image"
            item["local_path"] = document_dir / "raw_images" / image["filename"]
            extension = Path(image["filename"]).suffix or ".bin"
            item["storage_name"] = f"raw-image-{image['image_index']:02d}{extension}"
            items.append(item)
    return items


def verify_import(
    client: SupabaseClient,
    config: SupabaseConfig,
    document_row: dict[str, Any],
    expected_page_count: int,
    expected_incidents: list[DetectedIncident],
    gallery_items: list[dict[str, Any]],
) -> dict[str, Any]:
    document_id = document_row["id"]
    documents = client.select("documents", "id,filename,title,page_count,storage_path", {"id": document_id})
    pages = client.select("document_pages", "document_id,page_number,text", {"document_id": document_id}, order="page_number.asc")
    incidents = client.select(
        "incidents",
        "id,document_id,title,start_page,end_page,metadata",
        {"document_id": document_id},
        order="start_page.asc",
    )
    images_count = client.count("document_images", {"document_id": document_id})
    try:
        tables_count = client.count("document_tables", {"document_id": document_id})
    except SupabaseImportError:
        # document_tables may not exist yet if the SQL migration has not been applied.
        tables_count = None
    images = client.select(
        "document_images",
        "id,document_id,page_number,image_index,storage_path,source_type,caption,excluded,exclusion_reason",
        {"document_id": document_id},
        order="page_number.asc",
        limit=10,
    )
    page_counts: dict[int, int] = {}
    for page in pages:
        page_counts[page["page_number"]] = page_counts.get(page["page_number"], 0) + 1
    duplicate_pages = sorted(page for page, count in page_counts.items() if count > 1)
    expected_ranges = [
        (incident.title, incident.start_page, incident.end_page)
        for incident in expected_incidents
    ]
    actual_ranges = [
        (incident.get("title"), incident.get("start_page"), incident.get("end_page"))
        for incident in incidents
    ]

    search_terms = search_terms_from_pages(pages)
    search_results = []
    for term in search_terms:
        matches = search_pages(client, document_id, term)
        search_results.append(
            {
                "query": term,
                "matches": [
                    {
                        "document_title": documents[0].get("title") if documents else None,
                        "page_number": match.get("page_number"),
                        "text": (match.get("text") or "")[:240],
                    }
                    for match in matches[:3]
                ],
            }
        )

    storage_checks = []
    for image in images[:5]:
        storage_checks.append(
            {
                "storage_path": image["storage_path"],
                "exists": client.storage_object_exists(config.image_bucket, image["storage_path"]),
                "page_number": image.get("page_number"),
                "caption": image.get("caption"),
                "excluded": image.get("excluded"),
            }
        )

    return {
        "documents_count": len(documents),
        "pages_count": len(pages),
        "incidents_count": len(incidents),
        "expected_incidents_count": len(expected_incidents),
        "incident_ranges_ok": actual_ranges == expected_ranges,
        "incident_samples": incidents[:5],
        "expected_page_count": expected_page_count,
        "images_count": images_count,
        "image_sample_rows": len(images),
        "expected_gallery_images": len(gallery_items),
        "tables_count": tables_count,
        "duplicate_pages": duplicate_pages,
        "page_count_ok": len(pages) == expected_page_count,
        "search_results": search_results,
        "storage_checks": storage_checks,
    }


def search_pages(client: SupabaseClient, document_id: str, term: str) -> list[dict[str, Any]]:
    columns = client.table_columns("document_pages") or set()
    search_column = "search_vector" if "search_vector" in columns else "text"
    response = client.session.get(
        f"{client.config.url}/rest/v1/document_pages",
        params={
            "select": "document_id,page_number,text",
            "document_id": f"eq.{document_id}",
            search_column: f"fts.english.{term}",
            "order": "page_number.asc",
            "limit": "5",
        },
        timeout=60,
    )
    if response.ok:
        matches = response.json()
        if matches:
            return matches

    response = client.session.get(
        f"{client.config.url}/rest/v1/document_pages",
        params={
            "select": "document_id,page_number,text",
            "document_id": f"eq.{document_id}",
            "text": f"ilike.%{term}%",
            "order": "page_number.asc",
            "limit": "5",
        },
        timeout=60,
    )
    if not response.ok:
        raise SupabaseImportError(f"Search query failed for {term}: {response.status_code} {response.text}")
    return response.json()


def search_terms_from_pages(pages: list[dict[str, Any]]) -> list[str]:
    joined = "\n".join(page.get("text") or "" for page in pages[:12])
    candidates = ["Incident", "chemical", "explosion", "release", "Figure", "CSB"]
    terms = [term for term in candidates if term.lower() in joined.lower()]
    return terms[:4] or ["Incident"]


def page_conflict_columns(client: SupabaseClient) -> list[str]:
    return ["document_id", "page_number"]


def image_conflict_columns(client: SupabaseClient) -> list[str]:
    columns = client.table_columns("document_images")
    if columns and "id" in columns:
        return ["id"]
    return ["document_id", "page_number", "image_index", "source_type"]


def filter_to_columns(row: dict[str, Any], columns: set[str] | None) -> dict[str, Any]:
    if columns is None:
        return {key: json_ready(value) for key, value in row.items()}
    return {key: json_ready(value) for key, value in row.items() if key in columns}


def json_ready(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {key: json_ready(next_value) for key, next_value in value.items()}
    if isinstance(value, list):
        return [json_ready(next_value) for next_value in value]
    return value


def deterministic_row_id(*parts: Any) -> str:
    return str(uuid.uuid5(IMPORT_ID_NAMESPACE, ":".join(str(part) for part in parts)))


def extract_publication_year(filename: str, metadata: dict[str, Any]) -> int | None:
    match = None
    for value in [filename, metadata.get("creationDate", ""), metadata.get("modDate", "")]:
        match = __import__("re").search(r"(20\d{2})", str(value))
        if match:
            break
    if not match:
        return None
    return int(match.group(1))


def title_from_filename(filename: str) -> str:
    stem = Path(filename).stem
    title = stem.replace("_", " ").replace("-", " ")
    words = [word.capitalize() if not word.isupper() else word for word in title.split()]
    return " ".join(words) or filename


def load_pages(pages_dir: Path) -> list[dict[str, Any]]:
    pages = []
    for page_file in sorted(pages_dir.glob("page-*.json")):
        pages.append(json.loads(page_file.read_text(encoding="utf-8")))
    return pages


def batched(rows: list[dict[str, Any]], size: int) -> list[list[dict[str, Any]]]:
    return [rows[index : index + size] for index in range(0, len(rows), size)]


def write_supabase_import_report(path: Path, results: list[ImportDocumentResult]) -> None:
    lines = [
        "# Supabase Import Report",
        "",
        f"Generated: {datetime.now(timezone.utc).isoformat()}",
        "",
    ]
    for result in results:
        pages_label = "Pages that would be inserted/upserted" if result.dry_run else "Pages inserted/upserted"
        images_uploaded_label = "Images that would be uploaded" if result.dry_run else "Images uploaded"
        image_rows_label = "Image rows that would be inserted/upserted" if result.dry_run else "Image rows inserted/upserted"
        lines.extend(
            [
                f"## {result.filename}",
                "",
                f"- Document ID: `{result.document_id}`",
                f"- Dry run: {result.dry_run}",
                f"- PDF Storage path: `{result.pdf_storage_path}`",
                f"- PDF uploaded: {result.pdf_uploaded}",
                f"- Document row upserted: {result.document_upserted}",
                f"- {pages_label}: {result.pages_upserted}",
                f"- Incidents detected: {result.incidents_detected}",
                f"- Incident rows inserted/upserted: {result.incidents_upserted}",
                f"- Tables detected: {result.tables_detected}",
                f"- Table rows inserted/upserted: {result.tables_upserted}",
                f"- Gallery candidates: {result.gallery_candidates}",
                f"- {images_uploaded_label}: {result.images_uploaded}",
                f"- {image_rows_label}: {result.image_rows_upserted}",
                "- Skipped duplicates: handled by deterministic IDs and Supabase upsert",
                f"- Failures: {len(result.failures)}",
                "",
            ]
        )
        if result.verification:
            lines.extend(["### Verification", ""])
            for key, value in result.verification.items():
                lines.append(f"- {key}: `{json.dumps(value, ensure_ascii=False)}`")
            lines.append("")
        if result.failures:
            lines.extend(["### Failures", ""])
            for failure in result.failures:
                lines.append(f"- {failure}")
            lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
